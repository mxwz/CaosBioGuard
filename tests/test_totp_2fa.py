"""动态码 2FA（TOTP / Authenticator）算法、绑定、防重放、云边同步与 Web 登录二次验证测试。

TOTP 定位：仅用于云端 Web 管理后台登录后的二次验证（第一因子通过后再输入 6 位动态码），
不再作为门禁/通行认证策略因子，也不用于边缘端主屏核验或边缘管理台登录。
"""
from __future__ import annotations

import base64
import json
import sqlite3
import time
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet

from biometrics import totp as totp_mod
from biometrics.mfa import (
    FACTOR_MAP, PolicyStore, evaluate_factors, factor_catalog, sample_from_payload_for_factor,
    subject_modality_enrolled,
)
from biometrics.store import BioTemplateStore, TemplateCipher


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


def test_totp_not_access_factor(store):
    """TOTP 仅用于 Web 登录 2FA：不再进入门禁因子表/策略目录/核验评估。"""
    assert 'totp' not in FACTOR_MAP
    ps = PolicyStore(store)
    errs = ps.validate(expr={'factor': 'totp'}, check_enrolled_for='alice', enforce_live_drivers=False)
    assert errs, '门禁策略不应接受已移除的 totp 因子'
    cat = factor_catalog(store, 'alice', context='web', registry=None, config_manager=None)
    assert all(x['key'] != 'totp' for x in cat)
    assert sample_from_payload_for_factor('totp', {'code': '123456'}) is None
    assert subject_modality_enrolled(store, 'alice', 'totp')[0] is False

    now = 1_700_002_000.0
    sec = totp_mod.begin_enroll(store, 'alice', now=now)['secret']
    assert totp_mod.confirm_enroll(store, 'alice', totp_mod.totp_at(sec, now), now=now)['ok'] is True
    out = evaluate_factors(None, store, 'alice', {'totp': {'code': totp_mod.totp_at(sec, now + 30)}})
    assert out['passed'] is False
    # 绑定 TOTP 不影响门禁侧任何模态的已录入状态
    assert subject_modality_enrolled(store, 'alice', 'face')[0] is False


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
    assert anon.get('/api/biometrics/totp/status?subject=admin').status_code == 401
    assert anon.post('/api/biometrics/totp/begin', json={'subject': 'admin'}).status_code == 401

    # 普通员工不是管理员登录账号：禁止绑定 Web 登录 TOTP
    bad_subject = client.post('/api/biometrics/totp/begin', json={'subject': 'alice'})
    assert bad_subject.status_code == 400

    st0 = client.get('/api/biometrics/totp/status?subject=admin').get_json()['data']
    assert st0['bound'] is False

    r = client.post('/api/biometrics/totp/begin', json={'subject': 'admin', 'label': 'Admin 手机'})
    assert r.status_code == 200, r.get_data(as_text=True)
    d = r.get_json()['data']
    assert d['manual_key'].replace(' ', '') == d['secret']
    assert '<svg' in d['qr_svg'] and d['otpauth_uri'].startswith('otpauth://totp/')
    assert d['pending'] is True

    # 错误码被拒绝（420 秒外）
    wrong = totp_mod.totp_at(d['secret'], time.time() + 420)
    bad = client.post('/api/biometrics/totp/confirm', json={'subject': 'admin', 'code': wrong})
    assert bad.status_code == 400

    code = totp_mod.totp_at(d['secret'], time.time())
    ok = client.post('/api/biometrics/totp/confirm', json={'subject': 'admin', 'code': code})
    assert ok.status_code == 200, ok.get_data(as_text=True)
    st = ok.get_json()['data']
    assert st['bound'] is True and st['label'] == 'Admin 手机'
    assert 'secret' not in st

    # 持久化状态不返回密钥，且 outbox 写入 totp set 项并可供其他节点同步
    st2 = client.get('/api/biometrics/totp/status?subject=admin').get_json()['data']
    assert st2['bound'] is True and 'secret' not in st2
    db = tmp_path / 'dd' / 'biometrics.db'
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT entity, op, payload FROM bio_sync_outbox WHERE entity='totp' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        cred = conn.execute('SELECT secret_enc FROM bio_totp_credentials WHERE subject=?', ('admin',)).fetchone()
    finally:
        conn.close()
    assert row is not None and row['op'] == 'set'
    payload = json.loads(row['payload'])
    assert payload['subject'] == 'admin' and payload.get('secret_b64')
    assert cred is not None and b'CAOSBIO1:' in bytes(cred['secret_enc'])
    assert d['secret'].encode() not in bytes(cred['secret_enc'])

    # 解绑后状态清空并写 delete 墓碑
    rdel = client.post('/api/biometrics/totp/delete', json={'subject': 'admin'})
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


class _LoginCM:
    def __init__(self, key: str):
        self.key = key
        self.sec = {
            'WebAdmin': {'token': '', 'port': '6100'},
            'Cloud': {'enabled': 'false'},
            'Sync': {'secret': 'test-sync-secret-123456'},
            'Kiosk': {'liveness_mode': 'off'},
        }

    def get_web_admin_config(self):
        return dict(self.sec.get('WebAdmin') or {})

    def get_section(self, name):
        return dict(self.sec.get(name, {}) or {})

    def set_section(self, name, values):
        self.sec.setdefault(name, {}).update(values or {})

    def get_encryption_key(self):
        return self.key

    def get_enums(self):
        return {}

    def get_session_timeout(self):
        return 60


class _LoginDb:
    def __init__(self):
        self.logs = []
        self.database = {}

    def add_admin_log(self, user, action, target, detail, level='normal', *a, **kw):
        self.logs.append((str(user), str(action), str(target), str(detail)))


def _login_env(tmp_path, monkeypatch):
    import os
    import sys
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for p in (repo, os.path.join(repo, 'web_admin')):
        if p not in sys.path:
            sys.path.insert(0, p)
    from web_admin import app as web_app, admin_security
    cm = _LoginCM(key)
    db = _LoginDb()
    monkeypatch.setattr(web_app, 'BASE_DIR', str(tmp_path))
    monkeypatch.setattr(web_app, 'db_manager', db)
    monkeypatch.setattr(web_app, 'config_manager', cm)
    monkeypatch.setattr(web_app.app.config, 'ADMIN_TOKEN', '', raising=False)
    web_app._LOGIN_ATTEMPTS.clear()
    return web_app, cm, db, admin_security


def test_web_login_totp_second_factor_forced_and_verified(tmp_path, monkeypatch):
    """绑定 TOTP 的管理员：第一因子通过后仅进入 pending 2FA，输对动态码才建立登录会话。"""
    web_app, cm, db, admin_security = _login_env(tmp_path, monkeypatch)
    pwd = 'AdminPass2027'
    admin_security.set_password(str(tmp_path), 'admin', pwd)
    # 绑定内置 admin 的 TOTP
    store = BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'),
                             config_manager=cm)
    now = time.time()
    sec = totp_mod.begin_enroll(store, 'admin', label='Admin Phone', now=now)['secret']
    assert totp_mod.confirm_enroll(store, 'admin', totp_mod.totp_at(sec, now), now=now)['ok'] is True

    client = web_app.app.test_client()
    ip = {'REMOTE_ADDR': '10.20.0.5'}
    r1 = client.post('/login', data={'login_type': 'password', 'username': 'admin', 'password': pwd},
                     environ_base=ip)
    assert r1.status_code in (302, 303), r1.get_data(as_text=True)
    assert '/login/2fa' in r1.headers.get('Location', '')
    with client.session_transaction() as s:
        assert s.get('pending_2fa') and s.get('pending_user') == 'admin'
        assert not s.get('logged_in'), '第一因子通过后未完成动态码前不得建立正式登录会话'
    # 待验证态访问业务接口应回到登录页，不得进入后台
    r_index = client.get('/api/features/status', environ_base=ip)
    assert r_index.status_code in (302, 303, 401, 403, 404)
    # 待验证态访问 /login 也会回到 /login/2fa
    r_get = client.get('/login', environ_base=ip)
    assert r_get.status_code in (302, 303) and '/login/2fa' in r_get.headers.get('Location', '')
    # 错误动态码 400，仍不得登录
    wrong = totp_mod.totp_at(sec, time.time() + 420)
    r_bad = client.post('/login/2fa', data={'code': wrong}, environ_base=ip)
    assert r_bad.status_code == 400
    with client.session_transaction() as s:
        assert s.get('pending_2fa') and not s.get('logged_in')
    # 正确动态码通过，建立正式会话且标记 login_2fa
    good = totp_mod.totp_at(sec, time.time())
    r_ok = client.post('/login/2fa', data={'code': good}, environ_base=ip)
    assert r_ok.status_code in (302, 303), r_ok.get_data(as_text=True)
    with client.session_transaction() as s:
        assert s.get('logged_in') is True and s.get('user') == 'admin'
        assert s.get('login_type') == 'password' and s.get('login_2fa') is True
        assert not s.get('pending_2fa')
    assert any('动态码二次验证' in log[3] for log in db.logs)


def test_web_login_totp_pending_cancel_and_unbind_guard(tmp_path, monkeypatch):
    """pending 2FA 可取消；若账号在待验证期间被解绑，不允许继续提交旧 pending 登录。"""
    web_app, cm, db, admin_security = _login_env(tmp_path, monkeypatch)
    pwd = 'AdminPass2027'
    admin_security.set_password(str(tmp_path), 'admin', pwd)
    store = BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'), config_manager=cm)
    now = time.time()
    sec = totp_mod.begin_enroll(store, 'admin', now=now)['secret']
    assert totp_mod.confirm_enroll(store, 'admin', totp_mod.totp_at(sec, now), now=now)['ok'] is True
    client = web_app.app.test_client()
    ip = {'REMOTE_ADDR': '10.20.0.6'}
    r1 = client.post('/login', data={'login_type': 'password', 'username': 'admin', 'password': pwd},
                     environ_base=ip)
    assert '/login/2fa' in r1.headers.get('Location', '')
    # 取消返回登录
    r_cancel = client.get('/logout', environ_base=ip)
    assert r_cancel.status_code in (302, 303)
    with client.session_transaction() as s:
        assert not s.get('pending_2fa') and not s.get('logged_in')

    # 再次让第一因子通过进入 pending；随后模拟解绑，再打开 2FA 页面应被送回登录
    r2 = client.post('/login', data={'login_type': 'password', 'username': 'admin', 'password': pwd},
                     environ_base=ip)
    assert '/login/2fa' in r2.headers.get('Location', '')
    assert totp_mod.unbind(store, 'admin') is True
    r_after = client.get('/login/2fa', environ_base=ip)
    assert r_after.status_code in (302, 303) and '/login' in r_after.headers.get('Location', '')
    with client.session_transaction() as s:
        assert not s.get('logged_in') and not s.get('pending_2fa')
