"""动态码 2FA（TOTP / Authenticator）算法、绑定、防重放与策略集成测试。"""
from __future__ import annotations

import base64
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet

from biometrics import totp as totp_mod
from biometrics.mfa import (
    FACTOR_MAP, PolicyStore, evaluate_factors, factor_catalog, sample_from_payload_for_factor,
    subject_modality_enrolled,
)
from biometrics.store import BioTemplateStore, TemplateCipher
from biometrics.types import BioSample


@pytest.fixture()
def store(tmp_path):
    key = Fernet.generate_key()
    return BioTemplateStore(str(tmp_path / 'biometrics.db'), cipher=TemplateCipher(key))


def test_totp_rfc6238_vectors_and_uri():
    secret = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'  # RFC 6238 的 "12345678901234567890"
    vectors = [(59, '287082'), (1111111109, '081804'), (1111111111, '050471'),
               (1234567890, '005924'), (2000000000, '279037'), (20000000000, '353130')]
    for ts, expected in vectors:
        assert totp_mod.totp_at(secret, ts) == expected
        ok, step = totp_mod.verify_totp(secret, expected, timestamp=ts, skew=0)
        assert ok and step == int(ts // 30)

    # 容忍 ±1 时间窗；超过则拒绝
    code = totp_mod.totp_at(secret, 1000)
    assert totp_mod.verify_totp(secret, code, timestamp=1035)[0] is True  # 前一个时间步（skew=1 可容忍）
    assert totp_mod.verify_totp(secret, code, timestamp=1200)[0] is False
    assert totp_mod.verify_totp(secret, 'abcdef', timestamp=1000)[0] is False
    assert totp_mod.verify_totp(secret, '12345', timestamp=1000)[0] is False

    sec = totp_mod.generate_secret()
    assert len(sec) == 32
    uri = totp_mod.provisioning_uri('杨海琦', sec)
    u = urlparse(uri)
    assert u.scheme == 'otpauth' and u.netloc == 'totp'
    qs = parse_qs(u.query)
    assert qs['secret'][0] == sec
    assert qs['issuer'][0] == 'CaosBioGuard'
    assert qs['algorithm'][0] == 'SHA1' and qs['digits'][0] == '6' and qs['period'][0] == '30'
    assert 'CaosBioGuard' in u.path
    svg = totp_mod.qr_svg(uri)
    assert svg.lstrip().startswith('<') and 'svg' in svg.lower()
    assert totp_mod.format_manual_key(sec).replace(' ', '') == sec


def test_totp_enroll_confirm_verify_replay_and_lock(store):
    now = 1_700_000_000.0
    assert totp_mod.is_bound(store, 'alice') is False
    assert subject_modality_enrolled(store, 'alice', 'totp')[0] is False

    # 未发绑定直接确认失败
    assert totp_mod.confirm_enroll(store, 'alice', '123456', now=now)['ok'] is False

    begun = totp_mod.begin_enroll(store, 'alice', label='Alice 手机', now=now)
    secret = begun['secret']
    assert begun['pending'] is True and begun['digits'] == 6 and begun['period'] == 30
    st = totp_mod.status(store, 'alice', now=now)
    assert st['bound'] is False and st['pending'] is True
    assert 'secret' not in st

    # 错误动态码不能转正（取远离当前容忍窗口的码）
    wrong = totp_mod.totp_at(secret, now + 300)
    bad = totp_mod.confirm_enroll(store, 'alice', wrong, now=now)
    assert bad['ok'] is False and bad.get('remaining_attempts') == 4

    code = totp_mod.totp_at(secret, now)
    conf = totp_mod.confirm_enroll(store, 'alice', code, now=now)
    assert conf['ok'] is True
    assert conf['status']['bound'] is True and conf['status']['pending'] is False
    assert totp_mod.status(store, 'alice', now=now)['label'] == 'Alice 手机'
    assert subject_modality_enrolled(store, 'alice', 'totp')[0] is True
    # 库里不能是明文密钥
    with store._conn() as conn:
        raw = conn.execute('SELECT secret_enc FROM bio_totp_credentials WHERE subject=?', ('alice',)).fetchone()
    assert raw and b'CAOSBIO1:' in bytes(raw['secret_enc'])
    assert secret.encode() not in bytes(raw['secret_enc'])

    # 认证通过，同一时间步重放被拒绝（含容忍窗口已消费的步）
    ok = totp_mod.verify_for_subject(store, 'alice', code, now=now)
    assert ok['passed'] is True
    replay = totp_mod.verify_for_subject(store, 'alice', code, now=now + 5)
    assert replay['passed'] is False and replay.get('replay') is True
    # 下一组动态码可以通过
    nxt = totp_mod.totp_at(secret, now + 30)
    assert totp_mod.verify_for_subject(store, 'alice', nxt, now=now + 30)['passed'] is True
    # 早先窗口的旧码也不允许回退使用
    assert totp_mod.verify_for_subject(store, 'alice', code, now=now + 30)['passed'] is False

    # 错误输入 5 次锁定 60 秒，锁定期内正确码也拒绝
    t = now + 100
    window = {totp_mod.totp_at(secret, t - 30), totp_mod.totp_at(secret, t), totp_mod.totp_at(secret, t + 30)}
    bad_code = next(c for c in ('000001', '000002', '000003') if c not in window)
    for _ in range(5):
        r = totp_mod.verify_for_subject(store, 'alice', bad_code, now=t)
        assert r['passed'] is False
    assert r.get('locked') is True
    good = totp_mod.totp_at(secret, t)
    locked = totp_mod.verify_for_subject(store, 'alice', good, now=t + 1)
    assert locked['passed'] is False and locked.get('locked') is True
    # 锁定结束后正确码通过（使用新的时间步避免重放）
    assert totp_mod.verify_for_subject(store, 'alice', totp_mod.totp_at(secret, t + 61), now=t + 61)['passed'] is True


def test_totp_rebind_keeps_old_until_confirmed_and_expiry(store):
    now = 1_700_001_000.0
    s1 = totp_mod.begin_enroll(store, 'bob', now=now)['secret']
    assert totp_mod.confirm_enroll(store, 'bob', totp_mod.totp_at(s1, now), now=now)['ok'] is True

    # 发起换绑但未确认：旧密钥仍然有效
    s2 = totp_mod.begin_enroll(store, 'bob', now=now + 5)['secret']
    assert s2 != s1
    assert totp_mod.status(store, 'bob', now=now + 5)['bound'] is True
    assert totp_mod.verify_for_subject(store, 'bob', totp_mod.totp_at(s1, now + 30), now=now + 30)['passed'] is True

    # 超过 10 分钟未确认：待确认密钥过期，旧密钥继续有效
    exp = totp_mod.confirm_enroll(store, 'bob', totp_mod.totp_at(s2, now + 700), now=now + 700)
    assert exp['ok'] is False and '过期' in exp['reason']
    assert totp_mod.verify_for_subject(store, 'bob', totp_mod.totp_at(s1, now + 730), now=now + 730)['passed'] is True

    # 重新发起并确认，新密钥生效
    s3 = totp_mod.begin_enroll(store, 'bob', now=now + 800)['secret']
    assert totp_mod.confirm_enroll(store, 'bob', totp_mod.totp_at(s3, now + 800), now=now + 800)['ok'] is True
    assert totp_mod.verify_for_subject(store, 'bob', totp_mod.totp_at(s3, now + 830), now=now + 830)['passed'] is True
    assert totp_mod.unbind(store, 'bob') is True
    assert totp_mod.is_bound(store, 'bob') is False


def test_totp_factor_policy_and_evaluate(store, monkeypatch):
    assert 'totp' in FACTOR_MAP
    ps = PolicyStore(store)
    expr = {'op': 'and', 'children': [{'factor': 'face'}, {'factor': 'totp'}]}
    errs = ps.validate(expr=expr, enforce_live_drivers=False)
    assert errs == []
    # 未绑定时开启 check_enrolled_for 拦截
    errs_totp_only = ps.validate(expr={'factor': 'totp'}, check_enrolled_for='alice', enforce_live_drivers=False)
    assert any('动态码' in e for e in errs_totp_only)

    now = 1_700_002_000.0
    sec = totp_mod.begin_enroll(store, 'alice', now=now)['secret']
    assert totp_mod.confirm_enroll(store, 'alice', totp_mod.totp_at(sec, now), now=now)['ok'] is True
    # 动态码已绑定后，仅 TOTP 因子的策略可以通过已录入校验
    assert ps.validate(expr={'factor': 'totp'}, check_enrolled_for='alice', enforce_live_drivers=False) == []
    ps.save('alice', expr=expr, enabled=True, enforce_enrolled=False, enforce_live_drivers=False)

    sample = sample_from_payload_for_factor('totp', {'code': ' 123 456 '})
    assert isinstance(sample, BioSample) and sample.kind == 'totp'
    assert sample_from_payload_for_factor('totp', {'code': 'abcdef'}) is None

    # 用 face 预通过 + totp 真实核验（face 不传样本，由 pre_results 承担）
    # evaluate_factors 未传 now 时按服务器时钟核验，这里固定 TOTP 时钟到 now 以稳定复现
    monkeypatch.setattr(totp_mod.time, 'time', lambda: now)
    pre = {'face': {'factor': 'face', 'passed': True, 'score': 0.95, 'state': 'pass'}}
    code = totp_mod.totp_at(sec, now + 30)
    out = evaluate_factors(None, store, 'alice', {'totp': {'code': code}}, pre_results=pre)
    assert out['passed'] is True, out
    assert out['results']['totp']['passed'] is True
    # 同一动态码再次核验被防重放拒绝
    out2 = evaluate_factors(None, store, 'alice', {'totp': {'code': code}}, pre_results=pre)
    assert out2['passed'] is False
    assert '已使用' in out2['results']['totp']['reason']

    # 策略目录包含 totp 且可选择、已绑定状态为 true
    cat = factor_catalog(store, 'alice', context='web', registry=None, config_manager=None)
    t = [x for x in cat if x['key'] == 'totp'][0]
    assert t['selectable'] is True and t['policy_selectable'] is True and t['enrolled'] is True


def test_totp_sync_cross_store_uses_receiver_cipher(tmp_path):
    """云端导出的 totp 同步项在另一台不同加密密钥的边缘 store 上可落库并核验。"""
    key1, key2 = Fernet.generate_key(), Fernet.generate_key()
    cloud = BioTemplateStore(str(tmp_path / 'cloud.db'), cipher=TemplateCipher(key1))
    edge = BioTemplateStore(str(tmp_path / 'edge.db'), cipher=TemplateCipher(key2))
    now = 1_700_003_000.0
    sec = totp_mod.begin_enroll(cloud, 'alice', now=now)['secret']
    assert totp_mod.confirm_enroll(cloud, 'alice', totp_mod.totp_at(sec, now), now=now)['ok'] is True
    payload = totp_mod.export_sync_payload(cloud, 'alice')
    assert payload and payload['subject'] == 'alice'
    item = {'entity_key': 'totp:alice', 'entity': 'totp', 'op': 'set', 'subject': 'alice', 'payload': payload}
    with edge._lock, edge._conn() as conn:
        totp_mod.apply_sync_item_conn(edge, conn, item)
        conn.commit()
    assert totp_mod.is_bound(edge, 'alice') is True
    assert totp_mod.verify_for_subject(edge, 'alice', totp_mod.totp_at(sec, now + 30), now=now + 30)['passed'] is True
    # 相同密钥重复同步保持已使用时间步（防重放状态不被远端旧包刷新清零）
    payload_old = dict(payload, updated_at=now)
    with edge._lock, edge._conn() as conn:
        totp_mod.apply_sync_item_conn(edge, conn, {'op': 'set', 'subject': 'alice', 'payload': payload_old})
        conn.commit()
    replay = totp_mod.verify_for_subject(edge, 'alice', totp_mod.totp_at(sec, now + 30), now=now + 35)
    assert replay['passed'] is False and replay.get('replay') is True
    # delete 墓碑项解绑
    with edge._lock, edge._conn() as conn:
        totp_mod.apply_sync_item_conn(edge, conn, {'op': 'delete', 'subject': 'alice', 'payload': {'subject': 'alice'}})
        conn.commit()
    assert totp_mod.is_bound(edge, 'alice') is False


def test_totp_web_api_begin_confirm_status_delete_and_outbox(tmp_path, monkeypatch):
    import json
    import sqlite3
    import time

    from flask import Flask

    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)

    class _CM:
        def get_web_admin_config(self):
            return {'token': 'totp-test-token'}

        def get_section(self, name):
            return {}

        def set_section(self, name, values):
            pass

        def get_encryption_key(self):
            return key

    from web_admin.biometric_api import create_biometric_blueprint
    app = Flask(__name__)
    app.secret_key = 'totp-test-secret'
    app.register_blueprint(create_biometric_blueprint(_CM(), str(tmp_path)))
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = 'admin'

    # 未登录拒绝
    anon = app.test_client()
    assert anon.get('/api/biometrics/totp/status?subject=alice').status_code == 401
    assert anon.post('/api/biometrics/totp/begin', json={'subject': 'alice'}).status_code == 401

    st0 = client.get('/api/biometrics/totp/status?subject=alice').get_json()['data']
    assert st0['bound'] is False

    r = client.post('/api/biometrics/totp/begin', json={'subject': 'alice', 'label': 'Alice 手机'})
    assert r.status_code == 200, r.get_data(as_text=True)
    d = r.get_json()['data']
    assert d['manual_key'].replace(' ', '') == d['secret']
    assert '<svg' in d['qr_svg'] and d['otpauth_uri'].startswith('otpauth://totp/')
    assert d['pending'] is True

    # 错误码被拒绝（420 秒外）
    wrong = totp_mod.totp_at(d['secret'], time.time() + 420)
    bad = client.post('/api/biometrics/totp/confirm', json={'subject': 'alice', 'code': wrong})
    assert bad.status_code == 400

    code = totp_mod.totp_at(d['secret'], time.time())
    ok = client.post('/api/biometrics/totp/confirm', json={'subject': 'alice', 'code': code})
    assert ok.status_code == 200, ok.get_data(as_text=True)
    st = ok.get_json()['data']
    assert st['bound'] is True and st['label'] == 'Alice 手机'
    assert 'secret' not in st

    # 持久化状态不返回密钥，且 outbox 写入 totp set 项并可供其他节点同步
    st2 = client.get('/api/biometrics/totp/status?subject=alice').get_json()['data']
    assert st2['bound'] is True and 'secret' not in st2
    db = tmp_path / 'dd' / 'biometrics.db'
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT entity, op, payload FROM bio_sync_outbox WHERE entity='totp' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        cred = conn.execute('SELECT secret_enc FROM bio_totp_credentials WHERE subject=?', ('alice',)).fetchone()
    finally:
        conn.close()
    assert row is not None and row['op'] == 'set'
    payload = json.loads(row['payload'])
    assert payload['subject'] == 'alice' and payload.get('secret_b64')
    assert cred is not None and b'CAOSBIO1:' in bytes(cred['secret_enc'])
    assert d['secret'].encode() not in bytes(cred['secret_enc'])

    # 解绑后状态清空并写 delete 墓碑
    rdel = client.post('/api/biometrics/totp/delete', json={'subject': 'alice'})
    assert rdel.status_code == 200, rdel.get_data(as_text=True)
    assert rdel.get_json()['data']['deleted'] is True
    assert rdel.get_json()['data']['totp']['bound'] is False
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        row2 = conn.execute(
            "SELECT op FROM bio_sync_outbox WHERE entity='totp' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert row2 is not None and row2['op'] == 'delete'


def test_edge_mfa_dialog_has_totp_card_and_accepts_code(store):
    """边缘主屏多因子弹窗：含 totp 策略时出现 6 位动态码输入卡，输入正确码后自动放行。"""
    import os
    import time
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtWidgets import QApplication, QWidget
    app = QApplication.instance() or QApplication([])

    now = time.time()
    sec = totp_mod.begin_enroll(store, 'alice', now=now)['secret']
    assert totp_mod.confirm_enroll(store, 'alice', totp_mod.totp_at(sec, now), now=now)['ok'] is True
    PolicyStore(store).save('alice', expr={'factor': 'totp'}, enabled=True,
                            enforce_enrolled=True, enforce_live_drivers=False)

    from sideUI.terminal.mfa_widgets import MfaSessionDialog
    host = QWidget()
    dlg = MfaSessionDialog(host, 'alice', None, store, None, timeout_sec=30.0)
    try:
        ref = dlg._card_widgets.get('totp')
        assert ref is not None and ref.get('totp_edit') is not None
        edit = ref['totp_edit']
        assert edit.maxLength() == 6
        # 只保留数字，最多 6 位
        edit.setText('12ab34')
        assert edit.text() == '1234'
        edit.setText('')
        dlg._submit_totp('totp', edit)
        assert dlg._finished_clean is False and 'totp' not in dlg._passed

        emitted = []
        dlg.verified.connect(emitted.append)
        edit.setText(totp_mod.totp_at(sec, time.time()))
        dlg._submit_totp('totp', edit)
        app.processEvents()
        assert dlg.result() == 1 and len(emitted) == 1
        assert emitted[0]['subject'] == 'alice'
        assert '动态码' in emitted[0]['summary']
        assert edit.text() == ''
    finally:
        dlg.reject()
        dlg.close()
        dlg.deleteLater()
        host.close()
        host.deleteLater()
        app.processEvents()
