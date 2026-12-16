"""Agent 中心（名册 / 巡检日报 / 日志分析 / 定时 / API）单元测试。"""
import json
from datetime import datetime

import pytest
from flask import Flask

from agent_tools.agency.api import create_agency_blueprint
from agent_tools.agency.definitions import BUILTIN_AGENTS
from agent_tools.agency.service import AgencyService
from agent_tools.agency.store import AgencyStore, AgencyStoreError
from agent_tools.capabilities import build_catalog


class FakeDB:
    def __init__(self):
        self.reports = []
        self.admin_logs = []
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        self.logs = [
            (1, 'ERROR', 'camera timeout while opening device', now, 'camera', 'dev1', 'synced', None),
            (2, 'WARNING', 'cloud sync delayed', now, 'sync', 'dev1', 'synced', None),
            (3, 'ERROR', 'camera timeout while opening device', now, 'camera', 'dev1', 'synced', None),
            (4, 'INFO', 'heartbeat ok', now, 'device', 'dev1', 'synced', None),
        ]

    def get_agent_reports(self, limit=100):
        return list(reversed(self.reports))[:limit]

    def save_agent_report(self, report_date, title, content, status='normal',
                          summary='', categories=None):
        self.reports.append({
            'id': len(self.reports) + 1, 'report_date': report_date, 'title': title,
            'content': content, 'status': status, 'summary': summary,
            'categories': list(categories or []), 'created_at': 'now',
        })
        return True

    def get_system_logs(self, limit=100, offset=0, device_id='', start_date=None,
                        end_date=None, level=''):
        rows = []
        for row in self.logs:
            _id, lvl, msg, ts, module, dev, sync, _ = row
            if device_id and dev != device_id:
                continue
            if level and str(lvl).upper() != str(level).upper():
                continue
            if start_date and str(ts) < str(start_date):
                continue
            if end_date and str(ts) > str(end_date):
                continue
            rows.append({'id': _id, 'level': lvl, 'message': msg, 'timestamp': ts,
                         'module': module, 'device_id': dev, 'sync_status': sync})
        return rows[offset:offset + limit]

    def add_admin_log(self, *args, **kwargs):
        self.admin_logs.append((args, kwargs))


class FakeRegistry:
    DATA = {
        'health_check': {'service': 'ok', 'cloud_enabled': True, 'mysql_connectable': True,
                         's3_configured': True},
        'query_devices': {'total': 2, 'devices': [
            {'device_id': 'dev1', 'is_online': True, 'last_seen': '2026-12-15 09:00:00'},
            {'device_id': 'dev2', 'is_online': False, 'last_seen': '2026-12-14 18:00:00'},
        ]},
        'query_access': {'total': 3, 'records': [
            {'user_name': '张三', 'status': 'Denied'},
            {'user_name': '张三', 'status': 'Denied'},
            {'user_name': '李四', 'status': 'Denied'},
        ]},
        'query_attendance': {'total': 3, 'records': [
            {'status': 'normal'}, {'status': 'late'}, {'status': 'absent'},
        ]},
        'query_statistics': {'user': {'total': 10}, 'access': {'denied': 3},
                             'system': {'error_count': 2}},
        'query_system_logs': {'total': 2, 'records': [
            {'level': 'ERROR', 'module': 'camera', 'message': 'timeout',
             'timestamp': '2026-12-15 09:00:00'},
        ]},
    }

    def schema_list(self):
        return [
            {'name': name, 'description': '', 'parameters': {'type': 'object', 'properties': {}},
             'requires_confirmation': name == 'set_config', 'tags': []}
            for name in ('health_check', 'query_devices', 'query_access', 'query_attendance',
                         'query_statistics', 'query_system_logs', 'set_config')
        ]

    def dispatch(self, name, args):
        if name == 'set_config':
            return {'status': 'pending_confirmation', 'message': '确认修改配置？',
                    'arguments': args}, 200
        return {'status': 'ok', 'result': self.DATA.get(name, {})}, 200


@pytest.fixture()
def store(tmp_path):
    store = AgencyStore(str(tmp_path / 'agents.db'))
    store.seed(BUILTIN_AGENTS)
    return store


@pytest.fixture()
def service(store):
    db = FakeDB()
    registry = FakeRegistry()
    catalog = build_catalog(registry)
    service = AgencyService(store, catalog, db, None, registry)
    service.fake_db = db
    return service


def test_seed_and_crud(store):
    agents = store.list_agents()
    assert len(agents) == 9
    assert agents[0]['id'] == 'orchestrator'
    assert store.get_agent('inspection_agent')['schedule']['enabled'] is True

    custom = store.create_agent({
        'display_name': '只读巡检', 'description': 'demo',
        'capabilities': ['query_devices'], 'persona': '你是只读巡检',
    })
    assert custom['id'].startswith('custom_')
    assert custom['builtin'] is False
    assert custom['intents'] == ['query_devices']

    updated = store.update_agent(custom['id'], {'enabled': False, 'display_name': '停用巡检'})
    assert updated['enabled'] is False
    assert updated['display_name'] == '停用巡检'

    with pytest.raises(AgencyStoreError):
        store.delete_agent('inspection_agent')
    assert store.delete_agent(custom['id']) is True
    assert store.get_agent(custom['id']) is None

    with pytest.raises(AgencyStoreError):
        store.update_agent('inspection_agent', {'schedule': {'enabled': True, 'time': '25:00'}})


def test_log_agent_is_manual_by_default(store):
    agent = store.get_agent('log_agent')
    assert agent['enabled'] is True
    assert agent['schedule']['enabled'] is False
    assert agent['settings']['hours'] == 24
    assert agent['settings']['limit'] == 500

    updated = store.update_agent('log_agent', {
        'schedule': {'enabled': True, 'time': '21:15', 'type': 'daily'},
        'settings': {'use_llm': False, 'hours': 48, 'limit': 800},
    })
    assert updated['schedule'] == {'enabled': True, 'time': '21:15', 'type': 'daily'}
    assert updated['settings']['hours'] == 48
    assert updated['settings']['limit'] == 800


def test_schedule_claim_is_once_per_day(store):
    assert store.claim_schedule('inspection_agent', '2026-12-15') is True
    assert store.claim_schedule('inspection_agent', '2026-12-15') is False
    assert store.schedule_fired('inspection_agent', '2026-12-15') is True


def test_inspection_report_duplicate_and_force(service):
    result = service.run('inspection_agent', arguments={'use_llm': False}, trigger='test')
    assert result['status'] == 'ok'
    assert result['data']['status'] == 'warning'
    assert '## 二、设备在线' in result['output']
    assert result['data']['summary_text']
    assert [c['code'] for c in result['data']['categories']] == [
        'service', 'device', 'access', 'attendance', 'logs',
    ]
    assert '巡检日报' in service.fake_db.reports[0]['title']
    assert service.fake_db.reports[0]['status'] == 'warning'
    assert '设备：' in service.fake_db.reports[0]['summary']
    assert '门禁：' in service.fake_db.reports[0]['summary']
    assert len(service.fake_db.reports[0]['categories']) == 5
    assert service.store.list_runs('inspection_agent')[0]['status'] == 'ok'

    duplicate = service.run('inspection_agent', arguments={'use_llm': False}, trigger='test')
    assert duplicate['status'] == 'exists'
    assert len(service.fake_db.reports) == 1

    forced = service.run('inspection_agent',
                         arguments={'use_llm': False, 'force': True}, trigger='test')
    assert forced['status'] == 'ok'
    assert len(service.fake_db.reports) == 2


def test_log_agent_analysis(service):
    result = service.run('log_agent', arguments={'use_llm': False}, trigger='test')
    assert result['status'] == 'ok'
    assert '运行日志分析' in result['output']
    assert 'camera' in result['output']
    assert result['data']['counts']['error'] == 2
    assert result['data']['status'] == 'warning'


def test_dispatch_rules_and_generic(service):
    report = service.dispatch('生成巡检日报')
    assert report['status'] == 'ok'
    assert report['dispatched_to'] == 'inspection_agent'

    devices = service.dispatch('检查设备在线状态')
    assert devices['status'] == 'ok'
    assert devices['dispatched_to'] == 'device_agent'

    pending = service.run('config_agent', intent='set_config',
                          arguments={'section': 'General'}, trigger='test')
    assert pending['status'] == 'pending_confirmation'
    assert pending['pending']['intent'] == 'set_config'


def test_dispatch_can_plan_multiple_agents(service):
    result = service.dispatch('巡检并分析最近 24 小时日志')
    assert result['status'] == 'ok'
    assert [step['agent_id'] for step in result['steps']] == [
        'inspection_agent', 'log_agent',
    ]
    assert '主 Agent 编排结果' in result['output']
    assert service._is_readonly('inspection_agent') is False


def test_generic_agent_uses_loop_when_provider(service, monkeypatch):
    class FakeLoop:
        def __init__(self, runner, provider, **kwargs):
            self.kwargs = kwargs

        def run(self, system_prompt, goal, allowed, confirmed=False, actor=''):
            assert 'device_agent'  # 只验证调用链，具体工具由 AgentLoop 单测覆盖
            assert allowed == ['query_devices', 'query_device_details', 'device_fleet_status']
            return {
                'status': 'ok', 'output': '设备正常', 'summary': '完成',
                'data': {'rounds': 2, 'tool_calls': 1, 'trace': []},
            }

    service.runner = object()
    monkeypatch.setattr(service, '_provider_for', lambda definition: {
        'id': 'p1', 'name': 'fake', 'kind': 'openai',
        'base_url': 'http://127.0.0.1:1/v1', 'model': 'fake', 'api_key': 'x',
    })
    monkeypatch.setattr('agent_tools.agency.service.AgentLoop', FakeLoop)
    result = service.run('device_agent', goal='检查设备在线状态', trigger='test')
    assert result['status'] == 'ok'
    assert result['mode'] == 'loop'
    assert result['output'] == '设备正常'


def test_agency_async_run_can_be_cancelled(service, monkeypatch):
    import threading
    import time

    started = threading.Event()

    def fake_execute(definition, goal, args, trigger, confirmed, intent):
        started.set()
        event = definition.get('_cancel_event')
        event.wait(5)
        if event.is_set():
            return {'status': 'cancelled', 'summary': '已手动停止', 'output': ''}
        return {'status': 'ok', 'summary': '完成', 'output': 'ok'}

    monkeypatch.setattr(service, '_execute', fake_execute)
    app = Flask(__name__)
    app.register_blueprint(create_agency_blueprint(service))
    client = app.test_client()

    started_res = client.post('/api/agents/device_agent/run', json={
        'goal': '检查设备', 'async_mode': True,
    }).get_json()
    assert started_res['status'] == 'running'
    run_id = started_res['run_id']
    assert started.wait(3)
    assert service.is_run_active(run_id)

    running = client.get(f'/api/agents/runs/{run_id}').get_json()['run']
    assert running['status'] == 'running'

    cancelled = client.post(f'/api/agents/runs/{run_id}/cancel', json={}).get_json()
    assert cancelled['status'] == 'ok'
    assert cancelled['cancelled'] is True

    deadline = time.time() + 3
    final = {}
    while time.time() < deadline:
        final = client.get(f'/api/agents/runs/{run_id}').get_json()['run']
        if final.get('status') != 'running':
            break
        time.sleep(0.05)
    assert final['status'] == 'cancelled'
    assert not service.is_run_active(run_id)


def test_loop_config_defaults_and_clamps(service):
    agent = service.store.get_agent('device_agent')
    config = service._loop_config(agent)
    assert config == {
        'enabled': True, 'max_rounds': 4, 'max_tool_calls': 12,
        'timeout_seconds': 90, 'context_max_chars': 30000,
        'tool_result_chars': 8000, 'tool_compact_chars': 2000,
        'trace_chars': 4000,
    }

    updated = service.store.update_agent('device_agent', {
        'settings': {'loop': {'enabled': False, 'max_rounds': 99,
                              'max_tool_calls': 0, 'timeout_seconds': 1}},
    })
    config = service._loop_config(updated)
    assert config == {
        'enabled': False, 'max_rounds': 12, 'max_tool_calls': 1,
        'timeout_seconds': 10, 'context_max_chars': 30000,
        'tool_result_chars': 8000, 'tool_compact_chars': 2000,
        'trace_chars': 4000,
    }


def test_scheduler_tick_fires_once(service):
    service.update_agent('inspection_agent', {
        'schedule': {'enabled': True, 'time': '00:00', 'type': 'daily'},
    })
    fired = service.tick(datetime.now())
    assert 'inspection_agent' in fired
    assert service.tick(datetime.now()) == []


def test_runtime_settings_persist_and_apply(service):
    runtime = service.runtime_settings()
    assert runtime['loop_max_rounds']['default'] == 4
    assert runtime['chat_max_rounds']['default'] == 6

    service.update_runtime_settings({'limits': {
        'loop_max_rounds': {'default': 6, 'min': 2, 'max': 10},
        'loop_max_tool_calls': {'default': 20, 'min': 5, 'max': 40},
        'chat_max_rounds': {'default': 8, 'min': 2, 'max': 15},
    }})
    assert service.runtime_settings()['loop_max_rounds']['default'] == 6
    assert service.runtime_settings()['chat_max_rounds']['default'] == 8

    agent = service.store.get_agent('device_agent')
    config = service._loop_config(agent)
    assert config['max_rounds'] == 6
    assert config['max_tool_calls'] == 20

    updated = service.store.update_agent('device_agent', {
        'settings': {'loop': {'max_rounds': 99, 'max_tool_calls': 1,
                              'timeout_seconds': 1}},
    })
    config = service._loop_config(updated)
    assert config['max_rounds'] == 10
    assert config['max_tool_calls'] == 5
    assert config['timeout_seconds'] == 10

    with pytest.raises(ValueError):
        service.update_runtime_settings({'limits': {
            'loop_max_rounds': {'default': 3, 'min': 8, 'max': 2},
        }})


def test_agency_api_runtime(service):
    app = Flask(__name__)
    app.register_blueprint(create_agency_blueprint(service))
    client = app.test_client()

    data = client.get('/api/agents/runtime').get_json()
    assert data['status'] == 'ok'
    assert data['runtime']['loop_max_rounds']['min'] == 1

    saved = client.patch('/api/agents/runtime', json={'limits': {
        'loop_max_rounds': {'default': 5, 'min': 2, 'max': 9},
    }}).get_json()
    assert saved['status'] == 'ok'
    assert saved['runtime']['loop_max_rounds']['default'] == 5

    bad = client.patch('/api/agents/runtime', json={'limits': {
        'loop_max_rounds': {'default': 5, 'min': 9, 'max': 2},
    }})
    assert bad.status_code == 400
    assert bad.get_json()['status'] == 'error'


def test_agency_api_blueprint(service):
    app = Flask(__name__)
    app.register_blueprint(create_agency_blueprint(service))
    client = app.test_client()

    data = client.get('/api/agents').get_json()
    assert data['status'] == 'ok'
    assert len(data['agents']) == 9
    assert data['runtime']['loop_max_rounds']['default'] == 4

    created = client.post('/api/agents', json={
        'display_name': '演示', 'capabilities': ['query_devices'],
    }).get_json()
    assert created['status'] == 'ok'
    agent_id = created['agent']['id']

    patched = client.patch(f'/api/agents/{agent_id}', json={'enabled': False}).get_json()
    assert patched['agent']['enabled'] is False

    toggled = client.post(f'/api/agents/{agent_id}/toggle', json={'enabled': True}).get_json()
    assert toggled['agent']['enabled'] is True

    run = client.post(f'/api/agents/{agent_id}/run', json={'intent': 'query_devices'}).get_json()
    assert run['status'] == 'ok'

    runs = client.get('/api/agents/runs?limit=5').get_json()
    assert runs['runs']
    detail = client.get('/api/agents/runs/' + runs['runs'][0]['id']).get_json()
    assert detail['run']['output']

    deleted = client.delete(f'/api/agents/{agent_id}').get_json()
    assert deleted['status'] == 'ok'
# ---------------------------------------------------------------------------
# 巡检日报：分类分级、HTML 渲染与旧报告元信息反推
# ---------------------------------------------------------------------------

from agent_tools.agency.inspection_report import (
    attendance_kind,
    derive_report_meta,
    evaluate_inspection,
    is_unregistered_denied,
    parse_report_metrics,
    render_inspection_markdown,
    render_report_html,
)


def _healthy_data():
    return {
        'report_date': '2026-12-16',
        'health': {'service': 'ok'},
        'devices': [{'device_id': 'dev1', 'is_online': True}],
        'offline': [],
        'denied_total': 0,
        'denied_unregistered': 0,
        'denied_users': [],
        'attendance_total': 6,
        'attendance_status': {'normal': 6},
        'attendance_kinds': {},
        'log_levels': {'ERROR': 0, 'WARNING': 12},
        'error_modules': [],
        'errors': [],
        'metrics': {'devices_total': 1, 'devices_online': 1, 'devices_offline': 0,
                    'denied_total': 0, 'attendance_total': 6, 'error_count': 0},
    }


def test_evaluate_inspection_all_healthy():
    data = _healthy_data()
    result = evaluate_inspection(data)
    assert result['status'] == 'normal'
    assert result['flagged'] == []
    assert result['summary'].startswith('各项指标正常')
    assert all(c['level'] == 'normal' for c in result['categories'])


def test_evaluate_inspection_single_offline_is_warning_not_critical():
    data = _healthy_data()
    data['devices'] = [{'device_id': 'caos-terminal-01', 'is_online': False,
                        'last_seen': '2026-12-15 18:01:01'}]
    data['offline'] = data['devices']
    data['metrics'].update({'devices_total': 1, 'devices_online': 0, 'devices_offline': 1})
    result = evaluate_inspection(data)
    device = next(c for c in result['categories'] if c['code'] == 'device')
    assert result['status'] == 'warning'
    assert device['level'] == 'warning'
    assert '1/1 台设备离线' in device['text']
    assert 'caos-terminal-01' in device['text']


def test_evaluate_inspection_half_or_more_devices_offline_is_critical():
    data = _healthy_data()
    data['devices'] = [{'device_id': f'dev{i}', 'is_online': i < 2} for i in range(4)]
    data['offline'] = data['devices'][2:]
    data['metrics'].update({'devices_total': 4, 'devices_online': 2, 'devices_offline': 2})
    result = evaluate_inspection(data)
    device = next(c for c in result['categories'] if c['code'] == 'device')
    assert result['status'] == 'critical'
    assert device['level'] == 'critical'


def test_evaluate_inspection_access_distinguishes_unregistered():
    data = _healthy_data()
    data['denied_total'] = 6
    data['denied_unregistered'] = 6
    data['denied_users'] = [('未注册人员', 6)]
    data['metrics']['denied_total'] = 6
    result = evaluate_inspection(data)
    access = next(c for c in result['categories'] if c['code'] == 'access')
    assert access['level'] == 'critical'
    assert '未注册人员 6 次' in access['text']
    assert result['status'] == 'critical'
    assert '门禁：' in result['summary']

    data['denied_total'] = 2
    data['denied_unregistered'] = 0
    data['denied_users'] = [('张三', 2)]
    access = next(c for c in evaluate_inspection(data)['categories'] if c['code'] == 'access')
    assert access['level'] == 'warning'
    assert '张三 被拒 2 次' in access['text']

    data['denied_total'] = 1
    data['denied_users'] = [('张三', 1)]
    access = next(c for c in evaluate_inspection(data)['categories'] if c['code'] == 'access')
    assert access['level'] == 'normal'


def test_evaluate_inspection_attendance_kinds():
    assert attendance_kind('late', '') == 'late'
    assert attendance_kind('迟到', '') == 'late'
    assert attendance_kind('normal', '早退 10 分钟') == 'early'
    assert attendance_kind('异常', '迟到且早退') == 'late_early'
    assert attendance_kind('absent', '') == 'absent'
    assert attendance_kind('旷工', '') == 'absent'
    assert attendance_kind('leave', '请假') == ''
    assert attendance_kind('正常', '') == ''
    assert attendance_kind('abnormal', '未打卡') == 'other'

    data = _healthy_data()
    data['attendance_total'] = 20
    data['attendance_kinds'] = {'late': 5, 'early': 1}
    result = evaluate_inspection(data)
    att = next(c for c in result['categories'] if c['code'] == 'attendance')
    assert att['level'] == 'critical'
    assert '迟到 5 次' in att['text'] and '早退 1 次' in att['text']

    data['attendance_kinds'] = {'late': 2, 'absent': 1}
    att = next(c for c in evaluate_inspection(data)['categories'] if c['code'] == 'attendance')
    assert att['level'] == 'warning'
    assert '旷工 1 次' in att['text']


def test_evaluate_inspection_logs_only_count_today_errors():
    data = _healthy_data()
    data['log_levels'] = {'ERROR': 3, 'WARNING': 40}
    data['error_modules'] = [('camera', 2), ('sync', 1)]
    logs = next(c for c in evaluate_inspection(data)['categories'] if c['code'] == 'logs')
    assert logs['level'] == 'warning'
    assert '当日新增 ERROR 日志 3 条' in logs['text']
    assert 'camera' in logs['text']

    data['log_levels'] = {'ERROR': 0, 'WARNING': 40}
    logs = next(c for c in evaluate_inspection(data)['categories'] if c['code'] == 'logs')
    assert logs['level'] == 'normal'
    assert 'WARNING 40 条' in logs['text']


def test_is_unregistered_denied():
    assert is_unregistered_denied({'user_name': '', 'remark': ''}) is True
    assert is_unregistered_denied({'user_name': '未知', 'remark': ''}) is True
    assert is_unregistered_denied({'user_name': '访客A', 'remark': '未注册人员'}) is True
    assert is_unregistered_denied({'user_name': '张三', 'remark': '黑名单'}) is False


def test_render_report_html_escapes_and_sections():
    md = (
        '# 巡检日报 2026-12-16\n\n'
        '**总体结论：告警**　生成时间：2026-12-16 08:00:00\n'
        '**结论摘要：** 设备：1/2 台设备离线\n'
        '**说明：** 仅统计报告日期当日数据\n\n'
        '## 一、系统健康\n- 服务状态：ok\n\n'
        '## 二、设备在线\n- 离线清单：\n  - `dev2`（最近心跳：2026-12-14 18:00:00）\n\n'
        '## 三、门禁异常\n- <script>alert(1)</script>\n\n'
        '> 本报告由「巡检日报 Agent」自动生成'
    )
    out = render_report_html(md)
    assert '<script>' not in out
    assert '&lt;script&gt;' in out
    assert out.count('class="rpt-sec"') == 3
    assert 'rpt-lead' in out and '仅统计报告日期当日数据' in out
    assert '结论摘要' not in out  # 卡片头已有总结，正文不重复
    assert 'fa-heart-pulse' in out and 'fa-desktop' in out and 'fa-door-open' in out
    assert '<blockquote>' in out
    assert '<code>dev2</code>' in out
    assert '总体结论：告警' not in out  # 卡片头已有，正文去重


def test_derive_report_meta_from_legacy_report():
    legacy = (
        '# 巡检日报 2026-12-16\n\n**总体结论：严重**　生成时间：2026-12-16 08:00:00\n\n'
        '## 一、系统健康\n- 服务状态：ok\n\n'
        '## 二、设备在线\n- 设备总数：1，在线 0，离线 1\n- 离线清单：\n  - `caos-terminal-01`（最近心跳：2026-12-15 18:01:01）\n\n'
        '## 三、门禁异常\n- 拒绝通行：0 次\n\n'
        '## 四、考勤概览\n- 今日考勤记录：0 条\n\n'
        '## 五、运行日志\n- ERROR：10 条，WARNING：61 条\n'
    )
    parsed = parse_report_metrics(legacy)
    assert parsed is not None
    assert parsed['metrics']['devices_total'] == 1
    assert parsed['log_levels']['ERROR'] == 10
    meta = derive_report_meta(legacy, 'critical', '', [])
    # 旧报告：1 台离线（告警） + 当日 ERROR 10 条（严重）→ 总体严重，但摘要会说明原因
    assert meta['status'] == 'critical'
    assert '日志：当日新增 ERROR 日志 10 条' in meta['summary']
    assert '设备：1/1 台设备离线' in meta['summary']
    assert len(meta['categories']) == 5


def test_derive_report_meta_prefers_stored_fields():
    meta = derive_report_meta('# 任意内容', 'warning', '已有摘要', [
        {'code': 'device', 'label': '设备', 'level': 'warning', 'level_label': '告警', 'text': 'dev 离线'},
    ])
    assert meta['status'] == 'warning'
    assert meta['summary'] == '已有摘要'
    assert len(meta['categories']) == 1
    assert meta['categories'][0]['icon'] == 'fa-desktop'


def test_render_inspection_markdown_contains_judgement():
    data = _healthy_data()
    data['agent_name'] = '巡检日报 Agent'
    evaluation = evaluate_inspection(data)
    md = render_inspection_markdown('2026-12-16', data, evaluation)
    assert md.startswith('# 巡检日报 2026-12-16')
    assert '**结论摘要：**' in md
    assert '## 六、建议' in md
    assert '当日新增 ERROR 日志 0 条' not in md  # 无 ERROR 时不误导
