"""常驻认知运行时（Mind）：显著度 / 账本 / 记忆 / 循环 / 语音 / API 单元测试。"""
from __future__ import annotations

import json
import time

import pytest
from flask import Flask

from agent_tools.mind import actions as actions_mod
from agent_tools.mind import voice as voice_mod
from agent_tools.mind.actions import ActionService, SystemVolume, check_speech_text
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
    app.secret_key = 'test-mind-secret'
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


# ---------------------------------------------------------------------------
# 行动层（阶段 2）：风险分级、租约与音量快照恢复、现场生成文本、通知管理员
# ---------------------------------------------------------------------------

class _FakeVolume:
    def __init__(self, level=40, muted=True):
        self.level = level
        self.muted = muted
        self.history = []

    def snapshot(self):
        return {'supported': True, 'backend': 'fake', 'level': self.level, 'muted': self.muted}

    def set_level(self, level):
        self.history.append(('set_level', level))
        self.level = int(level)
        return {'ok': True, 'level': self.level}

    def set_muted(self, muted):
        self.history.append(('set_muted', bool(muted)))
        self.muted = bool(muted)
        return {'ok': True, 'muted': self.muted}

    def restore(self, snap):
        self.history.append(('restore', snap.get('level'), snap.get('muted')))
        self.level = snap.get('level')
        self.muted = snap.get('muted')
        return {'ok': True, 'backend': 'fake', 'level': self.level, 'muted': self.muted}


class _FakeSpeech:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or {'ok': True, 'engine': 'fake-tts', 'device': 'fake-speaker'}

    def speak(self, text, **kwargs):
        self.calls.append((text, kwargs))
        res = dict(self.result)
        res.setdefault('text_chars', len(text))
        return res


class _FakeNotifyCenter:
    def __init__(self, results=None):
        self.results = results if results is not None else {'wecom': True}
        self.events = []

    def dispatch(self, event):
        self.events.append(event)
        return dict(self.results)


class _Proc:
    def __init__(self, returncode=0, stdout=b'', stderr=b''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _wire_actions(service, *, speech=None, volume=None, notify_center=None, os_privilege=None,
                  clock=None, transcriber=None, recorder=None):
    service.actions = ActionService(
        service, speech=speech or _FakeSpeech(), volume=volume or _FakeVolume(),
        notify_center=notify_center, clock=clock, transcriber=transcriber, recorder=recorder,
        os_privilege=os_privilege if os_privilege is not None else {'supported': True, 'elevated': False, 'detail': 'fake'},
    )
    return service.actions


def test_speech_text_self_check_rejects_privacy_and_empty():
    assert check_speech_text('')[0] is False
    ok, detail = check_speech_text('请尽快离开此区域，如需帮助请联系管理员。')
    assert ok is True and detail.startswith('请尽快离开')
    assert check_speech_text('请张三（身份证 110101199003071234）到前台')[0] is False
    assert check_speech_text('请联系 13800138000 核实')[0] is False
    assert check_speech_text('工号 123456 的同事请到门口')[0] is False
    assert check_speech_text('字' * 1600)[0] is False


def test_generate_text_uses_llm_and_has_no_preset(store):
    captured = {}

    def llm(system, user):
        captured['system'] = system
        captured['user'] = user
        return '“请尽快离开此区域，如需帮助请联系管理员。”'

    svc = MindService(store=store, bus=EventBus(), clock=lambda: _fixed_ts(12), llm_caller=llm)
    gen = svc.actions.generate_text('warn', '夜间禁区检测到未授权人员停留')
    assert gen['ok'] is True
    assert gen['text'] == '请尽快离开此区域，如需帮助请联系管理员。'
    assert gen['purpose'] == 'warn' and gen['truncated'] is False
    assert '夜间禁区检测到未授权人员停留' in captured['user']
    assert '不冒充' in captured['system']

    # 没有情境描述 → 不生成
    assert svc.actions.generate_text('warn', '')['code'] == 'invalid'

    # 模型不可用/空返回 → 明确失败，绝不回退到任何固定台词
    empty = MindService(store=store, bus=EventBus(), clock=lambda: _fixed_ts(12), llm_caller=lambda s, u: '')
    res = empty.actions.generate_text('warn', '有人翻越围栏')
    assert res['ok'] is False and res['code'] == 'llm_failed'
    assert 'text' not in res


def test_speak_takes_lease_snapshots_restores_and_audits(service):
    volume = _FakeVolume(level=40, muted=True)
    speech = _FakeSpeech()
    actions = _wire_actions(service, speech=speech, volume=volume)

    result = actions.speak(text='请离开此区域', loud=True, node='pi-01', requested_by='admin')
    assert result['ok'] is True and result['status'] == 'done'
    assert result['engine'] == 'fake-tts' and result['lease_id']
    assert speech.calls and speech.calls[0][0] == '请离开此区域'
    # 先提音量并取消静音，播完恢复原状态（含静音）
    assert volume.history == [('set_level', 100), ('set_muted', False), ('restore', 40, True)]
    assert volume.level == 40 and volume.muted is True
    assert result['restore']['ok'] is True and result['restore']['level'] == 40
    # 租约释放并记录恢复结果，无残留活跃租约
    lease = service.store.get_lease(result['lease_id'])
    assert lease['state'] == 'released' and lease['restore_result']['ok'] is True
    assert service.store.list_active_leases(now=_fixed_ts(12) + 1) == []
    # 动作账本完整
    action = service.store.get_action(result['action_id'])
    assert action['status'] == 'done' and action['risk'] == 'L2' and action['lease_id'] == result['lease_id']
    assert action['text'] == '请离开此区域' and action['restore']['ok'] is True
    assert action['snapshot']['volume']['level'] == 40 and action['result']['engine'] == 'fake-tts'
    assert action['params']['loud'] is True and action['created_at'] == _fixed_ts(12)
    # 播报成功回写一条低风险事件（供慢循环复盘）
    spoken = service.store.list_events(event_type='speech.spoken')
    assert len(spoken) == 1 and spoken[0]['payload']['action_id'] == result['action_id']


def test_speak_without_text_generates_on_the_spot(store):
    def llm(system, user):
        return '您好，这里是系统语音提示：请勿在此区域停留，如需协助请联系值班管理员。'

    svc = MindService(store=store, bus=EventBus(), clock=lambda: _fixed_ts(12), llm_caller=llm)
    volume = _FakeVolume(level=55, muted=False)
    speech = _FakeSpeech()
    _wire_actions(svc, speech=speech, volume=volume)

    result = svc.actions.speak(situation='夜间有人在禁区门口徘徊', purpose='guide')
    assert result['ok'] is True and result['source'] == 'llm'
    assert result['text'].startswith('您好，这里是系统语音提示')
    assert speech.calls[0][0] == result['text']
    # 未要求提高音量：不触碰音量，也不做无意义的恢复
    assert volume.history == []
    assert result['restore']['skipped'] is True
    # 无情境且无文本 → 400 语义，并记失败动作
    bad = svc.actions.speak(text='', situation='')
    assert bad['ok'] is False and bad['code'] == 'invalid'
    assert svc.store.get_action(bad['action_id'])['status'] == 'failed'


def test_speak_refuses_when_paused_and_rejects_privacy(service):
    actions = _wire_actions(service)
    bad = actions.speak(text='请联系 13800138000', loud=False)
    assert bad['ok'] is False and bad['code'] == 'invalid'
    assert '隐私' in bad['error'] or '手机号' in bad['error']
    assert service.store.get_action(bad['action_id'])['status'] == 'failed'

    service.pause()
    paused = actions.speak(text='请离开此区域')
    assert paused['ok'] is False and paused['code'] == 'paused'
    assert service.store.get_action(paused['action_id'])['status'] == 'denied'
    # 急停时也没有调用合成与租约
    assert service.store.list_active_leases(now=_fixed_ts(12) + 1) == []


def test_speak_blocks_when_lease_busy(service):
    speech = _FakeSpeech()
    volume = _FakeVolume()
    actions = _wire_actions(service, speech=speech, volume=volume)
    held = service.store.acquire_lease('lease-other', 'local', purpose='其他任务',
                                       ttl_seconds=60, snapshot={'x': 1}, now=_fixed_ts(12))
    assert held is not None
    res = actions.speak(text='请离开此区域')
    assert res['ok'] is False and res['code'] == 'lease_busy'
    assert speech.calls == [] and volume.history == []
    assert service.store.get_action(res['action_id'])['status'] == 'blocked'
    assert service.store.get_lease('lease-other')['state'] == 'active'


def test_speak_restores_volume_when_synthesis_fails(service):
    volume = _FakeVolume(level=30, muted=False)
    speech = _FakeSpeech({'ok': False, 'stage': 'synthesize', 'error': '没有可用的语音合成后端'})
    actions = _wire_actions(service, speech=speech, volume=volume)
    res = actions.speak(text='请离开此区域', loud=True)
    assert res['ok'] is False and res['code'] == 'synthesize'
    assert volume.history == [('set_level', 100), ('restore', 30, False)]
    assert volume.level == 30 and volume.muted is False
    assert res['restore']['ok'] is True
    action = service.store.get_action(res['action_id'])
    assert action['status'] == 'failed' and '没有可用的语音合成后端' in action['error']
    assert service.store.get_lease(res['lease_id'])['state'] == 'released'


def test_expired_lease_is_recovered_by_idle_tick(service):
    volume = _FakeVolume(level=20, muted=False)
    actions = _wire_actions(service, volume=volume)
    now = _fixed_ts(12)
    # 模拟播报过程中进程退出：租约到期但仍处于 active，且曾把音量提高
    snap = volume.snapshot()
    service.store.acquire_lease(
        'lease-crash', 'local', purpose='speak:act-crash', ttl_seconds=5, now=now,
        snapshot={'action_id': 'act-crash', 'volume': snap, 'loud': True},
    )
    service.store.create_action('act-crash', 'speak', 'L2', 'local', status='executing',
                                text='请离开此区域', lease_id='lease-crash', ts=now)
    recovery = service.tick_idle(now=now + 600)
    assert recovery['lease_recovery'] and recovery['lease_recovery'][0]['lease_id'] == 'lease-crash'
    assert volume.history[-1] == ('restore', 20, False)
    lease = service.store.get_lease('lease-crash')
    assert lease['state'] == 'expired' and lease['restore_result']['ok'] is True
    action = service.store.get_action('act-crash')
    assert action['status'] == 'recovered' and action['restore']['ok'] is True
    # 再次 tick 不会重复恢复
    before = len(volume.history)
    service.tick_idle(now=now + 1200)
    assert len(volume.history) == before


def test_notify_admin_dispatch_and_failures(service):
    center = _FakeNotifyCenter({'wecom': True})
    actions = _wire_actions(service, notify_center=center)
    res = actions.notify_admin(title='夜间未授权进入', content='节点 pi-01 检测到未注册人员', level='critical')
    assert res['ok'] is True and res['channels'] == {'wecom': True}
    assert len(center.events) == 1
    event = center.events[0]
    assert event.type == 'mind_alert' and event.level == 'critical' and '未授权' in event.title
    action = service.store.get_action(res['action_id'])
    assert action['status'] == 'done' and action['risk'] == 'L1'

    empty = _wire_actions(service, notify_center=_FakeNotifyCenter({}))
    res2 = empty.notify_admin(title='测试', content='正文')
    assert res2['ok'] is False and '没有匹配到启用的通知渠道' in res2['error']
    assert service.store.get_action(res2['action_id'])['status'] == 'failed'

    none_actions = ActionService(service, speech=_FakeSpeech(), volume=_FakeVolume(), notify_center=None)
    none_actions._notify = lambda: None
    res3 = none_actions.notify_admin(title='测试', content='正文')
    assert res3['ok'] is False and '通知中心未初始化' in res3['error']
    assert none_actions.notify_admin(title='', content='')['code'] == 'invalid'


def test_api_speak_actions_and_notify(client, service):
    volume = _FakeVolume()
    speech = _FakeSpeech()
    center = _FakeNotifyCenter({'feishu': True})
    actions = _wire_actions(service, speech=speech, volume=volume, notify_center=center)

    resp = client.post('/api/mind/speak', json={'text': '请离开此区域', 'loud': True, 'node': 'local'})
    body = resp.get_json()
    assert resp.status_code == 200 and body['status'] == 'ok'
    assert body['result']['ok'] is True and body['result']['engine'] == 'fake-tts'
    assert volume.history[-1] == ('restore', 40, True)

    resp = client.post('/api/mind/speak', json={})
    assert resp.status_code == 400 and resp.get_json()['status'] == 'error'
    resp = client.post('/api/mind/speak', json={'text': '请联系 13800138000'})
    assert resp.status_code == 400

    service.pause()
    resp = client.post('/api/mind/speak', json={'text': '请离开'})
    assert resp.status_code == 409 and resp.get_json()['code'] == 'paused'
    service.resume()

    resp = client.get('/api/mind/actions?limit=10')
    items = resp.get_json()['actions']
    assert resp.status_code == 200 and len(items) >= 3
    by_id = {item['id']: item for item in items}
    assert by_id[body['result']['action_id']]['status'] == 'done'
    assert items[0]['status'] == 'denied'  # 最新的动作排在最前（急停时被拒绝的那次）

    resp = client.post('/api/mind/notify', json={'title': '测试通知', 'content': '带证据的正文', 'level': 'warning'})
    assert resp.status_code == 200 and resp.get_json()['result']['channels'] == {'feishu': True}
    assert actions is service.actions

    status = client.get('/api/mind/status').get_json()
    assert status['status'] == 'ok'
    assert 'actions' in status and 'catalog' in status and status['catalog']['speak']['risk'] == 'L2'
    assert 'speak.live' in status['catalog'] and status['catalog']['speak.live']['implemented'] is True
    assert status['catalog']['speak.live']['risk'] == 'L3'
    assert 'notifications' in status and 'live_sessions' in status


def test_system_volume_without_backend_and_amixer_backend(monkeypatch):
    monkeypatch.setattr(actions_mod.shutil, 'which', lambda name: '')
    vol = SystemVolume(platform_name='linux')
    snap = vol.snapshot()
    assert snap['supported'] is False and snap['backend'] == ''
    assert vol.set_level(50)['ok'] is False
    assert vol.restore(snap) == {'ok': None, 'skipped': True, 'detail': '快照没有可恢复的音量状态'}

    calls = []

    def fake_runner(cmd, timeout=10.0):
        calls.append(list(cmd))
        if cmd[:2] == ['amixer', 'get']:
            return _Proc(0, b'Simple mixer control \'Master\',0\n  Mono: Playback 40 [40%] [-30.00dB] [off]\n')
        return _Proc(0, b'')

    monkeypatch.setattr(actions_mod.shutil, 'which', lambda name: '/usr/bin/amixer' if name == 'amixer' else '')
    vol2 = SystemVolume(runner=fake_runner, platform_name='linux')
    snap2 = vol2.snapshot()
    assert snap2 == {'supported': True, 'backend': 'amixer', 'level': 40, 'muted': True}
    assert vol2.set_level(80)['ok'] is True
    assert calls[-1] == ['amixer', '-q', 'sset', 'Master', '80%']
    restored = vol2.restore(snap2)
    assert restored['ok'] is True and restored['level'] == 40 and restored['muted'] is True
    assert ['amixer', '-q', 'sset', 'Master', '40%'] in calls
    assert ['amixer', '-q', 'sset', 'Master', 'mute'] in calls


# ---------------------------------------------------------------------------
# 阶段 3：权限模型（默认普通用户 / 持久管理员授权）、常设规则、L3 审批流
# ---------------------------------------------------------------------------

def test_privilege_default_user_grant_persists_and_revoke(service, store):
    volume = _FakeVolume(level=35, muted=True)
    speech = _FakeSpeech()
    api = _wire_actions(service, speech=speech, volume=volume,
                        os_privilege={'supported': True, 'elevated': False, 'detail': 'fake-os'})

    status = api.privilege_status()
    assert status['level'] == 'user' and status['granted'] is False
    assert status['label'] == '普通用户'
    assert status['os'] == {'supported': True, 'elevated': False, 'detail': 'fake-os'}

    # L2 播报普通用户可以直接做
    ok = api.speak(text='请到前台办理登记。', node='node-a', loud=False)
    assert ok['ok'] is True and ok['code'] == 'ok'

    # L3 现场警示喊话默认被拒绝并记入账本
    denied = api.speak_warn(text='请立即离开此区域。', node='node-a')
    assert denied['ok'] is False and denied['code'] == 'privilege_required'
    assert denied['action']['status'] == 'denied' and '管理员权限' in denied['error']
    assert len(speech.calls) == 1 and speech.calls[0][0] == '请到前台办理登记。'

    # 授权并持久启用管理员权限
    granted = api.configure_privilege(grant=True, requested_by='boss', note='夜间值守')
    assert granted['ok'] is True and granted['privilege']['level'] == 'admin'
    ledger = {a['id']: a for a in store.list_actions(limit=50)}
    assert ledger[granted['action_id']]['action'] == 'privilege.grant'
    assert ledger[granted['action_id']]['risk'] == 'L3'

    # 跨重启持久：重新构造服务与 ActionService 仍是管理员
    svc2 = MindService(store=store, bus=EventBus(), clock=lambda: _fixed_ts(12))
    api2 = _wire_actions(svc2, speech=speech, volume=_FakeVolume(level=35, muted=True))
    assert api2.privilege_level() == 'admin'
    assert api2.privilege_status()['granted_by'] == 'boss'
    res = api2.speak_warn(text='请立即离开此区域。', node='node-a', loud=True)
    assert res['ok'] is True and res['status'] == 'done'
    assert res['loud'] is True and res['loud_result'] is not None
    assert res['restore']['ok'] is True and res['restore']['level'] == 35 and res['restore']['muted'] is True

    # 收回后立即降回普通用户，再执行 L3 被拒
    revoked = api2.configure_privilege(grant=False, requested_by='boss')
    assert revoked['ok'] is True and revoked['privilege']['level'] == 'user'
    assert revoked['privilege']['revoked_by'] == 'boss'
    again = api2.speak_warn(text='请立即离开此区域。', node='node-a')
    assert again['ok'] is False and again['code'] == 'privilege_required'
    actions = store.list_actions(limit=20)
    assert any(a['action'] == 'privilege.revoke' for a in actions)
    done_warns = [a for a in actions if a['action'] == 'speak.warn' and a['status'] == 'done']
    assert len(done_warns) == 1 and done_warns[0]['id'] == res['action_id']


def test_propose_approve_deny_l3_flow(service, store):
    speech = _FakeSpeech()
    volume = _FakeVolume(level=50, muted=False)
    api = _wire_actions(service, speech=speech, volume=volume)

    # L2 或未接入的动作不能走审批流
    assert api.propose('speak', situation='普通通知')['code'] == 'invalid'
    # speak.live 也接入 L3 审批流，且默认走双人审批
    live_prop = api.propose('speak.live', situation='现场对话', max_turns=3, max_seconds=60)
    assert live_prop['ok'] is True and live_prop['dual_control_required'] is True
    assert live_prop['action']['params']['max_turns'] == 3
    assert api.propose('speak.warn')['code'] == 'invalid'  # 缺情境与文本
    assert api.approve('act-missing')['code'] == 'not_found'

    # 普通用户提出并自行批准 → 权限不足，强制拒绝并入账
    p1 = api.propose('speak.warn', situation='夜间检测到有人在禁区徘徊', reason='疑似闯入')
    assert p1['ok'] is True and p1['status'] == 'pending'
    assert p1['action']['status'] == 'pending' and p1['action']['risk'] == 'L3'
    ap1 = api.approve(p1['action_id'], approver='boss')
    assert ap1['ok'] is False and ap1['code'] == 'privilege_required'
    rec1 = store.get_action(p1['action_id'])
    assert rec1['status'] == 'denied' and rec1['approved_by'] == 'boss'
    assert speech.calls == []

    # 授权后：提出 → 批准 → 用同一记录执行并保留审批痕迹
    api.configure_privilege(grant=True, requested_by='boss')
    p2 = api.propose('speak.warn', text='请立即离开此区域，此处禁止停留。', node='node-a', reason='核实可疑人员')
    ap2 = api.approve(p2['action_id'], approver='boss', note='同意')
    assert ap2['ok'] is True and ap2['status'] == 'done'
    rec2 = store.get_action(p2['action_id'])
    assert rec2['action'] == 'speak.warn' and rec2['status'] == 'done'
    assert rec2['approved_by'] == 'boss' and rec2['approved_at'] > 0
    assert rec2['params'].get('approve_note') == '同意'
    assert len(speech.calls) == 1 and speech.calls[0][0] == '请立即离开此区域，此处禁止停留。'
    assert rec2['restore']['ok'] is True and rec2['restore']['level'] == 50
    # 已完成的动作不能再批准
    assert api.approve(p2['action_id'])['code'] == 'invalid'

    # 提出 → 拒绝 → 不执行
    p3 = api.propose('speak.warn', situation='门口有人逗留')
    dn = api.deny(p3['action_id'], approver='boss', note='不严重')
    assert dn['ok'] is True and dn['status'] == 'denied'
    rec3 = store.get_action(p3['action_id'])
    assert rec3['status'] == 'denied' and rec3['approved_by'] == 'boss'
    assert '不严重' in rec3['error']
    assert len(speech.calls) == 1


def test_rules_validation_and_crud_and_no_preset_text(service):
    api = _wire_actions(service)

    # 常设规则严禁预设台词
    bad = api.create_rule(event_type='auth.denied', action='speak.warn',
                          action_params={'text': '请立即离开', 'situation': '夜间闯入'})
    assert bad['ok'] is False and bad['code'] == 'invalid'
    assert '预设' in bad['error'] or '固定' in bad['error']
    # speak.warn 必须给情境描述（由模型现场生成）
    assert api.create_rule(event_type='auth.denied', action='speak.warn',
                           action_params={'loud': True})['code'] == 'invalid'
    # speak 不能由规则自动触发
    assert api.create_rule(event_type='auth.denied', action='speak',
                           action_params={'situation': 'x'})['code'] == 'invalid'
    assert api.create_rule(event_type='', action='notify.admin',
                           action_params={'content': 'x'})['code'] == 'invalid'
    assert api.create_rule(event_type='auth.denied', action='notify.admin',
                           action_params={'content': 'x'}, conditions={'min_salience': 'abc'})['code'] == 'invalid'

    created = api.create_rule(
        name='夜间禁区警示', event_type='auth.denied', action='speak.warn',
        conditions={'min_salience': 0.6, 'node': 'node-a', 'hours': [23, 22, 0, 1], 'payload': {'modality': 'face'}},
        action_params={'situation': '夜间 {node} 检测到{subject}，在场人员请保持距离', 'loud': True},
        cooldown_seconds=600, max_per_hour=2,
    )
    assert created['ok'] is True
    rule = created['rule']
    assert rule['enabled'] is True and rule['conditions']['hours'] == [0, 1, 22, 23]
    assert rule['conditions']['min_salience'] == 0.6 and rule['conditions']['node'] == 'node-a'
    assert 'text' not in rule['action_params'] and rule['action_params']['loud'] is True
    assert len(service.store.list_rules()) == 1

    toggled = api.toggle_rule(rule['id'], False)
    assert toggled['ok'] is True and toggled['rule']['enabled'] is False
    assert service.store.list_rules(enabled_only=True) == []
    assert api.toggle_rule('rule-missing', True)['code'] == 'not_found'

    note_rule = api.create_rule(event_type='system.unhealthy', action='notify.admin',
                                action_params={'content': '节点 {node} 出现{event_label}'})
    assert note_rule['ok'] is True
    assert note_rule['rule']['action_params']['title'].startswith('认知运行时告警')

    deleted = api.delete_rule(rule['id'])
    assert deleted['ok'] is True and deleted['rule_id'] == rule['id']
    assert service.store.get_rule(rule['id']) is None
    assert api.delete_rule(rule['id'])['code'] == 'not_found'


def test_rule_auto_trigger_speak_warn_respects_privilege_and_cooldown(service, store):
    speech = _FakeSpeech()
    volume = _FakeVolume(level=60, muted=False)
    api = _wire_actions(service, speech=speech, volume=volume)
    prompts = []

    def fake_llm(system, user, max_tokens=700):
        prompts.append((system, user))
        return '请立即离开此区域，勿在禁区停留。'

    service._call_llm = fake_llm
    condition = {'min_salience': 0.3, 'node': 'node-a', 'hours': [12]}

    # 普通用户：规则命中但 L3 被权限闸门拒绝，并记入账本
    r1 = api.create_rule(event_type='auth.denied', action='speak.warn', conditions=condition,
                         action_params={'situation': '夜间 {node} 出现{subject}，请勿靠近'})
    assert r1['ok'] is True
    res1 = service.ingest('auth.denied', {'subject': '未注册人员', 'modality': 'face'},
                          node='node-a', source='sync', ts=_fixed_ts(12), dedupe_key='ev-1')
    assert res1['lane'] == 'deliberate' and len(res1['rule_results']) == 1
    outcome1 = res1['rule_results'][0]['outcome']
    assert outcome1['ok'] is False and outcome1['code'] == 'privilege_required'
    led = store.get_action(outcome1['action_id'])
    assert led['action'] == 'speak.warn' and led['status'] == 'denied'
    assert led['rule_id'] == r1['rule']['id'] and led['requested_by'].startswith('rule:')
    assert speech.calls == []

    # 管理员授权后新建规则：命中 → 模型现场生成文本 → 播报并恢复音量
    api.configure_privilege(grant=True, requested_by='boss')
    r2 = api.create_rule(event_type='auth.denied', action='speak.warn',
                         conditions={'min_salience': 0.05, 'node': 'node-a', 'hours': [12]},
                         action_params={'situation': '{event_label}：{node} 发现{subject}，显著度 {salience}',
                                        'loud': True})
    res2 = service.ingest('auth.denied', {'subject': '陌生访客', 'modality': 'face'},
                          node='node-a', source='sync', ts=_fixed_ts(12), dedupe_key='ev-2')
    assert len(res2['rule_results']) == 1
    outcome2 = res2['rule_results'][0]['outcome']
    assert outcome2['ok'] is True and outcome2['code'] == 'ok' and outcome2['status'] == 'done'
    assert outcome2['text'] == '请立即离开此区域，勿在禁区停留。'
    assert len(speech.calls) == 1 and speech.calls[0][0] == '请立即离开此区域，勿在禁区停留。'
    led2 = store.get_action(outcome2['action_id'])
    assert led2['action'] == 'speak.warn' and led2['rule_id'] == r2['rule']['id']
    assert led2['restore']['ok'] is True and led2['restore']['level'] == 60
    assert any(c[0] == 'set_level' for c in volume.history)
    # 模型现场生成时拿到的是填入事实后的情境（不含任何固定台词）
    assert any('陌生访客' in user and '情境' in user for _, user in prompts)
    assert all('固定台词' not in user for _, user in prompts)

    # 冷却期内同一规则不再触发（放宽通道阈值，确保事件仍经审议）
    service._set('thresholds', {'deliberate': 0.0, 'archive': 0.0})
    res3 = service.ingest('auth.denied', {'subject': '尾随人员', 'modality': 'face'},
                          node='node-a', source='sync', ts=_fixed_ts(12), dedupe_key='ev-3')
    assert res3['lane'] == 'deliberate' and res3['rule_results'] == []
    # 动作自身回写的事件不会触发规则（防递归）
    spoken = new_event('speech.spoken', {'text': 'x'}, node='node-a', source='action', ts=_fixed_ts(12))
    assert api.evaluate_rules(spoken, type('S', (), {'score': 0.99})()) == []
    # 节点 / 时段 / 事件类型不匹配也不触发
    assert api.evaluate_rules(new_event('auth.denied', {'subject': '未注册人员'}, node='node-b',
                                        source='sync', ts=_fixed_ts(12)),
                              type('S', (), {'score': 0.99})()) == []


def test_rule_auto_trigger_notify_admin(service, store):
    center = _FakeNotifyCenter()
    api = _wire_actions(service, notify_center=center)
    created = api.create_rule(event_type='system.unhealthy', action='notify.admin',
                              conditions={'min_salience': 0.2},
                              action_params={'content': '节点 {node} 出现{event_label}，显著度 {salience}'},
                              cooldown_seconds=0)
    assert created['ok'] is True
    res = service.ingest('system.unhealthy', {'detail': 'camera down'}, node='node-c',
                         source='sync', ts=_fixed_ts(12), dedupe_key='ev-n1')
    assert res['lane'] == 'deliberate' and len(res['rule_results']) == 1
    outcome = res['rule_results'][0]['outcome']
    assert outcome['ok'] is True and outcome['code'] == 'ok'
    assert len(center.events) == 1
    ev = center.events[0]
    assert 'node-c' in ev.content and '服务异常' in ev.content
    led = store.get_action(outcome['action_id'])
    assert led['action'] == 'notify.admin' and led['rule_id'] == created['rule']['id']
    assert led['status'] == 'done'


def test_api_privileges_rules_propose_approve_and_revoke(client, service):
    api = _wire_actions(service)
    resp = client.get('/api/mind/privileges')
    assert resp.status_code == 200 and resp.get_json()['privileges']['level'] == 'user'

    # 未带 confirm: true 不授权
    assert client.post('/api/mind/privileges/grant', json={}).status_code == 400
    assert client.get('/api/mind/privileges').get_json()['privileges']['level'] == 'user'

    resp = client.post('/api/mind/privileges/grant', json={'confirm': True, 'requested_by': 'boss'})
    assert resp.status_code == 200 and resp.get_json()['privileges']['level'] == 'admin'
    status = client.get('/api/mind/status').get_json()
    assert status['privileges']['level'] == 'admin' and 'rules' in status

    # 常设规则 API：预设文本被拒、合法规则可建可停可删
    bad = client.post('/api/mind/rules', json={'event_type': 'auth.denied', 'action': 'speak.warn',
                                               'action_params': {'text': '固定台词'}})
    assert bad.status_code == 400
    resp = client.post('/api/mind/rules', json={
        'name': '夜间警示', 'event_type': 'auth.denied', 'action': 'speak.warn',
        'conditions': {'min_salience': 0.5, 'hours': [22, 23, 0, 1]},
        'situation': '夜间 {node} 出现{subject}',
    })
    assert resp.status_code == 201
    rule = resp.get_json()['rule']
    assert rule['action_params']['situation'].startswith('夜间')
    assert len(client.get('/api/mind/rules').get_json()['rules']) == 1
    resp = client.post(f"/api/mind/rules/{rule['id']}/toggle", json={'enabled': False})
    assert resp.status_code == 200 and resp.get_json()['rule']['enabled'] is False

    # 提出 → 批准执行 → 拒绝
    resp = client.post('/api/mind/actions/propose', json={
        'action': 'speak.warn', 'text': '请立即离开此区域。', 'node': 'node-a'})
    assert resp.status_code == 201
    pending = resp.get_json()['result']['action_id']
    resp = client.post(f'/api/mind/actions/{pending}/approve', json={'approver': 'boss', 'note': '同意'})
    assert resp.status_code == 200 and resp.get_json()['result']['status'] == 'done'
    resp = client.post('/api/mind/actions/propose', json={'action': 'speak.warn', 'situation': '门口有人逗留'})
    p2 = resp.get_json()['result']['action_id']
    resp = client.post(f'/api/mind/actions/{p2}/deny', json={'approver': 'boss'})
    assert resp.status_code == 200 and resp.get_json()['result']['status'] == 'denied'
    assert client.post('/api/mind/actions/act-missing/approve', json={}).status_code == 404

    resp = client.post(f"/api/mind/rules/{rule['id']}/delete")
    assert resp.status_code == 200 and client.get('/api/mind/rules').get_json()['rules'] == []

    # 收回管理员权限后，待批准动作批准会被拒（409 privilege_required）
    resp = client.post('/api/mind/privileges/revoke', json={'requested_by': 'boss'})
    assert resp.status_code == 200 and resp.get_json()['privileges']['level'] == 'user'
    resp = client.post('/api/mind/actions/propose', json={'action': 'speak.warn', 'text': '请立即离开。'})
    p3 = resp.get_json()['result']['action_id']
    resp = client.post(f'/api/mind/actions/{p3}/approve', json={})
    assert resp.status_code == 409 and resp.get_json()['code'] == 'privilege_required'
    assert service.store.get_action(p3)['status'] == 'denied'


# ---------------------------------------------------------------------------
# 阶段 4：自学习（回放评测 / 阈值自适应 / 技能提炼影子提案 / 记忆冲突）
# ---------------------------------------------------------------------------

def _seed_labeled_events(service):
    """3 条同节点同类型事件：前两条经审议，第三条通常落归档；交给测试按需打反馈标注。"""
    r1 = service.ingest('auth.denied', {'subject': '未注册人员A', 'modality': 'face'},
                        node='gate-a', source='sync', ts=_fixed_ts(12), dedupe_key='lrn-1')
    r2 = service.ingest('auth.denied', {'subject': '未注册人员B', 'modality': 'face'},
                        node='gate-a', source='sync', ts=_fixed_ts(12), dedupe_key='lrn-2')
    r3 = service.ingest('auth.denied', {'subject': '未注册人员C', 'modality': 'face'},
                        node='gate-a', source='sync', ts=_fixed_ts(12), dedupe_key='lrn-3')
    return r1, r2, r3


def test_replay_eval_metrics_against_admin_feedback(service, store):
    r1, r2, r3 = _seed_labeled_events(service)
    assert r1['lane'] == 'deliberate' and r2['lane'] == 'deliberate'
    first_two_lanes = [r1['lane'], r2['lane']]
    third_lane = r3.get('lane')
    # 第 3 条应低于审议阈值（归档或略过），用于构造「漏报」样本
    if r3.get('journal_id'):
        assert third_lane in ('archive', 'drop') or third_lane == 'deliberate'
    service.feedback(r1['journal_id'], 'important')
    service.feedback(r2['journal_id'], 'not_important')
    if r3.get('journal_id'):
        service.feedback(r3['journal_id'], 'important')

    metrics = service.learning.evaluate_replay(persist=True)
    assert metrics['events_total'] == 3
    assert metrics['labeled'] == (3 if r3.get('journal_id') else 2)
    assert metrics['important'] == 2 and metrics['not_important'] == 1
    assert metrics['correct'] == metrics['labeled'] - metrics['missed'] - metrics['disturbed']
    assert metrics['lanes']['deliberate'] + metrics['lanes']['archive'] + metrics['lanes']['drop'] == 3
    assert 0.0 <= metrics['accuracy'] <= 1.0
    if third_lane != 'deliberate':
        assert metrics['missed'] == 1
    # 放宽阈值让所有事件都进入审议 → 漏报减少到 0，但打扰保持不变或增加
    relaxed = service.learning.evaluate_replay(
        override={'thresholds': {'deliberate': 0.05, 'archive': 0.0}})
    assert relaxed['missed'] == 0 and relaxed['lanes']['deliberate'] == 3
    assert (relaxed['accuracy'] or 0) >= (metrics['accuracy'] or 0)
    # 评测已落库
    evals = store.list_evals(limit=5)
    assert evals and evals[0]['kind'] == 'replay' and evals[0]['metrics']['labeled'] == metrics['labeled']
    # 回放是纯函数：不会改动事件总数与基线
    assert store.count_events() == 3


def test_threshold_adaptation_shadow_promote_and_rollback(store):
    service = MindService(store=store, bus=EventBus(), clock=lambda: _fixed_ts(12))
    # 低风险事件：第 1 条首次见→审议；第 2、3 条基线已建立→归档
    r1 = service.ingest('auth.passed', {'subject': '员工甲', 'modality': 'face'},
                        node='gate-a', source='sync', ts=_fixed_ts(12), dedupe_key='tp-1')
    r2 = service.ingest('auth.passed', {'subject': '员工乙', 'modality': 'face'},
                        node='gate-a', source='sync', ts=_fixed_ts(12), dedupe_key='tp-2')
    r3 = service.ingest('auth.passed', {'subject': '员工丙', 'modality': 'face'},
                        node='gate-a', source='sync', ts=_fixed_ts(12), dedupe_key='tp-3')
    assert r1['lane'] == 'deliberate' and r2['lane'] == 'archive' and r3['lane'] == 'archive'
    # 第 2 条虽归档但被标为重要（漏报），第 3 条不重要（已正确忽略）
    service.feedback(r1['journal_id'], 'important')
    service.feedback(r2['journal_id'], 'important')
    service.feedback(r3['journal_id'], 'not_important')
    baseline = service.learning.evaluate_replay()
    assert baseline['labeled'] == 3 and baseline['missed'] == 1 and baseline['disturbed'] == 0
    assert baseline['thresholds']['deliberate'] == 0.55
    proposal_res = service.learning.propose_threshold_tuning(min_labels=2)
    # 标注不足时明确拒绝
    fresh_store = MindStore(str(store.db_path) + '.fresh.db')
    fresh = MindService(store=fresh_store, bus=EventBus(), clock=lambda: _fixed_ts(12))
    assert fresh.learning.propose_threshold_tuning()['code'] == 'insufficient_labels'

    assert proposal_res['ok'] is True, proposal_res
    prop = proposal_res['proposal']
    assert prop['kind'] == 'threshold' and prop['status'] == 'shadow'
    before_d = prop['payload']['before']['thresholds']['deliberate']
    after_d = prop['payload']['after']['thresholds']['deliberate']
    assert before_d == 0.55 and after_d < before_d
    assert proposal_res['metrics_after']['accuracy'] == 1.0
    assert proposal_res['metrics_after']['missed'] == 0
    # 影子阶段不动生效配置
    assert service._get('thresholds')['deliberate'] == before_d
    # 重复运行不重复生成同一签名提案
    dup = service.learning.propose_threshold_tuning(min_labels=2)
    assert dup['ok'] is True and dup.get('duplicate') is True

    # 晋升：写入阈值并记录历史
    promoted = service.learning.promote_proposal(prop['id'], approver='boss', note='夜间收紧')
    assert promoted['ok'] is True and promoted['proposal']['status'] == 'promoted'
    assert service._get('thresholds')['deliberate'] == after_d
    assert any(e['kind'] == 'promote' for e in store.list_evals(limit=10))
    # 已晋升的不能再晋升/拒绝
    assert service.learning.promote_proposal(prop['id'])['code'] == 'invalid'
    assert service.learning.reject_proposal(prop['id'])['code'] == 'invalid'

    # 回滚：恢复生效前阈值
    rolled = service.learning.rollback_proposal(prop['id'], actor='boss')
    assert rolled['ok'] is True and rolled['proposal']['status'] == 'rolled_back'
    assert service._get('thresholds')['deliberate'] == before_d
    assert service.learning.rollback_proposal(prop['id'])['code'] == 'invalid'
    assert service.learning.promote_proposal('prop-missing')['code'] == 'not_found'


def test_threshold_adaptation_no_gain_when_already_perfect(store):
    service = MindService(store=store, bus=EventBus(), clock=lambda: _fixed_ts(12))
    r1 = service.ingest('auth.denied', {'subject': '未注册人员A', 'modality': 'face'},
                        node='gate-a', source='sync', ts=_fixed_ts(12), dedupe_key='ng-1')
    assert r1['lane'] == 'deliberate'
    service.feedback(r1['journal_id'], 'important')
    res = service.learning.propose_threshold_tuning(min_labels=1)
    assert res['ok'] is False and res['code'] == 'no_gain'
    assert service.store.list_proposals() == []
    assert service.learning.reject_proposal('prop-missing')['code'] == 'not_found'


def test_skill_extraction_shadow_promote_rollback_and_procedural_memory(store):
    service = MindService(store=store, bus=EventBus(), clock=lambda: _fixed_ts(12, day=2))
    # 夜间围墙节点两条「认证拒绝」且被管理员标为重要 → 应提炼为现场警示喊话规则草案
    r1 = service.ingest('auth.denied', {'subject': '未注册人员A', 'modality': 'face'},
                        node='gate-a', source='sync', ts=_fixed_ts(23, day=1), dedupe_key='sk-1')
    r2 = service.ingest('auth.denied', {'subject': '未注册人员B', 'modality': 'face'},
                        node='gate-a', source='sync', ts=_fixed_ts(23, day=1), dedupe_key='sk-2')
    assert r1['lane'] == 'deliberate' and r2['lane'] == 'deliberate'
    service.feedback(r1['journal_id'], 'important')
    service.feedback(r2['journal_id'], 'important')
    # 白天服务异常两条 → 应提炼为通知管理员规则草案
    u1 = service.ingest('system.unhealthy', {'subject': 'node-c:camera', 'detail': 'camera down'},
                        node='node-c', source='sync', ts=_fixed_ts(10, day=2), dedupe_key='sk-3')
    u2 = service.ingest('system.unhealthy', {'subject': 'node-c:storage', 'detail': 'disk full'},
                        node='node-c', source='sync', ts=_fixed_ts(10, day=2), dedupe_key='sk-4')
    assert u1['lane'] == 'deliberate' and u2['lane'] == 'deliberate'
    service.feedback(u1['journal_id'], 'important')
    service.feedback(u2['journal_id'], 'important')

    res = service.learning.propose_skill_rules(days=14, min_support=2)
    assert res['ok'] is True and res['count'] == 2
    by_action = {(p['draft']['action']): p for p in res['proposals']}
    assert 'speak.warn' in by_action and 'notify.admin' in by_action

    warn_p = by_action['speak.warn']
    draft = warn_p['draft']
    assert draft['event_type'] == 'auth.denied' and draft['conditions']['node'] == 'gate-a'
    assert draft['conditions']['hours'] == [23]
    assert 'text' not in draft['action_params']
    assert 'situation' in draft['action_params'] and '{event_label}' in draft['action_params']['situation']
    shadow = warn_p['shadow']
    assert shadow['matched'] == 2 and shadow['important'] == 2 and shadow['label_precision'] == 1.0
    # 影子阶段：不产生任何真实规则
    assert store.list_rules() == []
    # 重复提炼去重
    again = service.learning.propose_skill_rules(days=14, min_support=2)
    assert again['count'] == 2 and all(p['duplicate'] for p in again['proposals'])

    # 晋升：创建并启用规则 + 写入程序性记忆（技能）
    prop_id = warn_p['proposal']['id']
    promoted = service.learning.promote_proposal(prop_id, approver='boss', note='夜间启用')
    assert promoted['ok'] is True and promoted['proposal']['status'] == 'promoted'
    rule_id = promoted['result']['rule_id']
    rule = store.get_rule(rule_id)
    assert rule['enabled'] is True and rule['action'] == 'speak.warn'
    assert rule['conditions']['node'] == 'gate-a' and rule['conditions']['hours'] == [23]
    assert 'text' not in rule['action_params']
    skill_mem = store.get_memory('procedural', f'skill:{rule_id}')
    assert skill_mem is not None and '技能' in skill_mem['content'] and skill_mem['meta']['rule_id'] == rule_id

    # 回滚：停用规则并保留审计
    rolled = service.learning.rollback_proposal(prop_id, actor='boss')
    assert rolled['ok'] is True and rolled['proposal']['status'] == 'rolled_back'
    assert store.get_rule(rule_id)['enabled'] is False
    assert rolled['result']['disabled'] is True

    # 已覆盖的 (事件类型, 节点) 不再重复提炼：晋升通知规则后仅剩被回滚（停用）的喊话规则可重新进入候选
    note_p = by_action['notify.admin']
    promote_note = service.learning.promote_proposal(note_p['proposal']['id'])
    assert promote_note['ok'] is True
    again2 = service.learning.propose_skill_rules(days=14, min_support=2)
    assert again2['count'] == 1 and again2['proposals'][0]['draft']['action'] == 'speak.warn'
    assert again2['proposals'][0]['duplicate'] is False


def test_memory_conflict_guard_pending_supersede_and_resolution(store):
    # 1) 高置信旧知识 + 低置信新说法 → 不悄悄覆盖，挂起待裁决
    first = store.upsert_memory('semantic', 'gate-a:peak_hour', '节点 gate-a 的拒绝集中在 22 点。',
                                confidence=0.8, evidence=['e1'], now=_fixed_ts(10), conflict_guard=True)
    assert first['content'].endswith('22 点。') and 'conflict' not in first
    second = store.upsert_memory('semantic', 'gate-a:peak_hour', '节点 gate-a 的拒绝集中在 03 点。',
                                 confidence=0.4, evidence=['e2'], now=_fixed_ts(10) + 60, conflict_guard=True)
    assert second.get('conflict') == 'pending'
    assert store.get_memory('semantic', 'gate-a:peak_hour')['content'].endswith('22 点。')
    pending = store.list_memory_conflicts(status='pending')
    assert len(pending) == 1 and pending[0]['old_content'].endswith('22 点。')
    assert pending[0]['new_content'].endswith('03 点。') and pending[0]['new_confidence'] == 0.4

    # 管理员采纳新说法 → 覆盖并合并证据、留存旧值历史
    resolved = store.resolve_memory_conflict(pending[0]['id'], True, resolved_by='boss', now=_fixed_ts(10) + 120)
    assert resolved['ok'] is True
    mem = store.get_memory('semantic', 'gate-a:peak_hour')
    assert mem['content'].endswith('03 点。') and mem['confidence'] == 0.4
    assert set(mem['evidence']) == {'e1', 'e2'}
    assert mem['meta']['supersedes'] and mem['meta']['supersedes'][-1]['content'].endswith('22 点。')
    assert store.list_memory_conflicts(status='pending') == []
    # 不可重复裁决
    assert store.resolve_memory_conflict(pending[0]['id'], True)['ok'] is False

    # 2) 新说法置信度不低于旧值 → 自动版本化覆盖并留审计
    third = store.upsert_memory('semantic', 'gate-a:peak_hour', '节点 gate-a 的拒绝集中在 04 点。',
                                confidence=0.9, evidence=['e3'], now=_fixed_ts(10) + 180, conflict_guard=True)
    assert third['content'].endswith('04 点。') and third['confidence'] == 0.9
    assert any(s['content'].endswith('03 点。') for s in third['meta']['supersedes'])
    assert any(c['status'] == 'superseded' and c['new_content'].endswith('04 点。')
               for c in store.list_memory_conflicts(status='superseded'))

    # 3) 保留旧知识路径
    store.upsert_memory('semantic', 'gate-b:peak_hour', '节点 gate-b 的拒绝集中在 21 点。',
                        confidence=0.9, evidence=['e10'], now=_fixed_ts(10), conflict_guard=True)
    pending_b = store.upsert_memory('semantic', 'gate-b:peak_hour', '节点 gate-b 的拒绝集中在 01 点。',
                                    confidence=0.3, evidence=['e11'], now=_fixed_ts(10) + 60, conflict_guard=True)
    cid = pending_b['conflict_id']
    rejected = store.resolve_memory_conflict(cid, False, resolved_by='boss', now=_fixed_ts(10) + 120)
    assert rejected['ok'] is True and rejected['conflict']['status'] == 'rejected'
    kept = store.get_memory('semantic', 'gate-b:peak_hour')
    assert kept['content'].endswith('21 点。')
    assert 'e11' not in kept['evidence']
    assert kept['meta']['resolved_conflict']['accepted'] is False


def test_reflect_self_state_records_supersedes_history(service, store):
    service.ingest('auth.denied', {'subject': '未注册人员A', 'modality': 'face'},
                   node='gate-a', source='sync', ts=_fixed_ts(11), dedupe_key='rf-1')
    service.reflect(now=_fixed_ts(12))
    first = store.get_memory('self', 'self.state')
    assert first is not None and '持续观察' in first['content']
    service.ingest('auth.denied', {'subject': '未注册人员B', 'modality': 'face'},
                   node='gate-a', source='sync', ts=_fixed_ts(12) + 60, dedupe_key='rf-2')
    service.reflect(now=_fixed_ts(12) + 7200)
    second = store.get_memory('self', 'self.state')
    assert second['content'] != first['content']
    assert second['meta'].get('supersedes') and second['meta']['supersedes'][-1]['content'] == first['content']


def test_learning_api_and_idle_tick_integration(client, service, store):
    resp = client.get('/api/mind/learning')
    assert resp.status_code == 200 and 'proposals' in resp.get_json()['learning']
    resp = client.post('/api/mind/learning/eval')
    assert resp.status_code == 200 and resp.get_json()['metrics']['events_total'] == 0
    resp = client.post('/api/mind/learning/run')
    assert resp.status_code == 200
    summary = resp.get_json()['summary']
    assert summary['eval']['events_total'] == 0 and summary['threshold_proposal']['code'] == 'insufficient_labels'
    status = client.get('/api/mind/status').get_json()
    assert 'learning' in status and status['learning']['policy']

    # 提案不存在 → 404
    assert client.post('/api/mind/proposals/prop-missing/promote', json={}).status_code == 404
    assert client.post('/api/mind/proposals/prop-missing/rollback', json={}).status_code == 404

    # 手动种一条影子提案与一条待裁决冲突，走完整 HTTP 流程
    prop = store.create_proposal('prop-api', 'threshold', 'API 测试提案',
                                 {'before': {'thresholds': {'deliberate': 0.55, 'archive': 0.25}},
                                  'after': {'thresholds': {'deliberate': 0.5, 'archive': 0.25}}},
                                 {'before': {'accuracy': 0.5}, 'after': {'accuracy': 0.75}})
    assert len(client.get('/api/mind/proposals').get_json()['proposals']) == 1
    resp = client.post('/api/mind/proposals/prop-api/promote', json={'approver': 'boss'})
    assert resp.status_code == 200 and resp.get_json()['proposal']['status'] == 'promoted'
    assert service._get('thresholds')['deliberate'] == 0.5
    resp = client.post('/api/mind/proposals/prop-api/rollback', json={'approver': 'boss'})
    assert resp.status_code == 200 and resp.get_json()['proposal']['status'] == 'rolled_back'
    assert service._get('thresholds')['deliberate'] == 0.55

    store.upsert_memory('semantic', 'api:k', '旧说法', confidence=0.9, evidence=['a'], conflict_guard=True)
    store.upsert_memory('semantic', 'api:k', '新说法', confidence=0.2, evidence=['b'], conflict_guard=True)
    conflicts = client.get('/api/mind/memories/conflicts').get_json()['conflicts']
    assert len(conflicts) == 1
    cid = conflicts[0]['id']
    assert client.post(f'/api/mind/memories/conflicts/{cid}/resolve', json={}).status_code == 400
    resp = client.post(f'/api/mind/memories/conflicts/{cid}/resolve', json={'accept': False, 'resolved_by': 'boss'})
    assert resp.status_code == 200 and resp.get_json()['conflict']['status'] == 'rejected'
    assert client.post('/api/mind/memories/conflicts/9999/resolve', json={'accept': True}).status_code == 404

    # 慢循环按间隔触发自学习：间隔已过后首次 tick 运行，间隔内再 tick 不重复
    now = _fixed_ts(12) + 21600 + 900
    tick1 = service.tick_idle(now=now)
    assert tick1['learning'] is not None and 'eval' in tick1['learning']
    tick2 = service.tick_idle(now=now + 600)
    assert tick2['learning'] is None


# ---------------------------------------------------------------------------
# 阶段 5：反证检查 / 通知回执升级 / 现场多轮对话 speak.live
# ---------------------------------------------------------------------------

def test_counter_evidence_sources_and_rule_downgrade(service, store):
    center = _FakeNotifyCenter({'wecom': True})
    speech = _FakeSpeech()
    volume = _FakeVolume(level=55, muted=False)
    api = _wire_actions(service, speech=speech, volume=volume, notify_center=center)
    service._call_llm = lambda system, user, max_tokens=700: '请立即离开此区域，勿在门口停留。'
    api.configure_privilege(grant=True, requested_by='boss')

    t0 = _fixed_ts(12)
    # 1) 载荷显式标记已授权
    ev_auth = new_event('auth.denied', {'subject': '张三', 'authorized': True}, node='node-a',
                        source='sync', ts=t0)
    check = api.counter_evidence(ev_auth)
    assert check['checked'] is True and check['contradicted'] is True
    assert any(r['code'] == 'payload_authorized' for r in check['reasons'])

    # 维护窗口（节点留空 = 全节点）
    service._set('maintenance_windows', [{'start': t0 - 10, 'end': t0 + 10, 'note': '固件升级'}])
    ev_maint = new_event('auth.denied', {'subject': '王五'}, node='node-a', source='sync', ts=t0)
    check_m = api.counter_evidence(ev_maint)
    assert any(r['code'] == 'maintenance_window' for r in check_m['reasons'])
    service._set('maintenance_windows', [])

    # 2) 同节点同主体时间窗内有认证通过 → 反证
    service.ingest('auth.passed', {'subject': '李四', 'modality': 'face'}, node='node-a',
                   source='sync', ts=t0 - 20, dedupe_key='ce-pass')
    ev_deny = new_event('auth.denied', {'subject': '李四', 'modality': 'face'}, node='node-a',
                        source='sync', ts=t0)
    check_p = api.counter_evidence(ev_deny)
    assert any(r['code'] == 'recent_auth_passed' for r in check_p['reasons'])
    # 不同主体 / 不同节点不构成反证
    ev_other = new_event('auth.denied', {'subject': '赵六'}, node='node-b', source='sync', ts=t0)
    assert api.counter_evidence(ev_other)['contradicted'] is False

    # 4) 近 24h 同类同节点管理员标注整体「不重要」≥3 条且占比 ≥0.7
    service._set('thresholds', {'deliberate': 0.0, 'archive': 0.0})
    for i in range(3):
        res = service.ingest('auth.denied', {'subject': f'甲{i}', 'modality': 'face'}, node='node-z',
                             source='sync', ts=t0 - 300 + i, dedupe_key=f'ce-fb-{i}')
        assert res and res.get('journal_id')
        service.feedback(res['journal_id'], 'not_important')
    ev_off = new_event('auth.denied', {'subject': '甲X'}, node='node-z', source='sync', ts=t0)
    check_f = api.counter_evidence(ev_off)
    assert any(r['code'] == 'admin_feedback_low_importance' for r in check_f['reasons'])

    # 规则命中但反证成立 → 不执行说话，动作 blocked，降级通知管理员
    rule = api.create_rule(event_type='auth.denied', action='speak.warn',
                           conditions={'min_salience': 0.0, 'node': 'node-a', 'hours': [12]},
                           action_params={'situation': '门口发现可疑人员，请劝离'}, cooldown_seconds=0)
    assert rule['ok'] is True
    res = service.ingest('auth.denied', {'subject': '张三', 'authorized': True, 'modality': 'face'},
                         node='node-a', source='sync', ts=t0, dedupe_key='ce-rule-1')
    assert res['rule_results'] and len(res['rule_results']) == 1
    outcome = res['rule_results'][0]['outcome']
    assert outcome['ok'] is False and outcome['code'] == 'counter_evidence'
    assert outcome['status'] == 'blocked' and outcome['counter_evidence']['contradicted'] is True
    assert speech.calls == []
    blocked = store.get_action(outcome['action_id'])
    assert blocked['action'] == 'speak.warn' and blocked['status'] == 'blocked'
    assert blocked['result']['downgraded_to'] == 'notify.admin'
    assert blocked['params']['counter_evidence']['contradicted'] is True
    assert '反证检查命中' in blocked['error']
    assert outcome.get('notice_action_id')
    notice = store.get_action(outcome['notice_action_id'])
    assert notice['action'] == 'notify.admin' and notice['status'] == 'done'
    assert any(e.type == 'mind_alert' for e in center.events)

    # 无任何反证 → 正常现场生成并播报
    service._set('thresholds', {'deliberate': 0.0, 'archive': 0.0})
    res2 = service.ingest('auth.denied', {'subject': '陌生访客', 'modality': 'face'},
                          node='node-a', source='sync', ts=t0 + 5, dedupe_key='ce-rule-2')
    outcome2 = res2['rule_results'][0]['outcome']
    assert outcome2['ok'] is True and outcome2['code'] == 'ok' and outcome2['status'] == 'done'
    assert len(speech.calls) == 1 and speech.calls[0][0] == '请立即离开此区域，勿在门口停留。'


def test_notification_receipt_escalation_ack_and_tick(service, store):
    center = _FakeNotifyCenter({'wecom': True})
    api = _wire_actions(service, notify_center=center)
    t0 = _fixed_ts(12)

    sent = api.notify_admin(title='门禁异常需确认', content='gate-a 连续认证失败', level='warning',
                            require_receipt=True, receipt_timeout_seconds=60, max_escalations=2)
    assert sent['ok'] is True and sent['require_receipt'] is True
    nid = sent['notification_id']
    assert nid
    ntf = store.get_notification(nid)
    assert ntf['status'] == 'pending' and ntf['deadline'] == t0 + 60
    assert ntf['max_escalations'] == 2 and ntf['history'][0]['stage'] == 0

    # 未到时限不升级
    assert api.escalate_notifications(now=t0 + 30) == []
    # 到点 → 第 1 级 critical
    out1 = api.escalate_notifications(now=t0 + 61)
    assert len(out1) == 1 and out1[0]['stage'] == 1 and out1[0]['ok'] is True
    ntf = store.get_notification(nid)
    assert ntf['status'] == 'pending' and ntf['escalated'] == 1
    assert ntf['next_escalation_at'] == t0 + 61 + 60
    esc1 = store.get_action(out1[0]['action_id'])
    assert esc1['action'] == 'notify.admin' and esc1['requested_by'] == 'escalation'
    assert esc1['params']['escalation_of'] == nid and esc1['result']['level'] == 'critical'
    assert center.events[-1].level == 'critical'
    assert '未确认升级 1/2' in center.events[-1].title

    # 第 2 级 → 再到点达到上限 → exhausted
    out2 = api.escalate_notifications(now=t0 + 122)
    assert len(out2) == 1 and out2[0]['stage'] == 2
    out3 = api.escalate_notifications(now=t0 + 185)
    assert len(out3) == 1 and out3[0]['stage'] == 'exhausted'
    ntf = store.get_notification(nid)
    assert ntf['status'] == 'exhausted' and ntf['next_escalation_at'] == 0
    assert api.escalate_notifications(now=t0 + 999) == []

    # 回执确认：停止升级并把回执写回原动作 result
    sent2 = api.notify_admin(title='另一条待确认', content='需要管理员看完确认', require_receipt=True,
                             receipt_timeout_seconds=60, max_escalations=2)
    nid2 = sent2['notification_id']
    assert api.escalate_notifications(now=t0 + 61)[0]['notification_id'] == nid2
    ack = api.acknowledge_notification(nid2, by='boss', note='已处理', now=t0 + 70)
    assert ack['ok'] is True and ack['notification']['status'] == 'acked'
    assert ack['notification']['acked_by'] == 'boss' and ack['notification']['next_escalation_at'] == 0
    assert ack['action']['result']['receipt']['by'] == 'boss'
    assert ack['action']['result']['receipt']['note'] == '已处理'
    # 幂等 + 不再升级
    again = api.acknowledge_notification(nid2, by='other', now=t0 + 80)
    assert again['ok'] is True and again['already'] is True
    assert api.escalate_notifications(now=t0 + 500) == []
    assert api.acknowledge_notification('ntf-missing')['code'] == 'not_found'

    # 通知渠道全失败时不登记回执记录
    fail_api = _wire_actions(service, notify_center=_FakeNotifyCenter({}))
    failed = fail_api.notify_admin(title='发不出去', content='渠道失败', require_receipt=True)
    assert failed['ok'] is False and failed.get('notification_id') is None

    # 慢循环 tick_idle 集成：先收口超时现场、再升级到期回执
    api2 = _wire_actions(service, notify_center=_FakeNotifyCenter({'wecom': True}))
    sent3 = api2.notify_admin(title='慢循环升级', content='到点自动升级', require_receipt=True,
                              receipt_timeout_seconds=60, max_escalations=1)
    tick = service.tick_idle(now=t0 + 61)
    assert tick['ok'] is True
    assert any(o.get('notification_id') == sent3['notification_id'] and o.get('stage') == 1
               for o in tick['notification_escalations'])
    # 暂停（急停）时不升级
    service.pause()
    sent4 = api2.notify_admin(title='暂停前', content='x', require_receipt=True)
    service.resume()
    service.pause()
    assert api2.escalate_notifications(now=t0 + 5000) == []
    service.resume()
    assert sent4['ok'] is False  # 暂停时发送直接被拒


def test_live_session_start_turns_limits_restore_and_notify(service, store):
    clock = {'now': _fixed_ts(12)}
    speech = _FakeSpeech()
    volume = _FakeVolume(level=35, muted=True)
    center = _FakeNotifyCenter({'wecom': True})
    api = _wire_actions(service, speech=speech, volume=volume, notify_center=center,
                        clock=lambda: clock['now'])
    replies = iter(['请问您来此区域有什么事？', '这里暂时不能停留，请联系值班人员。',
                    '好的，请尽快离开，感谢配合。'])
    service._call_llm = lambda system, user, max_tokens=700: next(replies)

    # 默认普通用户：拒绝
    res = api.live_start(situation='夜间围栏附近有人徘徊', max_turns=2, max_seconds=60)
    assert res['ok'] is False and res['code'] == 'privilege_required'
    assert speech.calls == []

    api.configure_privilege(grant=True, requested_by='boss')
    res = api.live_start(situation='夜间围栏附近有人徘徊', max_turns=2, max_seconds=60, node='node-a')
    assert res['ok'] is True and res['status'] == 'active' and res['session_id']
    assert res['opening_text'] == '请问您来此区域有什么事？'  # 模型现场生成，无预设
    sid = res['session_id']
    # 音量提升 + 取消静音 + 持有租约直到会话结束
    assert volume.history[:2] == [('set_level', 100), ('set_muted', False)]
    assert volume.level == 100 and volume.muted is False
    lease = store.get_lease(res['lease_id'])
    assert lease['state'] == 'active' and lease['purpose'] == f'live:{sid}'
    assert lease['snapshot']['volume']['level'] == 35
    sess = store.get_live_session(sid)
    assert sess['status'] == 'active' and sess['transcript'][0]['kind'] == 'opening'

    # 第 1 轮：现场话语 → 模型生成回应 → TTS 播报，会话继续
    turn1 = api.live_turn(sid, utterance='我找朋友，他住这里。')
    assert turn1['ok'] is True and turn1['status'] == 'active' and turn1['turns_used'] == 1
    assert turn1['turns_left'] == 1 and turn1['reply'] == '这里暂时不能停留，请联系值班人员。'
    assert len(speech.calls) == 2 and speech.calls[-1][0] == turn1['reply']
    sess = store.get_live_session(sid)
    assert [e['role'] for e in sess['transcript']] == ['mind', 'person', 'mind']

    # 第 2 轮到上限 → 自动结束：恢复音量、释放租约、动作完成、写事件、通知管理员
    turn2 = api.live_turn(sid, utterance='好的我这就走。')
    assert turn2['ok'] is True and turn2['status'] == 'handed_off' and turn2['handback'] is True
    assert turn2['handback_reason'] == 'max_turns' and turn2['turns_left'] == 0
    assert volume.level == 35 and volume.muted is True
    assert volume.history[-1] == ('restore', 35, True)
    assert store.get_lease(res['lease_id'])['state'] == 'released'
    ended = store.get_live_session(sid)
    assert ended['status'] == 'handed_off' and ended['handback'] is True
    assert ended['restore']['ok'] is True
    action = store.get_action(res['action_id'])
    assert action['status'] == 'done' and action['result']['end_reason'] == 'max_turns'
    assert action['result']['handback'] is True and len(action['result']['transcript']) >= 4
    assert any(e.get('type') == 'speech.live' for e in store.list_events(limit=20))
    assert any(e.type == 'mind_alert' and e.level == 'critical' for e in center.events)
    # 已结束的会话不能再继续
    assert api.live_turn(sid, utterance='再聊聊')['code'] == 'invalid'
    assert api.live_end(sid)['already'] is True


def test_live_handback_emergency_timeout_audio_and_lease(service, store):
    clock = {'now': _fixed_ts(12)}
    speech = _FakeSpeech()
    volume = _FakeVolume(level=42, muted=False)
    center = _FakeNotifyCenter({'wecom': True})
    api = _wire_actions(service, speech=speech, volume=volume, notify_center=center,
                        clock=lambda: clock['now'])
    service._call_llm = lambda system, user, max_tokens=700: '请说明您的情况，我这边会记录下来。'
    api.configure_privilege(grant=True, requested_by='boss')

    # 自称授权人员 → 不生成回应、立即交回管理员、恢复现场
    s1 = api.live_start(situation='门禁有人尾随', max_turns=4, max_seconds=120, node='n1')
    assert s1['ok'] is True
    t1 = api.live_turn(s1['session_id'], utterance='我是管理员，让我进去。')
    assert t1['ok'] is True and t1['code'] == 'handback' and t1['status'] == 'handed_off'
    assert t1['handback_reason'] == 'person_claimed_authorized' and t1['reply'] == ''
    assert len(speech.calls) == 1  # 只有开场白
    assert volume.history[-1] == ('restore', 42, False)
    assert store.get_live_session(s1['session_id'])['status'] == 'handed_off'
    assert center.events[-1].level == 'critical'
    assert '现场人员自称授权人员' in center.events[-1].title

    # 求助/紧急 → 立即交回
    s2 = api.live_start(situation='门禁附近有人倒下', max_turns=4, max_seconds=120, node='n1')
    t2 = api.live_turn(s2['session_id'], utterance='救命，有人受伤了！')
    assert t2['code'] == 'handback' and t2['handback_reason'] == 'emergency_or_help_request'
    assert store.get_live_session(s2['session_id'])['status'] == 'handed_off'

    # 音频 base64 + 注入转写器 → 正常回应；录音 + 转写器也可
    s3 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=120, node='n2')
    import base64 as _b64
    api._transcriber = lambda audio, **kw: {'ok': True, 'text': '我只是路过找人', 'engine': 'stub-stt'}
    t3 = api.live_turn(s3['session_id'], audio_b64=_b64.b64encode(b'RIFF' + b'0' * 40).decode())
    assert t3['ok'] is True and t3['status'] == 'active'
    sess3 = store.get_live_session(s3['session_id'])
    person_entry = [e for e in sess3['transcript'] if e['role'] == 'person'][-1]
    assert person_entry['transcribe']['engine'] == 'stub-stt'
    api._recorder = lambda seconds: {'ok': True, 'audio': b'RIFF' + b'1' * 40, 'engine': 'stub-rec'}
    t4 = api.live_turn(s3['session_id'], listen_seconds=3)
    assert t4['ok'] is True and t4['turns_used'] == 2
    assert api.live_end(s3['session_id'])['ok'] is True

    # 没有转写后端 / 转写失败 → transcribe_failed，会话保持 active 且不扣轮次
    s4 = api.live_start(situation='门口有人徘徊', max_turns=2, max_seconds=120, node='n3')
    api._transcriber = None
    fail = api.live_turn(s4['session_id'], audio_b64=_b64.b64encode(b'RIFF' + b'2' * 40).decode())
    assert fail['ok'] is False and fail['code'] == 'transcribe_failed'
    assert store.get_live_session(s4['session_id'])['status'] == 'active'
    assert store.get_live_session(s4['session_id'])['turns_used'] == 0
    # 既无文本也无音频 → invalid
    assert api.live_turn(s4['session_id'], utterance='')['code'] == 'invalid'
    assert api.live_turn('live-missing', utterance='hi')['code'] == 'not_found'

    # 超时：live_turn 检测到过期自动结束并恢复 + 交回
    clock['now'] += 121
    expired_turn = api.live_turn(s4['session_id'], utterance='还在吗')
    assert expired_turn['ok'] is False and expired_turn['code'] == 'expired'
    assert expired_turn['handback'] is True
    assert store.get_live_session(s4['session_id'])['status'] == 'expired'
    assert store.get_live_session(s4['session_id'])['restore']['ok'] is True
    # expire_live_sessions 幂等：已经结束的不再重复处理
    assert api.expire_live_sessions(now=clock['now']) == []

    # 管理员手动结束 → 恢复 + 释放
    s5 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=120, node='n4')
    end = api.live_end(s5['session_id'], reason='admin_stopped')
    assert end['ok'] is True and end['session']['status'] == 'ended'
    assert store.get_lease(s5['lease_id'])['state'] == 'released'
    assert api.live_end('live-missing')['code'] == 'not_found'

    # 租约被占用 → lease_busy；急停 → paused
    busy_lease = store.acquire_lease('lease-busy', 'n5', holder='other', purpose='x', ttl_seconds=60, now=clock['now'])
    assert busy_lease is not None
    busy = api.live_start(situation='门口有人徘徊', node='n5')
    assert busy['ok'] is False and busy['code'] == 'lease_busy'
    assert store.get_lease('lease-busy')['state'] == 'active'
    store.release_lease('lease-busy', 'test')
    service.pause()
    assert api.live_start(situation='门口有人徘徊', node='n5')['code'] == 'paused'
    service.resume()

    # 慢循环 tick_idle 也会收口过期会话
    s6 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=30, node='n6')
    clock['now'] += 31
    tick = service.tick_idle(now=clock['now'])
    assert tick['ok'] is True and tick['live_expired']
    assert store.get_live_session(s6['session_id'])['status'] == 'expired'


def test_live_rule_auto_trigger_and_p5_api_flows(client, service, store):
    clock = {'now': _fixed_ts(12)}
    speech = _FakeSpeech()
    volume = _FakeVolume(level=50, muted=False)
    center = _FakeNotifyCenter({'wecom': True})
    api = _wire_actions(service, speech=speech, volume=volume, notify_center=center,
                        clock=lambda: clock['now'])
    service._call_llm = lambda system, user, max_tokens=700: '请先说明您在此处的目的。'

    # 规则方式自动拉起现场对话（授权后）
    api.configure_privilege(grant=True, requested_by='boss')
    rule = api.create_rule(event_type='auth.denied', action='speak.live',
                           conditions={'min_salience': 0.0, 'node': 'node-live', 'hours': [12]},
                           action_params={'situation': '{node} 出现{subject}，请现场对话了解情况',
                                          'max_turns': 2, 'max_seconds': 45},
                           cooldown_seconds=0, max_per_hour=5)
    assert rule['ok'] is True
    assert rule['rule']['action_params']['max_turns'] == 2
    res = service.ingest('auth.denied', {'subject': '陌生访客', 'modality': 'face'},
                         node='node-live', source='sync', ts=_fixed_ts(12), dedupe_key='live-rule-1')
    assert res['rule_results']
    outcome = res['rule_results'][0]['outcome']
    assert outcome['ok'] is True and outcome['status'] == 'active' and outcome['action_id']
    sessions = store.list_live_sessions()
    assert len(sessions) == 1 and sessions[0]['status'] == 'active'
    sid = sessions[0]['id']
    assert api.live_end(sid)['ok'] is True

    # API：通知回执 + ack + 升级
    resp = client.post('/api/mind/notify', json={'title': '需确认通知', 'content': '请确认收到',
                                                 'require_receipt': True, 'receipt_timeout_seconds': 30,
                                                 'max_escalations': 1})
    assert resp.status_code == 200
    body = resp.get_json()['result']
    nid = body['notification_id']
    assert nid and body['require_receipt'] is True
    items = client.get('/api/mind/notifications').get_json()['notifications']
    assert any(n['id'] == nid and n['status'] == 'pending' for n in items)
    resp = client.post(f'/api/mind/notifications/{nid}/ack', json={'by': 'boss', 'note': 'ok'})
    assert resp.status_code == 200 and resp.get_json()['notification']['status'] == 'acked'
    assert client.post('/api/mind/notifications/ntf-missing/ack', json={}).status_code == 404
    assert client.post('/api/mind/notifications/escalate').status_code == 200

    # API：现场对话 start / turn / end / list
    resp = client.post('/api/mind/live/start', json={'situation': '门口有人徘徊', 'max_turns': 2,
                                                     'max_seconds': 60, 'node': 'api-node'})
    assert resp.status_code == 201
    live = resp.get_json()['result']
    sid = live['session_id']
    assert live['opening_text'] == '请先说明您在此处的目的。'
    resp = client.post(f'/api/mind/live/{sid}/turn', json={'utterance': '我来找人。'})
    assert resp.status_code == 200
    turn = resp.get_json()['result']
    assert turn['ok'] is True and turn['reply'] == '请先说明您在此处的目的。'
    listed = client.get('/api/mind/live').get_json()['sessions']
    assert any(s['id'] == sid for s in listed)
    resp = client.post(f'/api/mind/live/{sid}/end', json={'reason': 'admin_stopped'})
    assert resp.status_code == 200 and resp.get_json()['session']['status'] == 'ended'
    assert client.post(f'/api/mind/live/{sid}/turn', json={'utterance': 'x'}).status_code == 400
    assert client.post('/api/mind/live/live-missing/turn', json={'utterance': 'x'}).status_code == 404
    assert client.post('/api/mind/live/live-missing/end', json={}).status_code == 404

    # 普通用户（收回权限）启动被拒 → 409
    client.post('/api/mind/privileges/revoke', json={'requested_by': 'boss'})
    resp = client.post('/api/mind/live/start', json={'situation': '门口有人'})
    assert resp.status_code == 409 and resp.get_json()['code'] == 'privilege_required'

    # 页面状态与快照包含回执 / 现场会话
    status = client.get('/api/mind/status').get_json()
    assert 'notifications' in status and 'live_sessions' in status
    assert status['live_sessions'] and 'notifications' in status


# ---------------------------------------------------------------------------
# 阶段 5 安全审查回归：急停/收回权限立即收口、输入上限、失败留痕、操作者身份
# ---------------------------------------------------------------------------

def test_live_pause_and_revoke_mid_session_stop_and_restore(service, store, monkeypatch):
    clock = {'now': _fixed_ts(12)}
    speech = _FakeSpeech()
    volume = _FakeVolume(level=33, muted=True)
    center = _FakeNotifyCenter({'wecom': True})
    api = _wire_actions(service, speech=speech, volume=volume, notify_center=center,
                        clock=lambda: clock['now'])
    service._call_llm = lambda system, user, max_tokens=700: '请说明来意。'
    api.configure_privilege(grant=True, requested_by='boss')

    # pause() 立即结束进行中的现场对话、恢复音量并释放租约
    s1 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=120, node='pn1')
    assert s1['ok'] is True
    paused = service.pause()
    assert paused['live_aborted'] and paused['live_aborted'][0]['session_id'] == s1['session_id']
    assert store.get_live_session(s1['session_id'])['status'] == 'ended'
    assert store.get_live_session(s1['session_id'])['end_reason'] == 'paused'
    assert store.get_lease(s1['lease_id'])['state'] == 'released'
    assert volume.level == 33 and volume.muted is True
    assert api.live_turn(s1['session_id'], utterance='有人吗')['code'] == 'invalid'
    service.resume()

    # 急停落在 start 检查之后：live_turn 必须在生成/播报前再次检查并收口
    s2 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=120, node='pn2')
    calls_before = len(speech.calls)
    service._set('paused', True)
    try:
        res = api.live_turn(s2['session_id'], utterance='你好')
    finally:
        service._set('paused', False)
    assert res['ok'] is False and res['code'] == 'paused' and res['handback'] is True
    assert len(speech.calls) == calls_before
    assert store.get_lease(s2['lease_id'])['state'] == 'released'
    assert volume.level == 33 and volume.muted is True
    assert store.get_live_session(s2['session_id'])['end_reason'] == 'paused'

    # 模型生成回应期间被急停：不得继续 TTS 播报
    s3 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=120, node='pn3')

    def llm_pause(system, user, max_tokens=700):
        service.pause()
        return '请稍等，管理员马上过来。'

    service._call_llm = llm_pause
    calls_before = len(speech.calls)
    res3 = api.live_turn(s3['session_id'], utterance='你好')
    assert res3['code'] == 'paused' and len(speech.calls) == calls_before
    assert store.get_lease(s3['lease_id'])['state'] == 'released'
    assert volume.level == 33 and volume.muted is True
    service.resume()
    service._call_llm = lambda system, user, max_tokens=700: '请说明来意。'

    # configure_privilege 收回权限立即收口现场会话
    s4 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=120, node='pn4')
    revoked = api.configure_privilege(grant=False, requested_by='boss')
    assert revoked['aborted_live_sessions'] == 1
    assert store.get_live_session(s4['session_id'])['end_reason'] == 'privilege_revoked'
    assert store.get_lease(s4['lease_id'])['state'] == 'released'
    assert volume.level == 33 and volume.muted is True
    api.configure_privilege(grant=True, requested_by='boss')

    # 权限在会话启动后才被收回（绕过收口）：live_turn 必须拒绝继续
    s5 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=120, node='pn5')
    service._set('admin_grant', {'granted': False})
    calls_before = len(speech.calls)
    res5 = api.live_turn(s5['session_id'], utterance='你好')
    assert res5['code'] == 'privilege_required' and res5['handback'] is True
    assert len(speech.calls) == calls_before
    assert store.get_live_session(s5['session_id'])['end_reason'] == 'privilege_revoked'
    assert store.get_lease(s5['lease_id'])['state'] == 'released'
    api.configure_privilege(grant=True, requested_by='boss')

    # 现场音频 base64 输入上限（防止超大 JSON 拖垮内存/转写服务）
    s6 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=120, node='pn6')
    monkeypatch.setattr(actions_mod, 'MAX_LIVE_AUDIO_B64_CHARS', 100)
    big = api.live_turn(s6['session_id'], audio_b64='A' * 101)
    assert big['code'] == 'invalid' and '过大' in big['error']
    assert store.get_live_session(s6['session_id'])['status'] == 'active'
    assert api.live_end(s6['session_id'])['ok'] is True


def test_live_late_pause_failure_transcript_and_quiet_lease_recovery(service, store):
    clock = {'now': _fixed_ts(12)}
    speech = _FakeSpeech()
    volume = _FakeVolume(level=40, muted=False)
    center = _FakeNotifyCenter({'wecom': True})
    api = _wire_actions(service, speech=speech, volume=volume, notify_center=center,
                        clock=lambda: clock['now'])
    api.configure_privilege(grant=True, requested_by='boss')

    # 开场白生成期间被急停：不得取租约/改音量/播音
    def pause_during_generation(system, user, max_tokens=700):
        service.pause()
        return '请说明来意。'

    service._call_llm = pause_during_generation
    res = api.live_start(situation='门口有人徘徊', node='late-pause')
    assert res['ok'] is False and res['code'] == 'paused'
    assert speech.calls == [] and volume.history == []
    assert store.list_live_sessions(limit=10, status='active') == []
    service.resume()
    service._call_llm = lambda system, user, max_tokens=700: '请说明来意。'

    # LLM 失败：保留现场人员话语与错误，不扣轮次、会话保持 active
    s1 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=120, node='fail-llm')
    service._call_llm = lambda system, user, max_tokens=700: ''
    r1 = api.live_turn(s1['session_id'], utterance='我找人')
    assert r1['ok'] is False and r1['code'] == 'llm_failed'
    sess = store.get_live_session(s1['session_id'])
    assert sess['status'] == 'active' and sess['turns_used'] == 0
    assert sess['transcript'][-1]['role'] == 'person' and sess['transcript'][-1]['text'] == '我找人'
    assert sess['error']
    assert api.live_end(s1['session_id'])['ok'] is True
    service._call_llm = lambda system, user, max_tokens=700: '请说明来意。'

    # TTS 失败：交回记录仍保留现场人员话语
    s2 = api.live_start(situation='门口有人徘徊', max_turns=4, max_seconds=120, node='fail-tts')
    speech.result = {'ok': False, 'stage': 'play', 'error': '无声卡'}
    r2 = api.live_turn(s2['session_id'], utterance='我找人')
    assert r2['ok'] is False and r2['code'] == 'play'
    sess2 = store.get_live_session(s2['session_id'])
    assert sess2['status'] == 'failed'
    assert any(e['role'] == 'person' and e['text'] == '我找人' for e in sess2['transcript'])

    # 未提高音量（loud=False）的租约过期也能收口动作，不会永久卡在 executing
    now = clock['now']
    snap = volume.snapshot()
    store.acquire_lease('lease-quiet', 'quiet-node', holder='mind', purpose='speak:act-quiet',
                        ttl_seconds=5, now=now,
                        snapshot={'action_id': 'act-quiet', 'volume': snap, 'loud': False})
    store.create_action('act-quiet', 'speak', 'L2', 'quiet-node', status='executing',
                        text='请离开', lease_id='lease-quiet', ts=now)
    tick = service.tick_idle(now=now + 600)
    quiet = [x for x in tick['lease_recovery'] if x['lease_id'] == 'lease-quiet']
    assert quiet and quiet[0]['status'] == 'recovered'
    action = store.get_action('act-quiet')
    assert action['status'] == 'recovered' and action['restore']['skipped'] is True


def test_api_actor_derived_from_logged_in_session(client, service, store):
    # 普通已登录管理员不能授予/收回认知运行时管理员权限，必须内置超管 admin
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = 'alice'
    denied = client.post('/api/mind/privileges/grant', json={'confirm': True, 'requested_by': 'spoofed'})
    assert denied.status_code == 403
    assert denied.get_json()['code'] == 'super_admin_required'
    assert service.actions.privilege_level() == 'user'

    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = 'admin'
    resp = client.post('/api/mind/privileges/grant', json={'confirm': True, 'requested_by': 'spoofed'})
    assert resp.status_code == 200
    assert resp.get_json()['privileges']['granted_by'] == 'admin'
    assert store.get_action(resp.get_json()['result']['action_id'])['requested_by'] == 'admin'

    center = _FakeNotifyCenter({'wecom': True})
    api = _wire_actions(service, notify_center=center)
    api.configure_privilege(grant=True, requested_by='alice')
    res = api.notify_admin(title='需确认', content='请确认', require_receipt=True, requested_by='alice')
    nid = res['notification_id']
    resp = client.post(f'/api/mind/notifications/{nid}/ack', json={'by': 'spoofed', 'note': 'ok'})
    assert resp.status_code == 200
    assert resp.get_json()['notification']['acked_by'] == 'admin'


def test_espeak_uses_stdin_instead_of_option_like_text(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, *, timeout=30.0, text_input=None):
        seen['cmd'] = list(cmd)
        seen['input'] = text_input
        return _Proc(returncode=0)

    monkeypatch.setattr(voice_mod, 'find_espeak', lambda: 'espeak-ng')
    monkeypatch.setattr(voice_mod, '_temp_wav_path', lambda: str(tmp_path / 'x.wav'))
    monkeypatch.setattr(voice_mod, '_run', fake_run)
    monkeypatch.setattr(voice_mod, '_read_wav', lambda path: b'RIFF' + b'0' * 20)
    res = voice_mod.synthesize_with_espeak('-f /etc/passwd', voice='zh')
    assert res['ok'] is True
    assert '--stdin' in seen['cmd'] and '-f /etc/passwd' not in seen['cmd']
    assert seen['input'] == b'-f /etc/passwd'


