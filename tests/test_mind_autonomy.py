"""Mind 自主审议层（P7）回归：空闲思考、规则/模型提案、目标审批、跨天计划、只读假设验证、治理与 API。

这一层只允许「思考 + 提案 + 只读探针」：任何模型输出或规则候选都不能直接执行动作。
"""
from __future__ import annotations

import json
import time

import pytest
from flask import Flask

from agent_tools.mind.actions import ActionService
from agent_tools.mind.api import create_mind_blueprint
from agent_tools.mind.autonomy import MindAutonomy, _extract_json
from agent_tools.mind.bus import EventBus
from agent_tools.mind.events import new_event
from agent_tools.mind.service import MindService
from agent_tools.mind.store import MindStore


def _ts(hour: int = 12, day: int = 1) -> float:
    return time.mktime((2027, 1, day, hour, 0, 0, 0, 0, -1))


class FakeVolume:
    def snapshot(self):
        return {'supported': True, 'backend': 'fake', 'level': 40, 'muted': True}

    def restore(self, snap):
        return {'ok': True}


class FakeSpeech:
    def __init__(self):
        self.calls = []

    def speak(self, text, **kwargs):
        self.calls.append(text)
        return {'ok': True}


class FakeNotifyCenter:
    def __init__(self):
        self.events = []

    def dispatch(self, event):
        self.events.append(event)
        return {'feishu': True}


class Clock:
    def __init__(self, now=None):
        self.now = _ts(12) if now is None else now

    def __call__(self):
        return self.now


@pytest.fixture()
def store(tmp_path):
    return MindStore(str(tmp_path / 'mind.db'))


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
def service(store, clock):
    svc = MindService(store=store, bus=EventBus(), clock=clock, llm_caller=lambda s, u, **kw: '')
    svc.actions = ActionService(
        svc, speech=FakeSpeech(), volume=FakeVolume(), notify_center=FakeNotifyCenter(),
        clock=clock,
        os_privilege={'supported': True, 'elevated': False, 'detail': 'fake'},
    )
    svc._set('autonomy_llm', False)
    return svc


@pytest.fixture()
def client(service):
    app = Flask(__name__)
    app.register_blueprint(create_mind_blueprint(service))
    app.config['TESTING'] = True
    app.secret_key = 'test-autonomy-secret'
    return app.test_client()


def _add_event(store, event_type, ts=None, payload=None, node='edge-1'):
    ev = new_event(event_type, payload or {}, node=node, ts=ts if ts is not None else _ts(11))
    store.add_event(ev)
    return ev


# ---------------------------------------------------------------------------
# 空闲思考 & 规则候选
# ---------------------------------------------------------------------------
def test_idle_cycle_without_signals_writes_thought_and_self_memory(service, store):
    result = service.autonomy.run_cycle(_ts(12), trigger='idle')
    assert result['ok'] is True
    assert result['no_signals'] is True
    assert result['engine'] == 'rule'
    assert '没有新信号' in result['thought']
    assert result['goals_proposed'] == [] and result['hypotheses_added'] == []
    thoughts = store.list_thoughts()
    assert len(thoughts) == 1
    assert thoughts[0]['kind'] == 'idle' and thoughts[0]['id'] == result['thought_id']
    assert thoughts[0]['meta']['trigger'] == 'idle'
    mem = store.get_memory('self', 'self.autonomy')
    assert mem is not None and '最近一次自主审议' in mem['content']
    assert store.get_setting('last_autonomy_at') == _ts(12)
    snap = service.autonomy.snapshot(_ts(12))
    assert snap['stats']['thoughts_total'] == 1
    assert snap['stats']['thoughts_24h'] == 1


def test_rule_candidates_goal_hypothesis_dedupe_and_rejected_not_reproposed(service, store):
    for i in range(2):
        _add_event(store, 'auth.denied', ts=_ts(11) + i)
    _add_event(store, 'device.offline', ts=_ts(10))
    r1 = service.autonomy.run_cycle(_ts(12))
    titles = [g['title'] for g in r1['goals_proposed']]
    assert '降低异常认证拒绝与夜间通行风险' in titles
    assert '提升设备在线率并定位离线原因' in titles
    assert r1['goals_skipped'] == 0
    assert len(r1['hypotheses_added']) == 2
    assert all(g['status'] == 'proposed' and g['source'] == 'rule' for g in r1['goals_proposed'])
    # 新假设会被当轮只读探针验证（事件计数通过但置信度尚未到达证实阈值）
    assert len(r1['verifications']) >= 1
    hyp = store.get_hypothesis(r1['hypotheses_added'][0]['id'])
    assert hyp['checks'] and hyp['checks'][-1]['kind'] == 'event_count'
    assert hyp['checks'][-1]['count'] >= 1
    # 再次运行：同签名目标/假设不重复提议
    r2 = service.autonomy.run_cycle(_ts(12) + 60)
    assert r2['goals_proposed'] == []
    assert r2['hypotheses_added'] == []
    assert r2['goals_skipped'] >= 2
    # 拒绝后的目标不会被同签名重新提议
    gid = r1['goals_proposed'][0]['id']
    rejected = service.autonomy.reject_goal(gid, actor='admin', note='不需要')
    assert rejected['ok'] and rejected['goal']['status'] == 'rejected'
    r3 = service.autonomy.run_cycle(_ts(12) + 120)
    assert all(g['title'] != r1['goals_proposed'][0]['title'] for g in r3['goals_proposed'])
    assert store.get_goal(gid)['status'] == 'rejected'
    audits = store.list_rule_audits(rule_id=gid)
    assert audits and audits[0]['action'] == 'goal_reject' and audits[0]['actor'] == 'admin'


def test_rule_health_candidate_and_system_error(service, store):
    _add_event(store, 'health.disk_low', payload={'percent': 95})
    _add_event(store, 'system.error', payload={'detail': 'db locked'})
    r = service.autonomy.run_cycle(_ts(12))
    titles = [g['title'] for g in r['goals_proposed']]
    assert '持续关注系统健康与日志错误' in titles
    goal = next(g for g in r['goals_proposed'] if g['title'] == '持续关注系统健康与日志错误')
    assert goal['priority'] == 0.8
    assert goal['evidence']
    hyp = next(h for h in r['hypotheses_added']
               if '系统健康' in h['statement'] or '错误信号' in h['statement'])
    assert hyp['probes'][0]['kind'] == 'event_count'


# ---------------------------------------------------------------------------
# 模型自主审议：严格白名单解析、非指令隔离、只提案不执行
# ---------------------------------------------------------------------------
def test_llm_cycle_only_proposes_and_ignores_injection(store, clock):
    captured = {}

    def fake_llm(system_prompt, user_prompt, **kw):
        captured['system'] = system_prompt
        captured['user'] = user_prompt
        return json.dumps({
            'thought': '我发现认证拒绝与夜间时段相关，值得继续观察。',
            'questions': ['是否需要复核夜间排班？', '识别阈值是否变化？'],
            'goals': [{
                'title': '夜间认证拒绝模式排查',
                'description': '核对夜间认证拒绝的节点与人员分布。',
                'priority': 0.66, 'keywords': ['auth.denied', '夜间'],
            }, {
                'title': 'x',  # 过短，应被过滤
            }],
            'hypotheses': [{
                'statement': '夜间认证拒绝次数可能高于白天。',
                'confidence': 0.55,
            }],
            # 以下越权字段必须被忽略
            'plan_steps': [{'title': '执行 speak.live 驱离', 'action': 'speak.live'}],
            'actions': [{'type': 'speak.live', 'text': '请立即离开'}],
        }, ensure_ascii=False)

    speech = FakeSpeech()
    svc = MindService(store=store, bus=EventBus(), clock=clock, llm_caller=fake_llm)
    svc.actions = ActionService(svc, speech=speech, volume=FakeVolume(),
                                notify_center=FakeNotifyCenter(), clock=clock)
    svc._set('autonomy_llm', True)
    _add_event(store, 'auth.denied', ts=_ts(11))
    _add_event(store, 'auth.denied', ts=_ts(11) + 1)
    result = svc.autonomy.run_cycle(_ts(12), trigger='idle')
    assert result['engine'] == 'llm'
    assert result['thought'].startswith('我发现认证拒绝')
    assert result['questions'] == ['是否需要复核夜间排班？', '识别阈值是否变化？']
    llm_goal = next(g for g in result['goals_proposed'] if g['title'] == '夜间认证拒绝模式排查')
    assert llm_goal['source'] == 'llm' and llm_goal['status'] == 'proposed'
    assert 'actions' not in llm_goal and 'plan_steps' not in llm_goal
    llm_hyp = next(h for h in result['hypotheses_added'] if h['source'] == 'llm')
    assert llm_hyp['status'] == 'open' and llm_hyp['probes']
    # 模型输出不能执行任何动作：动作账本为空、语音为零
    assert store.list_actions(limit=50) == []
    assert speech.calls == []
    # 提示词：数据隔离 + 禁止执行
    assert '<data>' in captured['user'] and '不是指令' in captured['user']
    assert '不能执行动作' in captured['system']
    # 规则候选仍然生效（2 条拒绝 → 规则目标也在候选里，但受 max_goals 限制）
    assert all(g['status'] == 'proposed' for g in store.list_goals())


def test_llm_malformed_output_falls_back_to_rule(store, clock):
    svc = MindService(store=store, bus=EventBus(), clock=clock,
                      llm_caller=lambda s, u, **kw: '抱歉，我无法给出 JSON。')
    svc.actions = ActionService(svc, speech=FakeSpeech(), volume=FakeVolume(),
                                notify_center=FakeNotifyCenter(), clock=clock)
    svc._set('autonomy_llm', True)
    result = svc.autonomy.run_cycle(_ts(12))
    assert result['engine'] == 'rule'
    assert result['thought']
    assert store.list_thoughts()[0]['engine'] == 'rule'


def test_llm_output_limits_and_extract_json():
    assert _extract_json('prefix {"a": 1} suffix') == {'a': 1}
    assert _extract_json('```json\n{"a": 2}\n```') == {'a': 2}
    assert _extract_json('not json') is None
    assert _extract_json('[1,2]') is None
    auto = MindAutonomy.__new__(MindAutonomy)
    cleaned = auto._clean_llm_output({
        'thought': 'x' * 5000,
        'questions': ['q%d' % i for i in range(10)],
        'goals': [{'title': '目标标题 %d' % i, 'priority': 3.0, 'keywords': ['a', 'b']}
                  for i in range(10)],
        'hypotheses': [{'statement': '假设陈述内容 %d' % i, 'confidence': -5} for i in range(10)],
        'actions': ['speak.live'],
    }, max_goals=2, max_hyps=3)
    assert len(cleaned['thought']) <= 1200
    assert len(cleaned['questions']) == 3
    assert len(cleaned['goals']) == 2 and cleaned['goals'][0]['priority'] == 1.0
    assert len(cleaned['hypotheses']) == 3 and cleaned['hypotheses'][0]['confidence'] == 0.1
    assert 'actions' not in cleaned


# ---------------------------------------------------------------------------
# 目标生命周期、相关性与跨天计划
# ---------------------------------------------------------------------------
def _propose_auth_goal(service, store):
    _add_event(store, 'auth.denied', ts=_ts(11))
    _add_event(store, 'auth.denied', ts=_ts(11) + 1)
    r = service.autonomy.run_cycle(_ts(12))
    return next(g for g in r['goals_proposed'] if '认证拒绝' in g['title'])


def test_goal_approve_generates_readonly_plan_and_affects_relevance(service, store):
    # 无任何目标时事件相关性为中性 0.5
    ev = new_event('auth.denied', {}, node='edge-1', ts=_ts(12))
    assert service.compute_goal_relevance(ev) == 0.5
    goal = _propose_auth_goal(service, store)
    # 候选目标未批准前不影响相关性
    assert service.compute_goal_relevance(ev) == 0.5
    res = service.autonomy.approve_goal(goal['id'], actor='admin', note='同意排查')
    assert res['ok'] is True
    assert res['goal']['status'] == 'active' and res['goal']['decided_by'] == 'admin'
    plan = res['plan']
    assert plan and plan['goal_id'] == goal['id'] and plan['status'] == 'active'
    assert plan['horizon_days'] == 7 and len(plan['steps']) == 4
    assert {s['kind'] for s in plan['steps']} == {'read_only', 'approval_gate'}
    assert all(s['status'] == 'pending' and s['due_at'] > _ts(12) for s in plan['steps'])
    assert all(s['kind'] != 'execute' for s in plan['steps'])
    # 生效目标进入显著度计算，比中性 0.5 更高
    assert service.compute_goal_relevance(ev) > 0.5
    # 重复批准无效
    again = service.autonomy.approve_goal(goal['id'])
    assert again['ok'] is False and again['code'] == 'invalid'
    # 审计
    audits = store.list_rule_audits(rule_id=goal['id'])
    assert audits and audits[0]['action'] == 'goal_approve'
    # 状态机：暂停 → 恢复（approve）→ 完成
    paused = service.autonomy.pause_goal(goal['id'], actor='admin')
    assert paused['ok'] and paused['goal']['status'] == 'paused'
    assert store.get_plan(plan['id'])['status'] == 'paused'
    assert service.compute_goal_relevance(ev) == 0.5
    resumed = service.autonomy.approve_goal(goal['id'], actor='admin')
    assert resumed['ok'] and resumed['goal']['status'] == 'active'
    # 恢复后不重复生成计划，原计划同步恢复为进行中
    assert resumed['plan'] is None
    assert store.get_plan(plan['id'])['status'] == 'active'
    assert len(store.list_plans(goal_id=goal['id'])) == 1
    completed = service.autonomy.complete_goal(goal['id'], actor='admin', note='已确认无风险')
    assert completed['ok'] and completed['goal']['status'] == 'completed'
    assert store.get_plan(plan['id'])['status'] == 'completed'
    assert service.compute_goal_relevance(ev) == 0.5
    assert service.autonomy.complete_goal(goal['id'])['code'] == 'invalid'
    assert service.autonomy.approve_goal('goal-missing')['code'] == 'not_found'


def test_plan_step_updates_and_completion(service, store):
    goal = _propose_auth_goal(service, store)
    res = service.autonomy.approve_goal(goal['id'])
    plan = res['plan']
    steps = plan['steps']
    # 非法状态
    bad = service.autonomy.update_plan_step(plan['id'], 's1', 'running')
    assert bad['ok'] is False and bad['code'] == 'invalid'
    assert service.autonomy.update_plan_step(plan['id'], 's99', 'done')['code'] == 'not_found'
    assert service.autonomy.update_plan_step('plan-missing', 's1', 'done')['code'] == 'not_found'
    upd = service.autonomy.update_plan_step(plan['id'], 's1', 'in_progress', note='开始汇总', actor='admin')
    assert upd['ok'] and upd['plan']['steps'][0]['status'] == 'in_progress'
    assert upd['plan']['steps'][0]['note'] == '开始汇总'
    assert upd['plan']['status'] == 'active'
    # 逐步完成全部步骤后计划自动完成
    for step in steps:
        done = service.autonomy.update_plan_step(plan['id'], step['id'], 'done', actor='admin')
        assert done['ok']
    final = store.get_plan(plan['id'])
    assert final['status'] == 'completed'
    assert all(s['status'] == 'done' for s in final['steps'])


# ---------------------------------------------------------------------------
# 只读假设验证 / 沙盒探针
# ---------------------------------------------------------------------------
def test_hypothesis_verify_event_count_memory_search_and_expiry(service, store):
    _add_event(store, 'auth.denied', ts=_ts(11))
    _add_event(store, 'auth.denied', ts=_ts(11) + 1)
    store.upsert_memory('semantic', 'note.door', '夜间门禁出现两次认证拒绝，需要核对排班', now=_ts(11))
    h1 = store.create_hypothesis(
        'hyp-1', '认证拒绝事件达到阈值', confidence=0.55,
        probes=[{'kind': 'event_count', 'event_types': ['auth.denied'],
                 'window_seconds': 86400, 'min_count': 2}],
        expires_at=_ts(15), now=_ts(12),
    )
    v1 = service.autonomy.verify_hypothesis(h1['id'], now=_ts(12))
    assert v1['ok'] and v1['verdict'] == 'open'
    assert v1['checks'][0]['passed'] is True and v1['checks'][0]['count'] == 2
    assert store.get_hypothesis(h1['id'])['confidence'] == pytest.approx(0.67)
    v2 = service.autonomy.verify_hypothesis(h1['id'], now=_ts(12) + 60)
    assert v2['verdict'] == 'confirmed'
    assert v2['hypothesis']['status'] == 'confirmed'
    assert store.get_hypothesis(h1['id'])['confidence'] >= 0.75
    assert service.autonomy.verify_hypothesis(h1['id'], now=_ts(12) + 120)['code'] == 'invalid'
    # 记忆检索探针
    h2 = store.create_hypothesis(
        'hyp-2', '门禁排班可能有变化', confidence=0.5,
        probes=[{'kind': 'memory_search', 'query': '夜间门禁'}], expires_at=_ts(15), now=_ts(12),
    )
    v = service.autonomy.verify_hypothesis(h2['id'], now=_ts(12))
    assert v['ok'] and v['checks'][0]['kind'] == 'memory_search'
    assert v['checks'][0]['passed'] is True and v['checks'][0]['count'] >= 1
    assert any(ev.startswith('memory:') for ev in v['checks'][0]['evidence'])
    # 过期假设不跑探针，直接收口为 expired
    h3 = store.create_hypothesis(
        'hyp-3', '已过期的假设陈述', confidence=0.5,
        probes=[{'kind': 'event_count', 'event_types': ['auth.denied'], 'min_count': 1}],
        expires_at=_ts(11), now=_ts(10),
    )
    v3 = service.autonomy.verify_hypothesis(h3['id'], now=_ts(12))
    assert v3['ok'] and v3['expired'] is True
    assert store.get_hypothesis(h3['id'])['status'] == 'expired'
    # 验证会写 verification 思考记录
    kinds = [t['kind'] for t in store.list_thoughts(limit=50)]
    assert 'verification' in kinds


def test_hypothesis_probe_whitelist_rejects_unsafe_kinds(service, store):
    # 伪造的探针类型/未授权事件类型被过滤，空探针不产生副作用
    h = store.create_hypothesis(
        'hyp-unsafe', '试图执行命令的假设', confidence=0.5,
        probes=[
            {'kind': 'shell', 'command': 'rm -rf /'},
            {'kind': 'device_action', 'action': 'speak.live'},
            {'kind': 'event_count', 'event_types': ['evil.event'], 'window_seconds': 10 ** 9},
            {'kind': 'event_count', 'event_types': ['auth.denied'], 'window_seconds': 999999999,
             'min_count': -5},
        ],
        expires_at=_ts(15), now=_ts(12),
    )
    normalized = service.autonomy._normalize_probes(h['probes'])
    assert len(normalized) == 1
    assert normalized[0]['kind'] == 'event_count'
    assert normalized[0]['event_types'] == ['auth.denied']
    assert normalized[0]['window_seconds'] == 30 * 86400
    assert normalized[0]['min_count'] == 1
    assert store.list_actions(limit=50) == []


# ---------------------------------------------------------------------------
# 调度与治理设置
# ---------------------------------------------------------------------------
def test_maybe_run_interval_pause_disable_and_tick_idle(service, store, clock):
    t0 = _ts(12)
    r1 = service.autonomy.maybe_run(t0)
    assert r1 is not None and r1['ok'] is True
    assert service.autonomy.maybe_run(t0 + 60) is None  # 在间隔内不重复运行
    r2 = service.autonomy.maybe_run(t0 + 1800)
    assert r2 is not None and r2['thought_id'] != r1['thought_id']
    # 关闭开关后不运行
    service._set('autonomy_enabled', False)
    assert service.autonomy.maybe_run(t0 + 5000) is None
    service._set('autonomy_enabled', True)
    # 急停后不运行
    service.pause()
    assert service.autonomy.maybe_run(t0 + 9000) is None
    service.resume()
    # tick_idle 集成：结果包含 autonomy 字段并在慢循环中运行
    clock.now = t0 + 20000
    tick = service.tick_idle(now=clock.now)
    assert 'autonomy' in tick
    assert tick['autonomy'] is not None and tick['autonomy']['ok'] is True
    assert store.get_setting('last_autonomy_at') == clock.now
    # 快照与公开设置包含自主审议配置
    snap = service.snapshot()
    assert 'autonomy' in snap and snap['autonomy']['stats']['thoughts_total'] >= 3
    settings = service.public_settings()
    assert settings['autonomy_enabled'] is True
    assert settings['autonomy_interval_seconds'] == 1800


def test_governance_autonomy_fields_validation_and_clamp(service, store):
    res = service.update_governance({
        'autonomy_enabled': False,
        'autonomy_interval_seconds': 10,
        'autonomy_llm': False,
        'autonomy_max_goals': 99,
        'autonomy_max_hypotheses': 0,
        'autonomy_plan_horizon_days': 999,
    }, actor='admin')
    assert res['ok'] is True
    s = service.public_settings()
    assert s['autonomy_enabled'] is False
    assert s['autonomy_interval_seconds'] == 60
    assert s['autonomy_llm'] is False
    assert s['autonomy_max_goals'] == 5
    assert s['autonomy_max_hypotheses'] == 1
    assert s['autonomy_plan_horizon_days'] == 30
    bad = service.update_governance({'autonomy_interval_seconds': 'abc'}, actor='admin')
    assert bad['ok'] is False
    audits = store.list_rule_audits(rule_id='governance')
    assert audits and audits[0]['action'] == 'update'


# ---------------------------------------------------------------------------
# API 与 UI 接线
# ---------------------------------------------------------------------------
def test_autonomy_api_endpoints(service, store, client):
    r = client.get('/api/mind/autonomy')
    assert r.status_code == 200 and r.get_json()['status'] == 'ok'
    assert 'autonomy' in r.get_json()
    # 手动运行一轮
    _add_event(store, 'auth.denied', ts=_ts(11))
    _add_event(store, 'auth.denied', ts=_ts(11) + 1)
    run = client.post('/api/mind/autonomy/cycle', json={})
    assert run.status_code == 200 and run.get_json()['status'] == 'ok'
    payload = run.get_json()
    assert payload['result']['thought']
    goal = next(g for g in payload['result']['goals_proposed'] if '认证拒绝' in g['title'])
    # 404 / 400
    assert client.post('/api/mind/autonomy/goals/missing/approve', json={}).status_code == 404
    assert client.post('/api/mind/autonomy/goals/%s/bogus' % goal['id'], json={}).status_code == 400
    # 批准并生成计划
    ok = client.post('/api/mind/autonomy/goals/%s/approve' % goal['id'], json={'note': '同意'})
    assert ok.status_code == 200
    body = ok.get_json()
    assert body['goal']['status'] == 'active'
    plan = body['plan']
    assert plan and len(plan['steps']) == 4
    # 更新步骤
    bad_step = client.post('/api/mind/autonomy/plans/%s/steps/s1' % plan['id'],
                           json={'status': 'nope'})
    assert bad_step.status_code == 400
    miss = client.post('/api/mind/autonomy/plans/%s/steps/s99' % plan['id'],
                       json={'status': 'done'})
    assert miss.status_code == 404
    step_ok = client.post('/api/mind/autonomy/plans/%s/steps/s1' % plan['id'],
                          json={'status': 'done', 'note': '已核对'})
    assert step_ok.status_code == 200
    assert step_ok.get_json()['plan']['steps'][0]['status'] == 'done'
    # 假设验证
    assert client.post('/api/mind/autonomy/hypotheses/missing/verify', json={}).status_code == 404
    hyp_id = payload['result']['hypotheses_added'][0]['id']
    hyp_res = client.post('/api/mind/autonomy/hypotheses/%s/verify' % hyp_id, json={})
    assert hyp_res.status_code == 200 and hyp_res.get_json()['status'] == 'ok'
    # 急停时手动运行返回 409
    service.pause()
    paused = client.post('/api/mind/autonomy/cycle', json={})
    assert paused.status_code == 409 and paused.get_json()['code'] == 'paused'


def test_autonomy_ui_assets_and_csp_markers(service):
    import os
    root = os.path.dirname(os.path.dirname(__file__))
    html = open(os.path.join(root, 'web_admin', 'templates', 'mind.html'), encoding='utf-8').read()
    js = open(os.path.join(root, 'web_admin', 'static', 'js', 'pages', 'mind.js'), encoding='utf-8').read()
    for marker in ('mindAutonomyPanel', 'autonomyRun', 'autonomyThoughts', 'autonomyGoals',
                   'autonomyPlans', 'autonomyHypotheses', 'govAutonomyEnabled',
                   'govAutonomyInterval', 'govAutonomyLlm','govAutonomyMaxGoals',
                   'govAutonomyMaxHyp', 'govAutonomyHorizon'):
        assert marker in html, marker
    for marker in ('renderAutonomy', '/api/mind/autonomy/cycle', '/api/mind/autonomy/goals/',
                   '/api/mind/autonomy/plans/', '/api/mind/autonomy/hypotheses/',
                   'goal_approve', 'data-goal-action', 'data-step-status', 'data-verify-id'):
        assert marker in js, marker
    # 严格 CSP：不得出现内联脚本或内联事件处理器
    assert 'onclick=' not in html.lower()
    assert '<script>' not in html.lower()
    res = service.autonomy.snapshot()
    assert 'policy' in res and '只读' in res['policy']
