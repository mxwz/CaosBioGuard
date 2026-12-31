"""常驻认知运行时（Mind）：显著度 / 账本 / 记忆 / 循环 / 语音 / API 单元测试。"""
from __future__ import annotations

import json
import time

import pytest
from flask import Flask

from agent_tools.mind import voice as voice_mod
from agent_tools.mind.api import create_mind_blueprint
from agent_tools.mind.bus import EventBus
from agent_tools.mind.events import new_event
from agent_tools.mind.loop import MindLoop
from agent_tools.mind.salience import compute_salience, route_lane
from agent_tools.mind.service import MindService
from agent_tools.mind.store import MindStore
from agent_tools.mind.voice import SpeechService


def _fixed_ts(hour: int = 10, day: int = 1) -> float:
    """构造本地时间 2027-01-{day} {hour}:00:00 的时间戳。"""
    return time.mktime((2027, 1, day, hour, 0, 0, 0, 0, -1))


@pytest.fixture()
def store(tmp_path):
    return MindStore(str(tmp_path / 'mind.db'))


@pytest.fixture()
def service(store):
    return MindService(store=store, bus=EventBus(), clock=lambda: _fixed_ts(12))


# ---------------------------------------------------------------------------
# 显著度
# ---------------------------------------------------------------------------

def test_salience_first_seen_event_is_deliberate():
    event = new_event('auth.denied', {'subject': '张三', 'modality': 'face'},
                      node='pi-01', ts=_fixed_ts(10))
    result = compute_salience(event, baseline={'total': 0, 'hours': [0] * 24}, repeats=0)
    assert result.score >= 0.55
    assert route_lane(result.score) == 'deliberate'
    assert result.components['surprise'] == 1.0
    assert result.components['novelty'] == 1.0


def test_salience_common_event_falls_below_archive():
    event = new_event('auth.passed', {'subject': '张三', 'modality': 'face'},
                      node='pi-01', ts=_fixed_ts(9))
    hours = [0] * 24
    hours[9] = 200
    result = compute_salience(event, baseline={'total': 200, 'hours': hours}, repeats=0)
    assert result.score < 0.25
    assert route_lane(result.score) == 'drop'


def test_salience_habituation_and_feedback_bias():
    event = new_event('auth.denied', {'subject': '张三'}, node='pi-01', ts=_fixed_ts(10))
    baseline = {'total': 5, 'hours': [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 5] + [0] * 13}
    fresh = compute_salience(event, baseline=baseline, repeats=0)
    repeated = compute_salience(event, baseline=baseline, repeats=4)
    assert repeated.score < fresh.score
    assert repeated.components['habituation'] == pytest.approx(1 / (1 + 0.6 * 4), rel=1e-3)
    boosted = compute_salience(event, baseline=baseline, repeats=0,
                               feedback_bias={'important': 4, 'not_important': 0})
    assert boosted.score > fresh.score
    assert boosted.components['feedback'] == pytest.approx(1.5)


# ---------------------------------------------------------------------------
# 观察、账本与幂等
# ---------------------------------------------------------------------------

def test_observe_denied_writes_journal_and_dedupes(service):
    event = new_event('auth.denied', {'subject': '张三', 'modality': 'face', 'passed': False},
                      node='pi-01', source='sync', ts=_fixed_ts(3), dedupe_key='k-1')
    result = service.observe(event)
    assert result and result['lane'] == 'deliberate'
    assert result['engine'] == 'rule'
    journal = service.store.get_journal(result['journal_id'])
    assert journal['event_type'] == 'auth.denied'
    assert '认证拒绝' in journal['thought'] and '张三' in journal['thought']
    assert journal['hypotheses'] and journal['hypotheses'][0]['text']
    assert journal['suggested_actions']
    assert all(a['executed'] is False for a in journal['suggested_actions'])
    assert any(a['risk'] == 'L1' and a['needs_human'] for a in journal['suggested_actions'])
    # 白天 + 已署名 + 首次：规则审议不主动升级给人（只给建议）
    assert journal['needs_human'] is False
    # 同一 dedupe_key 重放：幂等忽略
    assert service.observe(event) is None
    assert service.ingest('auth.denied', {'subject': '张三'}, node='pi-01',
                          ts=_fixed_ts(3), dedupe_key='k-1')['duplicate'] is True
    assert service.store.count_events() == 1
    assert service.store.count_journal() == 1


def test_unknown_person_at_night_needs_human(service):
    result = service.ingest('auth.denied', {'subject': '未注册人员', 'modality': 'face'},
                            node='pi-01', ts=_fixed_ts(2))
    assert result['lane'] == 'deliberate'
    assert result['needs_human'] is True
    journal = service.store.get_journal(result['journal_id'])
    joined = ' '.join(h['text'] for h in journal['hypotheses'])
    assert '未注册人员' in joined


def test_archive_lane_does_not_think(service):
    hours = [0] * 24
    hours[9] = 30
    for _ in range(30):
        service.store.bump_baseline('auth.passed|pi-01', 9)
        service.store.set_setting('device_states', {})
    # 基线已热：常见通行 → 归档或略过，不应进入审议
    result = service.ingest('auth.passed', {'subject': '张三', 'modality': 'face'},
                            node='pi-01', ts=_fixed_ts(9))
    assert result['lane'] in ('archive', 'drop')
    assert service.store.count_journal(lane='deliberate') == 0


def test_attention_budget_downgrades_to_archive(service):
    service.store.set_setting('max_deliberations_per_hour', 1)
    first = service.ingest('auth.denied', {'subject': '甲'}, node='pi-01', ts=_fixed_ts(10))
    assert first['lane'] == 'deliberate'
    second = service.ingest('device.offline', {'last_seen': '2027-01-01 09:00:00'},
                            node='pi-02', ts=_fixed_ts(10))
    assert second['lane'] == 'archive' and second['reason'] == 'budget'
    assert '注意力预算' in service.store.get_journal(second['journal_id'])['thought']


def test_paused_mode_only_records_raw_events(service):
    service.pause()
    result = service.ingest('auth.denied', {'subject': '张三'}, node='pi-01', ts=_fixed_ts(10))
    assert result['lane'] == 'paused'
    assert service.store.count_events() == 1
    assert service.store.count_journal() == 0
    service.resume()
    result2 = service.ingest('auth.denied', {'subject': '李四'}, node='pi-01', ts=_fixed_ts(10))
    assert result2['lane'] == 'deliberate'


# ---------------------------------------------------------------------------
# LLM 审议与降级
# ---------------------------------------------------------------------------

def test_llm_think_parses_json_and_falls_back(store):
    def fake_llm(system_prompt, user_prompt):
        assert '观察模式' in system_prompt
        return '```json\n' + json.dumps({
            'thought': '模型认为这是一次深夜的异常尝试。',
            'hypotheses': [{'text': '陌生人试探', 'confidence': 0.7}],
            'suggested_actions': [{'action': '通知管理员', 'risk': 'L9', 'needs_human': True}],
            'needs_human': True,
            'confidence': 0.66,
        }, ensure_ascii=False) + '\n```'

    svc = MindService(store=store, bus=EventBus(), llm_caller=fake_llm, clock=lambda: _fixed_ts(12))
    result = svc.ingest('auth.denied', {'subject': '未注册人员'}, node='pi-01', ts=_fixed_ts(2))
    assert result['engine'] == 'llm' and result['needs_human'] is True
    journal = svc.store.get_journal(result['journal_id'])
    assert journal['thought'] == '模型认为这是一次深夜的异常尝试。'
    # 非法风险等级被规整为 L2，并始终带 executed=False
    action = journal['suggested_actions'][0]
    assert action['risk'] == 'L2' and action['executed'] is False

    def broken_llm(system_prompt, user_prompt):
        return '这不是 JSON'

    svc2 = MindService(store=store, bus=EventBus(), llm_caller=broken_llm, clock=lambda: _fixed_ts(12))
    result2 = svc2.ingest('auth.denied', {'subject': '王五'}, node='pi-01', ts=_fixed_ts(11))
    assert result2['engine'] == 'rule'  # 模型输出无效 → 静默回退规则


# ---------------------------------------------------------------------------
# 反馈偏置
# ---------------------------------------------------------------------------

def test_feedback_updates_bias_and_boosts_later_salience(service):
    first = service.ingest('auth.denied', {'subject': '张三'}, node='pi-01', ts=_fixed_ts(10))
    updated = service.feedback(first['journal_id'], 'important', '这类拒绝要第一时间看')
    assert updated['feedback'] == 'important'
    bias = service.store.get_setting('feedback_bias')
    assert bias['auth.denied']['important'] == 1
    with pytest.raises(ValueError):
        service.feedback(first['journal_id'], 'bad-verdict')
    assert service.feedback(999999, 'important') is None


# ---------------------------------------------------------------------------
# 复盘与记忆
# ---------------------------------------------------------------------------

def test_reflect_creates_memories_and_self_state(service):
    for i in range(3):
        service.ingest('auth.denied', {'subject': f'访客{i}', 'modality': 'face'},
                       node='pi-01', ts=_fixed_ts(14, day=1))
    service.ingest('auth.passed', {'subject': '张三', 'modality': 'face'},
                   node='pi-01', ts=_fixed_ts(9, day=1))
    summary = service.reflect(now=_fixed_ts(23, day=1))
    assert summary['events'] == 4
    assert summary['memories_created'] >= 3  # 日报 + 时段规律 + 自我状态
    assert '复盘' in summary['content']
    memories = {m['key']: m for m in service.store.list_memories(limit=50)}
    daily_key = 'daily:2027-01-01:pi-01'
    assert daily_key in memories
    assert '拒绝 3 次' in memories[daily_key]['content']
    assert '14 点' in memories[daily_key]['content']
    assert 'pattern:hour:auth.denied:pi-01:14' in memories
    assert memories['self.state']['kind'] == 'self'
    assert '持续观察' in memories['self.state']['content']
    reflections = service.store.list_reflections(limit=5)
    assert reflections and reflections[0]['memories_created'] == summary['memories_created']
    # 再次复盘同一窗口：记忆是更新而不是重复新增
    again = service.reflect(now=_fixed_ts(23, day=1) + 60)
    assert again['events'] == 0
    assert service.store.count_memories() == len(memories)


def test_reflect_llm_summary(store):
    def llm(system_prompt, user_prompt):
        assert '第一人称' in system_prompt
        return json.dumps({'summary': '今天主要是三次访客拒绝，需要留意 14 点前后。',
                           'questions': ['14 点的访客是否登记过？']}, ensure_ascii=False)

    svc = MindService(store=store, bus=EventBus(), llm_caller=llm, clock=lambda: _fixed_ts(23))
    svc.ingest('auth.denied', {'subject': '访客'}, node='pi-01', ts=_fixed_ts(14))
    summary = svc.reflect(now=_fixed_ts(23))
    assert summary['engine'] == 'llm'
    assert summary['content'].startswith('今天主要是三次访客拒绝')
    assert '待查：14 点的访客是否登记过？' in summary['content']


# ---------------------------------------------------------------------------
# 设备探针（世界模型）
# ---------------------------------------------------------------------------

class FakeDB:
    def __init__(self):
        self.devices = [
            {'device_id': 'pi-01', 'is_online': True, 'last_seen': '2027-01-01 09:00:00'},
            {'device_id': 'pi-02', 'is_online': False, 'last_seen': '2027-01-01 08:00:00'},
        ]

    def get_all_devices(self):
        return [dict(d) for d in self.devices]


def test_probe_emits_only_on_state_transitions(store):
    db = FakeDB()
    svc = MindService(store=store, bus=EventBus(), db_manager=db, clock=lambda: _fixed_ts(12))
    first = svc.probe_devices(now=_fixed_ts(12))
    assert first['ok'] and first['events'] == []  # 首次只建立快照，不制造噪声
    assert store.get_setting('device_states') == {'pi-01': True, 'pi-02': False}

    db.devices[0]['is_online'] = False
    second = svc.probe_devices(now=_fixed_ts(12) + 60)
    assert len(second['events']) == 1 and second['events'][0]['lane'] == 'deliberate'
    journal = store.list_journal(limit=5)[0]
    assert journal['event_type'] == 'device.offline' and journal['node'] == 'pi-01'
    assert journal['needs_human'] is True
    assert any(h['text'] == '网络中断' for h in journal['hypotheses'])

    db.devices[0]['is_online'] = True
    third = svc.probe_devices(now=_fixed_ts(12) + 120)
    assert len(third['events']) == 1
    assert store.list_events(limit=1)[0]['type'] == 'device.online'


# ---------------------------------------------------------------------------
# 常驻循环
# ---------------------------------------------------------------------------

def test_mind_loop_consumes_bus_and_stops(service):
    loop = MindLoop(service, poll_interval=0.02, idle_tick=0.2)
    loop.start()
    try:
        assert service.loop_running is True
        service.bus.publish(new_event('auth.denied', {'subject': '张三'}, node='pi-01',
                                      ts=_fixed_ts(10), dedupe_key='loop-1'))
        deadline = time.time() + 3.0
        while time.time() < deadline and service.store.count_journal() == 0:
            time.sleep(0.02)
        assert service.store.count_journal() == 1
        assert service.store.list_journal()[0]['event_type'] == 'auth.denied'
    finally:
        loop.stop()
    assert service.loop_running is False
    assert loop.alive is False


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(service):
    app = Flask(__name__)
    app.register_blueprint(create_mind_blueprint(service))
    app.config['TESTING'] = True
    return app.test_client()


def test_api_status_events_feedback_and_pause(client, service):
    resp = client.get('/api/mind/status')
    assert resp.status_code == 200 and resp.get_json()['status'] == 'ok'

    resp = client.post('/api/mind/events', json={
        'type': 'auth.denied', 'node': 'pi-01', 'ts': _fixed_ts(2),
        'payload': {'subject': '未注册人员', 'modality': 'face'}, 'dedupe_key': 'api-1',
    })
    body = resp.get_json()
    assert resp.status_code == 201 and body['result']['lane'] == 'deliberate'
    journal_id = body['result']['journal_id']

    resp = client.post('/api/mind/events', json={'payload': {}})
    assert resp.status_code == 400

    resp = client.post('/api/mind/feedback', json={'journal_id': journal_id, 'verdict': 'important'})
    assert resp.status_code == 200 and resp.get_json()['journal']['feedback'] == 'important'
    resp = client.post('/api/mind/feedback', json={'journal_id': 9999, 'verdict': 'important'})
    assert resp.status_code == 404

    resp = client.get('/api/mind/journal?lane=deliberate')
    assert resp.status_code == 200 and len(resp.get_json()['journal']) == 1
    resp = client.get('/api/mind/memories')
    assert resp.status_code == 200

    resp = client.post('/api/mind/reflections')
    assert resp.status_code == 200 and resp.get_json()['reflection']['events'] == 1
    resp = client.get('/api/mind/memories')
    assert any(m['kind'] == 'semantic' for m in resp.get_json()['memories'])

    resp = client.post('/api/mind/pause')
    assert resp.status_code == 200 and resp.get_json()['runtime']['paused'] is True
    resp = client.post('/api/mind/resume')
    assert resp.json['runtime']['paused'] is False


# ---------------------------------------------------------------------------
# 动作租约（阶段 2 基础）
# ---------------------------------------------------------------------------

def test_lease_is_exclusive_expires_and_releases(store):
    lease = store.acquire_lease('l-1', 'speaker:pi-01', purpose='临时播报',
                                ttl_seconds=5, snapshot={'volume': 60}, now=1000.0)
    assert lease and lease['state'] == 'active' and lease['snapshot'] == {'volume': 60}
    assert store.acquire_lease('l-2', 'speaker:pi-01', ttl_seconds=5, now=1001.0) is None
    expired = store.expire_leases(now=1006.0)
    assert [item['id'] for item in expired] == ['l-1']
    assert store.get_lease('l-1')['state'] == 'expired'
    lease2 = store.acquire_lease('l-2', 'speaker:pi-01', ttl_seconds=5, now=1007.0)
    assert lease2 and lease2['id'] == 'l-2'
    released = store.release_lease('l-2', reason='done', now=1008.0)
    assert released['state'] == 'released' and released['release_reason'] == 'done'
    assert store.list_active_leases(now=1008.0) == []


# ---------------------------------------------------------------------------
# 生成式表达（语音合成与播放，无预设话术）
# ---------------------------------------------------------------------------

def test_voice_validation_and_backend_fallback(monkeypatch):
    svc = SpeechService(provider_store=None)
    assert svc.synthesize('')['ok'] is False
    assert svc.synthesize('字' * 2000)['ok'] is False

    called = []

    def fail_espeak(text, **kwargs):
        called.append('espeak')
        return {'ok': False, 'engine': 'espeak', 'error': 'no espeak'}

    def fail_pyttsx3(text, **kwargs):
        called.append('pyttsx3')
        return {'ok': False, 'engine': 'pyttsx3', 'error': 'no pyttsx3'}

    def ok_sapi(text, **kwargs):
        called.append('sapi')
        return {'ok': True, 'engine': 'windows_sapi', 'audio': b'RIFF' + b'0' * 30, 'mime': 'audio/wav'}

    monkeypatch.setattr(voice_mod, 'synthesize_with_espeak', fail_espeak)
    monkeypatch.setattr(voice_mod, 'synthesize_with_pyttsx3', fail_pyttsx3)
    monkeypatch.setattr(voice_mod, 'synthesize_with_windows_sapi', ok_sapi)
    monkeypatch.setattr(voice_mod.os, 'name', 'nt')

    res = svc.synthesize('请离开此区域')
    assert res['ok'] is True and res['engine'] == 'windows_sapi'
    assert called == ['espeak', 'pyttsx3', 'sapi']
    assert [a['engine'] for a in res['attempts']] == ['espeak', 'pyttsx3']

    # 播放失败不冒充成功
    bad_play = svc.speak('测试', player=lambda audio: {'ok': False, 'error': '无声卡'})
    assert bad_play['ok'] is False and bad_play['stage'] == 'play'
    good_play = svc.speak('测试', player=lambda audio: {'ok': True, 'device': 'mock'})
    assert good_play['ok'] is True and good_play['engine'] == 'windows_sapi'


def test_voice_provider_tts_preferred(monkeypatch):
    class ProviderStore:
        def get_default_provider(self):
            return {'id': 'p1', 'name': 'Mock', 'kind': 'openai', 'base_url': 'http://127.0.0.1:9/v1',
                    'api_key': 'k', 'model': 'chat', 'enabled': True}

    def ok_provider(text, provider, **kwargs):
        assert provider['base_url'].startswith('http://127.0.0.1:9')
        return {'ok': True, 'engine': 'provider:tts-1', 'audio': b'RIFF' + b'0' * 30, 'mime': 'audio/wav'}

    def should_not_run(*args, **kwargs):
        raise AssertionError('provider 成功时不应尝试本机后端')

    monkeypatch.setattr(voice_mod, 'synthesize_with_provider', ok_provider)
    monkeypatch.setattr(voice_mod, 'synthesize_with_espeak', should_not_run)
    svc = SpeechService(provider_store=ProviderStore())
    desc = svc.describe_backends()
    assert desc['provider_tts'] is True and desc['provider_name'] == 'Mock'
    res = svc.synthesize('现场播报测试')
    assert res['ok'] is True and res['engine'] == 'provider:tts-1'
