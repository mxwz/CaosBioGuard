"""无感认证 + 嵌套组合策略回归测试（不依赖 Qt 窗口 / 真实硬件）。

覆盖：
- 嵌套表达式 normalize/validate 与 NFC 安全铁律（仅 NFC 能通过的组合一律拒绝）；
- PolicyStore 表达式读写往返与旧扁平策略兼容；
- SeamlessAuthEngine 单因子/组合任意顺序放行、换人清空、失败不降级、超时；
- HID 键盘读卡器高速突发解码器。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager

import pytest

from biometrics import mfa as mfa_mod
from biometrics.mfa import (
    PolicyStore, describe_expr, eval_expr, expr_from_rule, flatten_factors,
    normalize_expr, nfc_alone_satisfies, remaining_options, options_hint, policy_expr,
)
from sideUI.terminal import seamless_auth as sa


class _MemStore:
    """最小 BioTemplateStore 替身：只提供 PolicyStore 需要的 sqlite 连接。"""

    def __init__(self, path):
        self.db_path = str(path)
        self._lock = threading.RLock()
        self._conn_obj = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn_obj.row_factory = sqlite3.Row

    @contextmanager
    def _conn(self):
        yield self._conn_obj


@pytest.fixture()
def policy_store(tmp_path):
    store = _MemStore(tmp_path / 'policies.db')
    try:
        yield PolicyStore(store), store
    finally:
        store._conn_obj.close()


def _leaf(f):
    return {'factor': f}


def _grp(op, *children):
    return {'op': op, 'children': list(children)}


def test_nested_expr_normalize_and_nfc_safety(policy_store):
    ps, _ = policy_store
    nfc_and_face_or_fp = _grp('and', _leaf('nfc'), _grp('or', _leaf('face'), _leaf('fingerprint')))
    assert ps.validate(expr=nfc_and_face_or_fp, enforce_live_drivers=False) == []
    assert nfc_alone_satisfies(normalize_expr(nfc_and_face_or_fp)) is False

    # 仅凭 NFC 即可满足的表达式一律拒绝
    assert ps.validate(expr=_leaf('nfc'), enforce_live_drivers=False)
    assert ps.validate(expr=_grp('or', _leaf('nfc'), _leaf('face')), enforce_live_drivers=False)
    assert ps.validate(expr=_grp('or', _leaf('nfc'), _grp('and', _leaf('face'), _leaf('fingerprint'))),
                       enforce_live_drivers=False)
    # NFC 与其它因子合取：单独 NFC 不能通过，合法
    assert ps.validate(expr=_grp('and', _leaf('face'), _grp('or', _leaf('nfc'), _leaf('fingerprint'))),
                       enforce_live_drivers=False) == []
    assert ps.validate(expr=_grp('and', _leaf('nfc'), _leaf('signature')),
                       enforce_live_drivers=False) == []

    # 同操作嵌套拍平、去重
    flat = normalize_expr(_grp('and', _leaf('face'), _grp('and', _leaf('face'), _leaf('fingerprint'))))
    assert [f for f in flatten_factors(flat)] == ['face', 'fingerprint']

    # 深度限制
    deep = _leaf('face')
    for _ in range(8):
        deep = _grp('and', deep, _leaf('nfc'))
    with pytest.raises(ValueError):
        normalize_expr(deep)


def test_policy_store_expr_roundtrip_and_legacy(policy_store):
    ps, _ = policy_store
    expr = _grp('and', _leaf('nfc'), _grp('or', _leaf('face'), _leaf('fingerprint')))
    rec = ps.save('alice', expr=expr, enforce_enrolled=False, enforce_live_drivers=False, updated_by='test')
    assert rec['configured'] is True
    got = ps.get('alice')
    assert got['expr'] == normalize_expr(expr)
    assert 'NFC' in got['expr_text'] and '人脸' in got['expr_text'] and '指纹' in got['expr_text']
    assert got['factors'] == ['nfc', 'face', 'fingerprint']
    assert got['rule'] == 'all'
    assert policy_expr(got) == normalize_expr(expr)
    eff = ps.effective('alice')
    assert eff['configured'] is True and eff['expr_text'] == got['expr_text']

    # 旧扁平写法仍然兼容并生成等价表达式
    ps.save('bob', ['face', 'fingerprint'], rule='any', enforce_enrolled=False, enforce_live_drivers=False)
    bob = ps.get('bob')
    assert bob['expr'] == normalize_expr(expr_from_rule(['face', 'fingerprint'], 'any'))
    assert bob['rule'] == 'any'


def test_seamless_engine_single_and_nested_any_order(policy_store, monkeypatch):
    ps, store = policy_store
    calls = []

    def fake_eval(service, store, subject, samples, policy=None, pre_results=None, **kw):
        calls.append((subject, dict(pre_results or {})))
        expr = policy_expr(policy)
        passed = {k: dict(v) for k, v in (pre_results or {}).items() if v.get('passed')}
        # 若有新样本且样本明确 passed，则本次评估不计入；引擎会在 submit_sample 分支单独处理。
        leaves = flatten_factors(expr)
        ok = bool(eval_expr(expr, lambda f: f in passed))
        rem = remaining_options(expr, list(passed.keys()))
        return {
            'subject': subject, 'configured': True, 'passed': ok,
            'done': ok or not rem, 'missing': [f for f in leaves if f not in passed],
            'factors': leaves, 'results': passed, 'remaining_options': rem,
            'remaining_hint': options_hint(rem), 'expr': expr, 'expr_text': describe_expr(expr),
        }

    monkeypatch.setattr(sa, 'evaluate_factors', fake_eval)
    now = [100.0]
    engine = sa.SeamlessAuthEngine(store, None, policy_store=ps, timeout_sec=30.0,
                                   clock=lambda: now[0])
    engine._device_context = lambda: ('', {})

    # 1) 单指纹策略：按一次手指直接放行
    ps.save('fp_only', ['fingerprint'], rule='all', enforce_enrolled=False, enforce_live_drivers=False)
    out = engine.submit_factor('fp_only', 'fingerprint', {'passed': True, 'score': 0.93})
    assert out['action'] == 'grant' and out['subject'] == 'fp_only'
    assert '指纹' in out['summary']
    assert engine.state.subject == ''  # grant 后会话清空

    # 2) NFC + 指纹，先 NFC 后指纹
    ps.save('nfc_fp', ['nfc', 'fingerprint'], rule='all', enforce_enrolled=False, enforce_live_drivers=False)
    out = engine.submit_factor('nfc_fp', 'nfc', {'passed': True, 'score': 1.0})
    assert out['action'] == 'progress'
    assert out['passed_factors'] == ['nfc']
    assert out['remaining_options'] == [['fingerprint']]
    out = engine.submit_factor('nfc_fp', 'fingerprint', {'passed': True, 'score': 0.9})
    assert out['action'] == 'grant'
    assert set(out['passed_factors']) == {'nfc', 'fingerprint'}

    # 3) 嵌套 NFC 且（人脸 或 指纹），先指纹后 NFC 也能放行
    ps.save('nested', expr=_grp('and', _leaf('nfc'), _grp('or', _leaf('face'), _leaf('fingerprint'))),
            enforce_enrolled=False, enforce_live_drivers=False)
    out = engine.submit_factor('nested', 'fingerprint', {'passed': True, 'score': 0.9})
    assert out['action'] == 'progress'
    assert sorted(out['remaining_options'][0]) == ['nfc']
    out = engine.submit_factor('nested', 'nfc', {'passed': True, 'score': 1.0})
    assert out['action'] == 'grant'
    assert '指纹' in out['summary'] and 'NFC' in out['summary']

    # 4) 已通过 NFC 后，指纹失败不应清空 NFC；表达式仍有完成路径
    out = engine.submit_factor('nested', 'nfc', {'passed': True, 'score': 1.0})
    assert out['action'] == 'progress'
    out = engine.submit_factor('nested', 'fingerprint', {'passed': False, 'reason': '质量不足'})
    assert out['action'] == 'progress' and out['factor_passed'] is False
    assert 'nfc' in engine.state.passed
    # 重复提交 NFC 失败不会把已通过的 NFC 降级
    out = engine.submit_factor('nested', 'nfc', {'passed': False, 'reason': '干扰'})
    assert 'nfc' in engine.state.passed
    engine.reset()

    # 5) 换人清空已通过因子：alice 的 NFC 不能给 bob 用
    ps.save('alice2', ['nfc', 'face'], rule='all', enforce_enrolled=False, enforce_live_drivers=False)
    ps.save('bob2', ['nfc', 'face'], rule='all', enforce_enrolled=False, enforce_live_drivers=False)
    out = engine.submit_factor('alice2', 'nfc', {'passed': True, 'score': 1.0})
    assert out['action'] == 'progress'
    assert engine.state.subject == 'alice2' and list(engine.state.passed) == ['nfc']
    out = engine.submit_factor('bob2', 'face', {'passed': True, 'score': 0.9})
    assert out['action'] == 'progress' and out['switched'] is True
    assert engine.state.subject == 'bob2' and list(engine.state.passed) == ['face']

    # 6) 超时后自动丢弃半截会话
    now[0] += 35.0
    out = engine.submit_factor('bob2', 'nfc', {'passed': True, 'score': 1.0})
    assert out['action'] == 'progress'
    assert list(engine.state.passed) == ['nfc']  # face 已过期被清掉
    engine.reset()

    # 7) 含主动因子（签名/声纹口令）的策略不走无感
    ps.save('sig_policy', ['nfc', 'signature'], rule='all', enforce_enrolled=False, enforce_live_drivers=False)
    out = engine.submit_factor('sig_policy', 'nfc', {'passed': True, 'score': 1.0})
    assert out['action'] == 'ignore'

    # 8) 策略未要求的因子被忽略
    out = engine.submit_factor('fp_only', 'face', {'passed': True, 'score': 0.9})
    assert out['action'] == 'ignore'


def test_hid_burst_decoder():
    d = sa.HidBurstDecoder()
    # 高速突发：40ms 内 8 个 hex + 回车
    uid = None
    t = 10.0
    for ch in '04a1b2c3':
        d.feed_char(ch, t)
        t += 0.004
    uid = d.feed_char('\r', t + 0.004)
    assert uid == '04A1B2C3'

    # 人手慢敲（间隔 120ms）不应识别为刷卡
    d.reset()
    t = 20.0
    for ch in '04a1b2c3':
        d.feed_char(ch, t)
        t += 0.12
    assert d.feed_char('\r', t) is None

    # 混入非 hex 字符立即清空，避免拼出错误 UID
    d.reset()
    t = 30.0
    for ch in '04a1':
        d.feed_char(ch, t)
        t += 0.004
    d.feed_char('z', t)
    t += 0.004
    for ch in 'b2c3':
        d.feed_char(ch, t)
        t += 0.004
    assert d.feed_char('\r', t) is None

    # 太短不输出
    d.reset()
    t = 40.0
    for ch in 'abc':
        d.feed_char(ch, t)
        t += 0.004
    assert d.feed_char('\r', t) is None


def test_passive_policy_helpers(policy_store):
    ps, _ = policy_store
    ps.save('nested', expr=_grp('and', _leaf('nfc'), _grp('or', _leaf('face'), _leaf('fingerprint'))),
            enforce_enrolled=False, enforce_live_drivers=False)
    pol = ps.get('nested')
    assert sa.passive_policy_expr(pol) is not None
    assert sa.policy_needs_passive_factor(pol, 'nfc') is True
    assert sa.policy_needs_passive_factor(pol, 'face') is True
    assert sa.policy_needs_passive_factor(pol, 'fingerprint') is True
    ps.save('sig', ['face', 'signature'], rule='all', enforce_enrolled=False, enforce_live_drivers=False)
    sig = ps.get('sig')
    assert sa.passive_policy_expr(sig) is None
    assert sa.policy_needs_passive_factor(sig, 'face') is True


def test_api_policy_expr_roundtrip_and_sync_outbox(tmp_path, monkeypatch):
    """Web API 保存嵌套表达式 → 本地策略可读回 → 写入同步 outbox（云端/其它边缘可同步）。"""
    import json
    import sqlite3

    from cryptography.fernet import Fernet
    from flask import Flask

    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)

    class _CM:
        def get_web_admin_config(self):
            return {'token': 'seamless-test-token'}

        def get_section(self, name):
            return {}

        def set_section(self, name, values):
            pass

        def get_encryption_key(self):
            return key

    from web_admin.biometric_api import create_biometric_blueprint
    app = Flask(__name__)
    app.secret_key = 'seamless-test-secret'
    app.register_blueprint(create_biometric_blueprint(_CM(), str(tmp_path)))
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = 'admin'

    expr = _grp('and', _leaf('nfc'), _grp('or', _leaf('face'), _leaf('fingerprint')))
    # 测试在无 Live 20R 的机器上跑：临时关闭 live 驱动校验只影响本测试，不改产品逻辑
    from biometrics import mfa as mfa_mod
    orig_validate = mfa_mod.PolicyStore.validate

    def _validate_no_live(self, factors=None, rule='all', check_enrolled_for=None,
                          enforce_live_drivers=True, expr=None):
        return orig_validate(self, factors, rule, check_enrolled_for,
                             enforce_live_drivers=False, expr=expr)

    monkeypatch.setattr(mfa_mod.PolicyStore, 'validate', _validate_no_live)
    resp = client.post('/api/biometrics/policy', json={
        'subject': 'alice', 'expr': expr, 'enabled': True, 'enforce_enrolled': False,
    })
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    saved = body['data']
    assert saved['expr'] == normalize_expr(expr)
    assert saved['subject'] == 'alice'

    # 直接读 sqlite 校验同步 outbox 中有对应策略项
    db = tmp_path / 'dd' / 'biometrics.db'
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT entity, op, payload FROM bio_sync_outbox WHERE entity='policy' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, '保存策略后未写入同步 outbox'
    payload = json.loads(row['payload'])
    assert payload['subject'] == 'alice'
    assert payload['expr'] == normalize_expr(expr)
    assert row['op'] == 'set'

    # 非法策略（NFC OR 人脸）必须 400 拒绝
    bad = client.post('/api/biometrics/policy', json={
        'subject': 'bob', 'expr': _grp('or', _leaf('nfc'), _leaf('face')),
        'enabled': True, 'enforce_enrolled': False,
    })
    assert bad.status_code == 400
