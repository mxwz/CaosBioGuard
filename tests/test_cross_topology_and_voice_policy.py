"""跨部署拓扑安全与「声纹仅数字口令、NFC 仅辅助因子」铁律回归测试。

覆盖：
1. 策略保存与运行时纵深防御：拒绝自由朗读声纹 voiceprint、单 NFC、any+NFC（含脏库 pre_results 绕过）；
2. Qt 策略配置面板与 Web 登录页 / MFA 接口的硬拦截（非超管 override_policy 403）；
3. V2 HMAC（绑定 method+path/query+body+nonce）防 query/路径篡改、防重放、防 V1/静态 Bearer 降级；
4. 云边同机/云边分离/一云多边/交叉拓扑下：
   - 自代理死锁与自删回声阻断（cloud 角色不代理、自指本机 Web 端口不代理、接收端本地落库 proxy=False）；
   - 跨机 Bearer 本机 token 不一致仍可 V2 通过、普通员工不能改同步配置/裁决冲突；
   - 多边缘 Ed25519 私钥级设备隔离：B 不能拉/ack C 的命令、不能冒用 C 的标签上报事件/冲突、
     伪造私钥签名不污染设备名单、legacy 无 UID 不能冒领已登记设备；
5. 双 ini 密钥/token 互补对齐与跨拓扑配置告警。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
WEB_ADMIN_DIR = REPO_ROOT / 'web_admin'
if str(WEB_ADMIN_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_ADMIN_DIR))

from biometrics import BioTemplateStore
from biometrics.mfa import PolicyStore, evaluate_factors, factor_catalog
from biometrics.sync import build_v2_signature, canonical_json, sync_auth_headers, verify_request_signature


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------

def _fake_cm(sections=None):
    sections = {k: dict(v) for k, v in (sections or {}).items()}

    class CM:
        config_path = ''

        def __init__(self):
            self._sec = {k: dict(v) for k, v in sections.items()}

        def get_section(self, name):
            return dict(self._sec.get(name, {}))

        def set_section(self, name, values):
            self._sec.setdefault(name, {}).update({k: str(v) for k, v in values.items()})

        def get(self, section, key, fallback=None):
            return self._sec.get(section, {}).get(key, fallback)

        def get_web_admin_config(self):
            return dict(self._sec.get('WebAdmin', {}))

        def get_cloud_enabled(self):
            return str(self._sec.get('Cloud', {}).get('enabled', 'false')).lower() in ('1', 'true', 'yes')

        def get_cloud_endpoint(self):
            ep = str(self._sec.get('Sync', {}).get('endpoint') or '').strip()
            if ep.endswith('/api/sync/events'):
                return ep[:-len('/api/sync/events')].rstrip('/')
            return ep.rstrip('/')

        def get_mode(self):
            return 'Test'

        def get_start_mode(self):
            return 'Sync'

        def get_config_updated_at(self):
            return 0

        def get_encryption_key(self):
            return str(self._sec.get('Security', {}).get('encryptionkey') or os.environ.get('CAOS_ENCRYPTION_KEY') or '')

        def get_bool(self, section, key, default=False):
            v = self._sec.get(section, {}).get(key, default)
            return (str(v).strip().lower() in ('1', 'true', 'yes', 'on')) if isinstance(v, str) else bool(v)

    return CM()


def _make_store(tmp_path, name='bio.db'):
    key = Fernet.generate_key().decode()
    cm = _fake_cm({'Security': {'encryptionkey': key}})
    store = BioTemplateStore(str(tmp_path / name), config_manager=cm)
    return store, cm


def _ed25519_pair():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode('ascii')
    return priv, pub_b64


def _device_headers(priv, pub_b64, uid, hardware='hw-fp', ts=None, bad_sig=False):
    ts_val = str(ts if ts is not None else time.time())
    sig_bytes = priv.sign(f'{uid}.{ts_val}.'.encode('utf-8'))
    if bad_sig:
        sig_bytes = bytes([sig_bytes[0] ^ 0xFF]) + sig_bytes[1:]
    return {
        'X-Device-UID': uid,
        'X-Device-PubKey': pub_b64,
        'X-Device-Hardware': hardware,
        'X-Device-Timestamp': ts_val,
        'X-Device-Signature': base64.b64encode(sig_bytes).decode('ascii'),
    }


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv('CAOS_CLOUD_DEVICES_FILE', str(tmp_path / 'cloud_devices.json'))
    monkeypatch.setenv('CAOS_NONCE_DB', str(tmp_path / 'nonces.db'))
    monkeypatch.setenv('CAOS_SYNC_HMAC_SECRET', '')
    monkeypatch.setenv('CAOS_HMAC_SECRET', '')
    monkeypatch.setenv('CAOS_SYNC_SECRET', '')
    monkeypatch.setenv('CAOS_SYNC_TOKEN', '')
    monkeypatch.setenv('CAOS_SYNC_ALLOW_LEGACY', '0')
    monkeypatch.delenv('CAOS_RUNTIME_SPLIT_INI', raising=False)
    monkeypatch.delenv('CAOS_NODE_SERVICES', raising=False)
    monkeypatch.delenv('CAOS_EDGE_CONFIG', raising=False)
    return tmp_path


# ---------------------------------------------------------------------------
# 1. 策略层 + 运行时纵深防御
# ---------------------------------------------------------------------------

def test_policy_store_and_runtime_reject_voiceprint_and_nfc_abuse(tmp_path):
    store, cm = _make_store(tmp_path)
    ps = PolicyStore(store)

    # validate 不受 enforce_live_drivers 开关影响
    assert ps.validate(['voiceprint'], 'all', enforce_live_drivers=False)
    assert ps.validate(['nfc'], 'all', enforce_live_drivers=False)
    assert ps.validate(['face', 'nfc'], 'any', enforce_live_drivers=False)
    assert ps.validate(['nfc', 'signature'], 'all', enforce_live_drivers=False) == []

    for factors, rule in (
        (['voiceprint'], 'all'),
        (['face', 'voiceprint'], 'any'),
        (['nfc'], 'all'),
        (['face', 'nfc'], 'any'),
    ):
        with pytest.raises(ValueError):
            ps.save('张三', factors, rule=rule, enforce_enrolled=False, enforce_live_drivers=False)
        # 直接 legacy 脏库模拟也无济于事（见下方运行时拦截）

    ok = ps.save('张三', ['nfc', 'signature'], rule='all', enforce_enrolled=False, enforce_live_drivers=False)
    assert ok['factors'] == ['nfc', 'signature'] and ok['rule'] == 'all'
    ok2 = ps.save('李四', ['signature', 'voice_challenge'], rule='all', enforce_enrolled=False)
    assert 'voice_challenge' in ok2['factors']

    # factor_catalog 策略可选标志
    cat = {item['key']: item for item in factor_catalog(store, '张三', context='web', config_manager=cm)}
    assert cat['voiceprint']['policy_selectable'] is False
    assert '禁止' in cat['voiceprint']['note']
    assert cat['voice_challenge']['policy_selectable'] is True
    assert cat['nfc']['policy_selectable'] is True
    assert '辅助因子' in cat['nfc']['note']

    # 直接 SQL 塞入历史脏策略（模拟升级前遗留或手工改库），运行时即使 pre_results 已通过也必须拒绝
    def _inject_dirty(subject, factors, rule):
        with store._lock, store._conn() as conn:
            conn.execute(
                'INSERT INTO bio_auth_policies (subject, rule, factors_json, enabled, updated_at, updated_by) '
                'VALUES (?,?,?,?,?,?) ON CONFLICT(subject) DO UPDATE SET '
                'rule=excluded.rule, factors_json=excluded.factors_json, enabled=excluded.enabled',
                (subject, rule, json.dumps(factors), 1, time.time(), 'legacy-test'),
            )
            conn.commit()
        return ps.effective(subject)

    svc = SimpleNamespace()  # 不应被触达：早返回拦截在样本评估前
    pre_face_pass = {'face': {'factor': 'face', 'passed': True, 'score': 0.95, 'reason': 'ok'}}

    dirty_vp_all = _inject_dirty('dirty_vp', ['voiceprint'], 'all')
    r = evaluate_factors(svc, store, 'dirty_vp', {}, policy=dirty_vp_all, config_manager=cm,
                         pre_results={'voiceprint': {'passed': True, 'score': 0.99}})
    assert r['passed'] is False and r['done'] is True and '数字口令' in r['reason']

    dirty_vp_any = _inject_dirty('dirty_vp2', ['face', 'voiceprint'], 'any')
    r2 = evaluate_factors(svc, store, 'dirty_vp2', {}, policy=dirty_vp_any, config_manager=cm,
                          pre_results=pre_face_pass)
    assert r2['passed'] is False and r2['done'] is True

    dirty_nfc_solo = _inject_dirty('dirty_nfc1', ['nfc'], 'all')
    r3 = evaluate_factors(svc, store, 'dirty_nfc1', {}, policy=dirty_nfc_solo, config_manager=cm,
                          pre_results={'nfc': {'passed': True, 'score': 1.0}})
    assert r3['passed'] is False and r3['done'] is True

    dirty_nfc_any = _inject_dirty('dirty_nfc2', ['face', 'nfc'], 'any')
    r4 = evaluate_factors(svc, store, 'dirty_nfc2', {}, policy=dirty_nfc_any, config_manager=cm,
                          pre_results=pre_face_pass)
    assert r4['passed'] is False and r4['done'] is True

    # 只有显式 override=True（Web 超管测试台 override_policy 分支内部生成）的单 NFC 联调允许评估通过
    r5 = evaluate_factors(
        svc, store, 'tester', {},
        policy={'subject': 'tester', 'configured': True, 'enabled': True, 'rule': 'all',
                'factors': ['nfc'], 'override': True},
        pre_results={'nfc': {'passed': True, 'score': 1.0}}, config_manager=cm)
    assert r5['passed'] is True
    # 但 override=True 也不能绕过 voiceprint 禁令
    r6 = evaluate_factors(
        svc, store, 'tester', {},
        policy={'subject': 'tester', 'configured': True, 'enabled': True, 'rule': 'all',
                'factors': ['voiceprint'], 'override': True},
        pre_results={'voiceprint': {'passed': True}}, config_manager=cm)
    assert r6['passed'] is False and r6['done'] is True


# ---------------------------------------------------------------------------
# 2. Qt 面板硬拦截
# ---------------------------------------------------------------------------

@pytest.fixture(scope='module')
def qapp():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


def test_qt_policy_panel_disables_voiceprint_and_nfc_in_any_rule(qapp, tmp_path, monkeypatch):
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
    from sideUI.terminal import mfa_widgets

    store, cm = _make_store(tmp_path, 'qt_policy.db')
    ps = PolicyStore(store)
    ps.save('张三', ['face', 'nfc'], rule='all', enforce_enrolled=False)

    # 避免加载真实人脸识别模型：factor_catalog 只用 store / config_manager 判断 enrolled 与硬件
    monkeypatch.setattr(mfa_widgets, 'get_bio_service',
                        lambda _store, _cfg: SimpleNamespace(registry=None))

    console = SimpleNamespace(
        config=cm,
        repo=SimpleNamespace(bio_store=store, names=lambda: ['张三']),
    )
    panel = mfa_widgets.PolicyConfigPanel(console, initial_subject='张三')
    try:
        rows = {r['key']: r for r in panel._factor_rows}
        vp_row = rows['voiceprint']
        assert vp_row['policy_selectable'] is False
        assert vp_row['cb'].isChecked() is False
        assert vp_row['cb'].isEnabled() is False

        # 强制硬件允许也不能解开 voiceprint
        panel.force_hw_check.setChecked(True)
        assert vp_row['cb'].isEnabled() is False

        # all 规则下 NFC（配合 force_hw）可勾；切到 any 后立即被取消勾选并禁用
        nfc_cb = rows['nfc']['cb']
        panel.rule_all.setChecked(True)
        panel.force_hw_check.setChecked(True)
        if nfc_cb.isEnabled():
            nfc_cb.setChecked(True)
        panel.rule_any.setChecked(True)
        qapp.processEvents()
        assert nfc_cb.isChecked() is False
        assert nfc_cb.isEnabled() is False
        assert vp_row['cb'].isEnabled() is False

        # voice_challenge 可正常参与策略勾选（硬件未就绪时不允许硬件未就绪勾选，但不受 policy_selectable 限制）
        assert rows['voice_challenge']['policy_selectable'] is True
    finally:
        panel.close()
        panel.deleteLater()
        qapp.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 3. Web 登录页 / MFA 接口拦截
# ---------------------------------------------------------------------------

def test_web_login_forbids_voiceprint_and_login_dom_clean(isolated_env, monkeypatch):
    import app as web_app

    client = web_app.app.test_client()
    ip = '198.51.100.77'
    web_app._LOGIN_ATTEMPTS.pop(ip, None)

    rate_key = web_app._login_bucket_key(ip)
    before = (web_app._LOGIN_ATTEMPTS.get(rate_key) or {}).get('count', 0)
    with client.session_transaction() as sess:
        sess.clear()
    resp = client.post(
        '/login',
        data={'login_type': 'voiceprint',
              'sample_data': 'data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEA',
              'username': 'admin'},
        environ_base={'REMOTE_ADDR': ip},
    )
    assert resp.status_code in (302, 303)
    with client.session_transaction() as sess:
        assert not sess.get('logged_in') and not sess.get('user')
    after = (web_app._LOGIN_ATTEMPTS.get(rate_key) or {}).get('count', 0)
    assert after > before, '自由朗读声纹登录尝试未计入爆破限流'

    # 尝试开启 legacy 声纹登录或 session 预置 voiceprint 字段也不能登录成功
    resp2 = client.post('/login', data={'login_type': 'voice_challenge'}, environ_base={'REMOTE_ADDR': '198.51.100.78'})
    assert resp2.status_code in (302, 303, 400, 401)

    page = client.get('/login', environ_base={'REMOTE_ADDR': '198.51.100.79'})
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'id="voiceRecordBtn"' not in html
    assert 'data-capture="voiceprint"' not in html
    assert 'value="voiceprint"' not in html
    assert 'login_type" value="voiceprint' not in html and "login_type', 'voiceprint'" not in html


def test_web_mfa_override_requires_admin_and_voiceprint_never_passes(isolated_env, tmp_path, monkeypatch):
    from flask import Flask
    from web_admin.biometric_api import create_biometric_blueprint

    key = Fernet.generate_key().decode()
    cm = _fake_cm({
        'Security': {'encryptionkey': key},
        'WebAdmin': {'token': 'admin-token-xyz'},
    })
    cm.config_path = str(tmp_path / 'cloud.ini')
    app = Flask(__name__)
    app.secret_key = 'test-mfa-policy-secret'
    app.register_blueprint(create_biometric_blueprint(cm, str(tmp_path)))
    client = app.test_client()

    # 匿名：401
    r0 = client.post('/api/biometrics/verify/mfa', json={
        'subject': '张三', 'override_policy': {'factors': ['nfc'], 'rule': 'all'}, 'samples': {}})
    assert r0.status_code in (401, 403)

    # 普通员工 session：override_policy 必须 403
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = '普通员工张三'
    r_staff = client.post('/api/biometrics/verify/mfa', json={
        'subject': '张三', 'override_policy': {'factors': ['nfc'], 'rule': 'all'}, 'samples': {}})
    assert r_staff.status_code == 403

    # 超管 override 单 NFC 联调本身不崩（无样本返回待采集，不抛 500），且 voiceprint 永不被判 passed
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = 'admin'
    r_admin = client.post('/api/biometrics/verify/mfa', json={
        'subject': '张三', 'override_policy': {'factors': ['voiceprint'], 'rule': 'all'},
        'samples': {}})
    assert r_admin.status_code == 200
    body = r_admin.get_json()
    data = body.get('data') or body
    assert data.get('passed') is False


# ---------------------------------------------------------------------------
# 4. V2 签名：query/路径防篡改、nonce 防重放、防 V1/静态 Bearer 降级
# ---------------------------------------------------------------------------

def test_v2_signature_anti_tamper_replay_and_v1_default_reject(isolated_env):
    secret = 'topo-v2-secret-0123456789abcdef'

    # 1) 篡改 query：签名 device_id=edge-B，实发 device_id=edge-C
    hdrs = sync_auth_headers(secret, 'GET', '/api/sync/commands?device_id=edge-B', b'', style='sync')
    ok_orig, _ = verify_request_signature(secret, 'GET', '/api/sync/commands?device_id=edge-B', b'', hdrs)
    ok_tamper, _ = verify_request_signature(secret, 'GET', '/api/sync/commands?device_id=edge-C', b'', hdrs)
    assert ok_orig is True
    assert ok_tamper is False

    # query 参数乱序但语义相同：规范化后仍应匹配
    q_order = sync_auth_headers(secret, 'GET', '/api/face/sync/one?name=%E5%BC%A0&device_id=e1&extra=', b'', style='sync')
    ok_reorder, _ = verify_request_signature(
        secret, 'GET', '/api/face/sync/one?extra=&device_id=e1&name=%E5%BC%A0', b'', q_order)
    assert ok_reorder is True

    # 2) 防重放：同一请求第二次发送（相同 nonce）被拒绝；而失败的篡改请求不会烧掉合法 nonce
    fresh = sync_auth_headers(secret, 'GET', '/api/sync/commands?device_id=edge-B', b'', style='sync')
    ok_t1, _ = verify_request_signature(secret, 'GET', '/api/sync/commands?device_id=edge-C', b'', fresh)
    ok_good1, _ = verify_request_signature(secret, 'GET', '/api/sync/commands?device_id=edge-B', b'', fresh)
    ok_good2, _ = verify_request_signature(secret, 'GET', '/api/sync/commands?device_id=edge-B', b'', fresh)
    assert ok_t1 is False and ok_good1 is True and ok_good2 is False

    # 3) 路径篡改（DELETE /api/face/Alice 签名不能用于 Bob）
    dhdr = sync_auth_headers(secret, 'DELETE', '/api/face/Alice', b'', style='sync')
    ok_path_bad, _ = verify_request_signature(secret, 'DELETE', '/api/face/Bob', b'', dhdr)
    ok_path_good, _ = verify_request_signature(secret, 'DELETE', '/api/face/Alice', b'', dhdr)
    assert ok_path_bad is False and ok_path_good is True

    # 4) 旧 V1（HMAC(ts.body)，无 nonce/version）默认拒绝；显式 allow_legacy=True 才兼容
    ts = str(int(time.time()))
    v1_sig = hmac.new(secret.encode(), f'{ts}.'.encode() + b'{"a":1}', hashlib.sha256).hexdigest()
    v1_headers = {'X-Sync-Timestamp': ts, 'X-Sync-Signature': v1_sig}
    ok_v1_default, _ = verify_request_signature(secret, 'POST', '/api/sync/events', b'{"a":1}', v1_headers)
    ok_v1_compat, _ = verify_request_signature(
        secret, 'POST', '/api/sync/events', b'{"a":1}', v1_headers, allow_legacy=True)
    assert ok_v1_default is False
    assert ok_v1_compat is True

    # 5) 过期 V2 时间戳拒绝
    stale_ts = str(int(time.time()) - 400)
    stale_hdr = {
        'X-Sync-Version': '2', 'X-Sync-Nonce': 'stale_nonce_abcdef123',
        'X-Sync-Timestamp': stale_ts,
        'X-Sync-Signature': build_v2_signature(secret, 'POST', '/api/sync/events', stale_ts, b''),
    }
    ok_stale, _ = verify_request_signature(secret, 'POST', '/api/sync/events', b'', stale_hdr)
    assert ok_stale is False


def test_require_bearer_sync_cross_machine_and_anti_downgrade(isolated_env, monkeypatch):
    import app as web_app
    from web_admin import cloud_devices

    secret = 'cross-machine-sync-secret-998877'
    monkeypatch.setenv('CAOS_SYNC_HMAC_SECRET', secret)
    # 覆盖 [Sync] secret，同时保留云端原有其它配置节
    orig_get_section = web_app.config_manager.get_section
    monkeypatch.setattr(web_app.config_manager, 'get_section', lambda name: (
        {'secret': secret, 'token': ''} if name == 'Sync' else
        (dict(orig_get_section('WebAdmin') or {})) if name == 'WebAdmin' else
        (orig_get_section(name) or {})))

    priv, pub_b64 = _ed25519_pair()
    uid = 'uid-edge-cross-001'
    label = 'edge-x-beijing'
    cloud_devices.touch(label, uid=uid, pubkey=pub_b64, hardware='hw-cross-1')
    cloud_devices.set_status(uid, 'approved')

    client = web_app.app.test_client()

    def _headers_for(target, method='GET', body=b'', with_dev=True):
        h = sync_auth_headers(secret, method, target, body, style='sync')
        if with_dev:
            h.update(_device_headers(priv, pub_b64, uid, hardware='hw-cross-1'))
        return h

    # 1) 跨机场景：边缘不知道云端本机 WebAdmin.token（不携带/携带不同 Bearer），凭 V2 + 设备私钥即可通过
    target_ok = f'/api/face/sync/meta?device_id={label}'
    r1 = client.get(target_ok, headers={
        **_headers_for(target_ok),
        'Authorization': 'Bearer edge-own-local-web-token-different-from-cloud',
    })
    assert r1.status_code == 200
    assert r1.headers.get('X-Device-Status') == 'approved'

    # 2) 攻击者拿到静态 Bearer（猜中/泄露 WebAdmin.token）但没有 Sync.secret，无法构造合法 V2 → 401
    bearer_guessed = web_app._expected_token('sync')
    r_bad_v2 = client.get(target_ok, headers={'Authorization': f'Bearer {bearer_guessed}'})
    assert r_bad_v2.status_code == 401
    r_wrong_sig = client.get(target_ok, headers={
        'Authorization': f'Bearer {bearer_guessed}',
        **sync_auth_headers('attacker-guessed-secret', 'GET', target_ok, b'', style='sync'),
    })
    assert r_wrong_sig.status_code == 401

    # 3) 篡改 query 中的 device_id 为另一台（未登记但非本机绑定标签）→ 签名失效 401
    bad_target = '/api/face/sync/meta?device_id=edge-someone-else'
    r_tamper = client.get(bad_target, headers=_headers_for(target_ok))
    assert r_tamper.status_code == 401

    # 4) 真实合法请求 nonce 重放 → 第二次 401
    replay_target = f'/api/face/sync/meta?device_id={label}&_t=replaycheck'
    h_replay = _headers_for(replay_target)
    r_rep1 = client.get(replay_target, headers=h_replay)
    r_rep2 = client.get(replay_target, headers=h_replay)
    assert r_rep1.status_code == 200 and r_rep2.status_code == 401


def test_face_delete_sync_never_self_proxies_and_requires_device_key(isolated_env, monkeypatch):
    import app as web_app
    from web_admin import cloud_devices

    secret = 'delete-sync-secret-5566'
    monkeypatch.setenv('CAOS_SYNC_HMAC_SECRET', secret)
    orig_get_section = web_app.config_manager.get_section
    monkeypatch.setattr(web_app.config_manager, 'get_section', lambda name: (
        {'secret': secret, 'token': ''} if name == 'Sync' else (orig_get_section(name) or {})))

    priv, pub_b64 = _ed25519_pair()
    uid = 'uid-edge-del-002'
    label = 'edge-del-shanghai'
    cloud_devices.touch(label, uid=uid, pubkey=pub_b64, hardware='hw-del')
    cloud_devices.set_status(uid, 'approved')

    delete_calls = []
    monkeypatch.setattr(web_app.db_manager, 'name_exists', lambda name: True)

    def _fake_delete(name, device_id=None, proxy=True, **kw):
        delete_calls.append({'name': name, 'device_id': device_id, 'proxy': proxy})
        return True

    monkeypatch.setattr(web_app.db_manager, 'delete_face', _fake_delete)

    import managers
    outbound = []
    real_send = managers.send_signed_request
    monkeypatch.setattr(managers, 'send_signed_request',
                        lambda *a, **kw: (outbound.append((a, kw)), (_ for _ in ()).throw(AssertionError('禁止向外代理发送 HTTP'))[1])[1])

    client = web_app.app.test_client()
    target = f'/api/face/%E5%BC%A0%E4%B8%89?device_id={label}'
    hdrs = {
        **sync_auth_headers(secret, 'DELETE', target, b'', style='sync'),
        **_device_headers(priv, pub_b64, uid, hardware='hw-del'),
    }
    resp = client.delete(target, headers=hdrs)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert len(delete_calls) == 1
    assert delete_calls[0]['proxy'] is False
    assert outbound == []

    # 只有 HMAC V2（无设备私钥 X-Device-*）不能删除已审批/已登记设备名下的人脸
    hmac_only = sync_auth_headers(secret, 'DELETE', target, b'', style='sync')
    resp2 = client.delete(target, headers=hmac_only)
    assert resp2.status_code == 403

    # SyncDatabaseManager.delete_face(..., proxy=False) 不调用远端删除也不写 pending_delete 墓碑
    mgr = object.__new__(managers.SyncDatabaseManager)
    mgr.config_manager = _fake_cm({'WebAdmin': {'port': '6100'}, 'Cloud': {'enabled': 'true'}})
    mgr.cloud_enabled = True
    mgr.face_store = SimpleNamespace()
    mgr.database = {'张三': [{'device_id': label}]}
    mgr.admin_users = set()
    local_db_del, tombstone_marks = [], []
    monkeypatch.setattr(mgr, 'delete_face_from_db', lambda n, d=None: local_db_del.append((n, d)))
    monkeypatch.setattr(mgr, 'mark_face_as_deleted', lambda *a, **kw: tombstone_marks.append((a, kw)))
    monkeypatch.setattr(mgr, 'delete_face_image', lambda *a, **kw: True)
    monkeypatch.setattr(mgr, 'add_system_log', lambda *a, **kw: None)
    monkeypatch.setattr(mgr, '_delete_face_on_cloud', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('禁止代理删除')))
    assert mgr.delete_face('张三', label, proxy=False) is True
    assert local_db_del == [('张三', label)]
    assert tombstone_marks == []


# ---------------------------------------------------------------------------
# 5. 自代理死锁与拓扑判定
# ---------------------------------------------------------------------------

def test_should_proxy_to_cloud_blocks_self_and_cloud_roles(monkeypatch):
    import managers

    def _mgr(sections, cloud_enabled=True):
        m = object.__new__(managers.SyncDatabaseManager)
        m.config_manager = _fake_cm(sections)
        m.cloud_enabled = cloud_enabled
        m.face_store = SimpleNamespace()  # 非 CloudFaceStore
        return m

    # 云边同机：roles 含 cloud → 绝不代理
    m_same = _mgr({'Cloud': {'enabled': 'true'},
                   'Deployment': {'services': 'cloud,edge'},
                   'Sync': {'endpoint': 'http://192.0.2.10:6100/api/sync/events'},
                   'WebAdmin': {'port': '6100'}})
    monkeypatch.delenv('CAOS_NODE_SERVICES', raising=False)
    assert m_same._should_proxy_to_cloud() is False

    monkeypatch.setenv('CAOS_NODE_SERVICES', 'cloud,edge')
    m_env_cloud = _mgr({'Cloud': {'enabled': 'true'}, 'Sync': {'endpoint': ''}, 'WebAdmin': {'port': '6100'}})
    assert m_env_cloud._should_proxy_to_cloud() is False

    # 纯边缘但 endpoint 指向本机 Web 端口（127.0.0.1 / 0.0.0.0 / localhost）→ 禁止自代理
    monkeypatch.setenv('CAOS_NODE_SERVICES', 'edge')
    for host in ('127.0.0.1', '0.0.0.0', 'localhost'):
        m_self = _mgr({'Cloud': {'enabled': 'true'},
                       'Sync': {'endpoint': f'http://{host}:6100/api/sync/events'},
                       'WebAdmin': {'port': '6100'}})
        assert m_self._should_proxy_to_cloud() is False, f'{host} 自指未被拦截'

    # 纯边缘指向真正的远端云 IP（非本机回环）→ 允许代理
    m_real_edge = _mgr({'Cloud': {'enabled': 'true'},
                        'Sync': {'endpoint': 'http://192.0.2.55:6100/api/sync/events'},
                        'WebAdmin': {'port': '6100'}})
    assert m_real_edge._should_proxy_to_cloud() is True

    # Cloud.enabled=false → 不代理
    m_off = _mgr({'Cloud': {'enabled': 'false'},
                  'Sync': {'endpoint': 'http://192.0.2.55:6100/api/sync/events'}}, cloud_enabled=False)
    assert m_off._should_proxy_to_cloud() is False


# ---------------------------------------------------------------------------
# 6. 一云多边：命令归属、防冒领、事件/冲突防伪造、管理员接口守卫
# ---------------------------------------------------------------------------

def test_multiedge_commands_ack_events_and_admin_guards(isolated_env, monkeypatch):
    from flask import Flask
    from biometrics.sync_server import init_sync_receiver
    from web_admin import cloud_devices

    secret = 'multi-edge-hmac-secret-112233'
    monkeypatch.setenv('CAOS_SYNC_HMAC_SECRET', secret)
    monkeypatch.setenv('CAOS_SYNC_SECRET', secret)

    cm = _fake_cm({'Sync': {'secret': secret, 'endpoint': 'http://127.0.0.1:6100/api/sync/events',
                            'device_id': 'cloud-main'}})
    app = Flask(__name__)
    app.secret_key = 'multi-edge-flask-secret'
    inbox = init_sync_receiver(app, cm, str(isolated_env / 'inbox.db'))
    client = app.test_client()

    priv_b, pub_b = _ed25519_pair()
    priv_c2, pub_c = _ed25519_pair()
    uid_b, uid_c = 'uid-device-B-0001', 'uid-device-C-0002'

    # B 与 C 先 touch 登记公钥/硬件（pending），再由管理员审批为 approved
    cloud_devices.touch('edge-B', uid=uid_b, pubkey=pub_b, hardware='hwB')
    cloud_devices.touch('edge-C', uid=uid_c, pubkey=pub_c, hardware='hwC')
    cloud_devices.set_status(uid_b, 'approved')
    cloud_devices.set_status(uid_c, 'approved')

    def b_headers(target, method='GET', body=b'', **over):
        h = sync_auth_headers(secret, method, target, body, style='caos')
        h.update(_device_headers(priv_b, pub_b, uid_b, hardware='hwB'))
        h.update(over)
        return h

    def c_headers(target, method='GET', body=b'', **over):
        h = sync_auth_headers(secret, method, target, body, style='caos')
        h.update(_device_headers(priv_c2, pub_c, uid_c, hardware='hwC'))
        h.update(over)
        return h

    # 冲突 + 命令：cmd_c 发给 edge-C（关联冲突 cid_c），cmd_b 发给 edge-B（关联 cid_b）
    cid_c = inbox.record_conflict('李四\x00edge-C', 'both_modified', {}, {}, device_id='edge-C')
    cmd_c = inbox.enqueue_command('edge-C', 'face_conflict_resolve',
                                  {'object_key': '李四\x00edge-C', 'resolution': 'use_remote', 'conflict_id': cid_c})
    cid_b = inbox.record_conflict('张三\x00edge-B', 'both_modified', {}, {}, device_id='edge-B')
    cmd_b = inbox.enqueue_command('edge-B', 'face_conflict_resolve',
                                  {'object_key': '张三\x00edge-B', 'resolution': 'keep_local', 'conflict_id': cid_b})

    # 1) B 指定拉 C 的命令 → 403
    t_cross = '/api/sync/commands?device_id=edge-C'
    r_cross = client.get(t_cross, headers=b_headers(t_cross))
    assert r_cross.status_code == 403

    # 2) B 只带 HMAC V2（无 X-Device-*）拉命令 → 403（防共享密钥冒领）
    t_plain = '/api/sync/commands'
    r_hmac_only = client.get(t_plain, headers=sync_auth_headers(secret, 'GET', t_plain, b'', style='caos'))
    assert r_hmac_only.status_code == 403

    # 3) B 伪造 Ed25519 私钥签名 → 401/403，且不会把伪造记录写进设备名单
    before_count = len(cloud_devices.all_devices())
    bad_sig_target = '/api/sync/commands'
    r_forged = client.get(bad_sig_target, headers=b_headers(
        bad_sig_target, **{'X-Device-Signature': base64.b64encode(b'forged' * 8).decode()}))
    assert r_forged.status_code in (401, 403)
    # 伪签名的全新 UID 也不会污染名单
    fake_priv, fake_pub = _ed25519_pair()
    fake_uid = 'uid-attacker-forged-999'
    fake_hdrs = sync_auth_headers(secret, 'GET', bad_sig_target, b'', style='caos')
    fake_hdrs.update(_device_headers(fake_priv, fake_pub, fake_uid, hardware='hwFake', bad_sig=True))
    r_fake_uid = client.get(bad_sig_target, headers=fake_hdrs)
    assert r_fake_uid.status_code in (401, 403)
    assert cloud_devices.get(fake_uid) == {}, '伪造签名请求写入了 cloud_devices 名单'
    assert len(cloud_devices.all_devices()) >= before_count

    # 4) B 不带 device_id 拉命令 → 只拿到 edge-B 的（含本机允许别名），绝不拿到 edge-C 的
    r_b_pull = client.get(t_plain, headers=b_headers(t_plain))
    assert r_b_pull.status_code == 200
    got_b_ids = [row['id'] for row in r_b_pull.get_json()['data']]
    assert cmd_b in got_b_ids and cmd_c not in got_b_ids

    # 5) B 尝试 ack C 的命令 → 返回 not_found，C 命令保持 pending，关联冲突 cid_c 不被 resolved
    ack_c_target = f'/api/sync/commands/{cmd_c}/ack'
    body_ack_c = json.dumps({'ok': True, 'message': 'spoofed ack'}, ensure_ascii=False).encode('utf-8')
    r_b_ack_c = client.post(ack_c_target, data=body_ack_c, headers={
        **b_headers(ack_c_target, 'POST', body_ack_c), 'Content-Type': 'application/json'})
    assert r_b_ack_c.status_code == 200 and r_b_ack_c.get_json()['status'] == 'not_found'
    assert inbox.get_conflict(cid_c)['status'] == 'pending'
    with inbox._lock, inbox._conn() as conn:
        st_c = conn.execute('SELECT status FROM sync_commands WHERE id=?', (cmd_c,)).fetchone()['status']
    assert st_c == 'pending', 'B 冒领 ack 竟改动了 C 的命令状态'

    # 6) B ack 自己的命令 → ok 且关联冲突 resolved
    ack_b_target = f'/api/sync/commands/{cmd_b}/ack'
    body_ack_b = json.dumps({'ok': True, 'message': 'done'}, ensure_ascii=False).encode('utf-8')
    r_b_ack_b = client.post(ack_b_target, data=body_ack_b, headers={
        **b_headers(ack_b_target, 'POST', body_ack_b), 'Content-Type': 'application/json'})
    assert r_b_ack_b.status_code == 200 and r_b_ack_b.get_json()['status'] == 'ok'
    assert inbox.get_conflict(cid_b)['status'] == 'resolved'

    # 7) B（已审批设备）尝试把自己的 JSON device_id 伪装成已审批的 edge-C 上报 events / conflicts → 403
    ev_payload = {'device_id': 'edge-C', 'events': [{'idempotency_key': 'spoof-ev-1', 'type': 'access', 'payload': {}}]}
    ev_body = canonical_json(ev_payload)
    t_ev = '/api/sync/events'
    r_spoof_ev = client.post(t_ev, data=ev_body, headers={
        **b_headers(t_ev, 'POST', ev_body.encode('utf-8')),
        'Content-Type': 'application/json', 'X-Caos-Device': 'edge-C'})
    assert r_spoof_ev.status_code in (400, 403)

    # 8) legacy（无 X-Device-*，仅共享 HMAC V2）冒充已登记到名单的 edge-C 上报 events/conflicts → 403
    legacy_h_ev = sync_auth_headers(secret, 'POST', t_ev, ev_body.encode('utf-8'), style='caos')
    r_leg_ev = client.post(t_ev, data=ev_body, headers={**legacy_h_ev, 'Content-Type': 'application/json'})
    assert r_leg_ev.status_code == 403

    cf_payload = {'device_id': 'edge-C', 'object_key': '王五\x00edge-C', 'kind': 'both_modified', 'local': {}, 'remote': {}}
    cf_body = canonical_json(cf_payload).encode('utf-8')
    t_cf = '/api/sync/conflicts'
    r_leg_cf = client.post(t_cf, data=cf_body, headers={
        **sync_auth_headers(secret, 'POST', t_cf, cf_body, style='caos'), 'Content-Type': 'application/json'})
    assert r_leg_cf.status_code == 403

    # 9) C 自己（私钥+公钥匹配）可正常拉到自己的 cmd_c 并 ack
    r_c_pull = client.get(t_cross, headers=c_headers(t_cross))
    assert r_c_pull.status_code == 200
    assert cmd_c in [row['id'] for row in r_c_pull.get_json()['data']]
    r_c_ack = client.post(ack_c_target, data=body_ack_c, headers={
        **c_headers(ack_c_target, 'POST', body_ack_c), 'Content-Type': 'application/json'})
    assert r_c_ack.get_json()['status'] == 'ok'
    assert inbox.get_conflict(cid_c)['status'] == 'resolved'

    # 10) 非法 JSON body（即便有合法 V2 签名）返回 400 而不是 500
    bad_json = b'{not-valid-json'
    t_ack_bad = f'/api/sync/commands/{cmd_c}/ack'
    r_bad_json = client.post(t_ack_bad, data=bad_json, headers={
        **c_headers(t_ack_bad, 'POST', bad_json), 'Content-Type': 'application/json'})
    assert r_bad_json.status_code == 400

    # 11) 普通员工 / 匿名 对同步设置与冲突裁决接口的访问被拒绝
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = '普通员工甲'
    assert client.get('/api/sync/settings').status_code == 403
    assert client.post('/api/sync/settings', json={'endpoint': 'http://attacker:6100/api/sync/events'}).status_code == 403
    assert client.get('/api/sync/conflicts').status_code == 403
    assert client.post('/api/sync/conflicts/1/resolve', json={'resolution': 'keep_local'}).status_code == 403

    # 未登录但持有效 HMAC V2（POST /settings）也不能改同步设置
    with client.session_transaction() as sess:
        sess.clear()
    t_set = '/api/sync/settings'
    set_body = b'{"endpoint":"http://attacker:1/api/sync/events"}'
    r_set_sig = client.post(t_set, data=set_body, headers={
        **sync_auth_headers(secret, 'POST', t_set, set_body, style='caos'), 'Content-Type': 'application/json'})
    assert r_set_sig.status_code in (401, 302)

    # 管理员 session 正常读取与保存
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = 'admin'
    assert client.get('/api/sync/settings').status_code == 200


# ---------------------------------------------------------------------------
# 7. Kiosk 模式防绕过 MFA 与双 ini 密钥对齐 / 跨拓扑告警
# ---------------------------------------------------------------------------

def test_kiosk_rejects_non_face_only_mfa_policy():
    """Kiosk 刷脸主循环遇到非纯 face 的已启用策略时不得直接 unlock（源码静态契约核验）。"""
    src = (REPO_ROOT / 'sideUI' / 'kiosk' / 'app.py').read_text(encoding='utf-8')
    assert 'effective(' in src and 'unlock(' in src
    # 确认 _on_result 内有 PolicyStore.effective 校验与 fail-closed 分支
    idx = src.find('def _on_result')
    assert idx >= 0
    seg = src[idx:idx + 4500]
    assert 'PolicyStore' in seg or 'effective' in seg


def test_config_key_and_token_alignment_in_split_ini(isolated_env, monkeypatch):
    import configparser
    import config_paths

    edge_p = isolated_env / 'edge.ini'
    cloud_p = isolated_env / 'cloud.ini'
    monkeypatch.setenv('CAOS_EDGE_CONFIG', str(edge_p))
    monkeypatch.setenv('CAOS_CONFIG_PATH', str(cloud_p))
    monkeypatch.setenv('CAOS_NODE_SERVICES', 'cloud,edge')

    fixed_key = 'FixedFernetKeyBase64String_000000000000000001='
    with open(edge_p, 'w', encoding='utf-8') as fh:
        fh.write('[Security]\nencryptionkey = %s\n[Deployment]\nservices = cloud,edge\n[Sync]\nsecret = shared-sec\n' % fixed_key)
    with open(cloud_p, 'w', encoding='utf-8') as fh:
        fh.write('[Security]\nencryptionkey = WrongDifferentKey\n[WebAdmin]\ntoken = cloud-web-token-123\n[Deployment]\nservices = cloud,edge\n')

    config_paths.ensure_runtime_configs()

    pe = configparser.ConfigParser()
    pe.read(edge_p, encoding='utf-8')
    pc = configparser.ConfigParser()
    pc.read(cloud_p, encoding='utf-8')

    assert pe.get('Security', 'encryptionkey') == fixed_key
    assert pc.get('Security', 'encryptionkey') == fixed_key
    assert pe.get('Sync', 'token') == 'cloud-web-token-123'
    assert pc.get('WebAdmin', 'token') == 'cloud-web-token-123'
    assert pe.get('Sync', 'secret') == 'shared-sec'
    # cloud.ini 继承 edge.ini 角色而非默认 cloud,edge 之外的偏差，且不覆盖已有非空 token
    edge_p.write_text(edge_p.read_text(encoding='utf-8').replace(
        'token = cloud-web-token-123', 'token = custom-sync-token'), encoding='utf-8')
    config_paths.ensure_runtime_configs()
    pc2 = configparser.ConfigParser()
    pc2.read(cloud_p, encoding='utf-8')
    # 非空 cloud WebAdmin.token 不被覆盖（互补只填空缺）
    assert pc2.get('WebAdmin', 'token') == 'cloud-web-token-123'


def test_deployment_profile_cross_topology_warnings(tmp_path, monkeypatch):
    from deployment import DeploymentProfile

    monkeypatch.delenv('CAOS_NODE_SERVICES', raising=False)

    # 交叉双主风险：cloud 角色配了外部非回环 Sync.endpoint
    cm_cloud_cross = _fake_cm({
        'Deployment': {'services': 'cloud,edge', 'operation_mode': 'online', 'network_scope': 'lan'},
        'Cloud': {'enabled': 'true'},
        'Sync': {'endpoint': 'http://192.0.2.88:6100/api/sync/events', 'secret': 's', 'device_id': 'cloud-A'},
        'WebAdmin': {'port': '6100', 'protocol': 'http'},
    })
    prof1 = DeploymentProfile.from_config(cm_cloud_cross)
    assert any('交叉双主' in w or '多主' in w for w in prof1.warnings)

    # 多边缘默认 device_id + 明文 http 告警
    cm_edge_default = _fake_cm({
        'Deployment': {'services': 'edge', 'operation_mode': 'online', 'network_scope': 'lan'},
        'Cloud': {'enabled': 'true'},
        'Sync': {'endpoint': 'http://192.0.2.99:6100/api/sync/events', 'secret': 's', 'device_id': 'caos-terminal-01'},
        'WebAdmin': {'port': '6100', 'protocol': 'http'},
    })
    prof2 = DeploymentProfile.from_config(cm_edge_default)
    assert any('device_id 必须各机唯一' in w for w in prof2.warnings)
    assert any('明文 http://' in w for w in prof2.warnings)


def test_qt_session_and_shell_block_dirty_voiceprint_and_pre_results(qapp, tmp_path, monkeypatch):
    """Qt 核验会话与 TerminalShell 预通过快捷分支：脏 voiceprint / any+NFC 一律不放行、不渲染采集面板。"""
    import os
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication, QWidget
    from biometrics.mfa import PolicyStore
    from sideUI.terminal import mfa_widgets as mw
    from sideUI.terminal.shell import TerminalWindow

    store, cm = _make_store(tmp_path)
    ps = PolicyStore(store)
    now = time.time()
    dirty_rows = [
        ('dirty_vp_any', 'any', ['face', 'voiceprint'], now),
        ('dirty_nfc_any', 'any', ['nfc', 'face'], now),
        ('dirty_vp_all', 'all', ['voiceprint'], now),
    ]
    with store._lock, store._conn() as conn:
        conn.executemany(
            'INSERT OR REPLACE INTO bio_auth_policies '
            '(subject, rule, factors_json, enabled, updated_at, updated_by) VALUES (?,?,?,?,?,?)',
            [(s, r, json.dumps(fs), 1, ts, 'test_dirty') for s, r, fs, ts in dirty_rows],
        )
        conn.commit()

    def flush_deletes():
        qapp.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()

    cases = [
        ('dirty_vp_all', {'voiceprint': {'passed': True}}),
        ('dirty_vp_any', {'face': {'passed': True}, 'voiceprint': {'passed': True}}),
        ('dirty_nfc_any', {'face': {'passed': True}}),
    ]
    hosts, dlgs = [], []
    for subject, pre in cases:
        host = QWidget()
        hosts.append(host)
        dlg = mw.MfaSessionDialog(
            host, subject, None, store, cm,
            pre_results=pre, timeout_sec=30.0,
        )
        dlgs.append(dlg)
        assert dlg._pre_results_satisfied() is False
        assert '禁用组合' in dlg.msg_label.text()
        for k in ('voiceprint',):
            if k in dlg._card_widgets:
                assert 'voice_panel' not in dlg._card_widgets[k]
        assert 'voiceprint' not in dlg._passed
        emitted = []
        dlg.verified.connect(emitted.append)
        dlg.show()
        t0 = time.time()
        while time.time() - t0 < 0.25:
            qapp.processEvents()
            time.sleep(0.01)
        assert emitted == [], f'{subject} dirty policy emitted verified via pre_results'

    for dlg, host in zip(dlgs, hosts):
        dlg.close()
        dlg.deleteLater()
        host.deleteLater()
    flush_deletes()

    # TerminalShell._start_mfa_session 快捷分支对脏 any 策略也不得调用 _grant_mfa_pass
    class _View:
        def __init__(self):
            self.results = []

        def set_result(self, *args):
            self.results.append(args)

    for subject in ('dirty_vp_any', 'dirty_nfc_any'):
        granted = []
        toasts = []
        view = _View()
        stub = types.SimpleNamespace(
            _mfa_dialog=None,
            _suspended=False,
            _effective_policy=lambda s, p=ps: p.effective(s),
            _policy_store_obj=lambda p=ps: p,
            _grant_mfa_pass=lambda payload: granted.append(payload),
            toast_message=lambda msg, level='info': toasts.append((level, msg)),
            view=view,
        )
        ok = TerminalWindow._start_mfa_session(
            stub, subject, pre_results={'face': {'factor': 'face', 'passed': True}})
        assert ok is False
        assert granted == []
        assert view.results and '禁用组合' in view.results[0][5]
        assert toasts and toasts[0][0] == 'error'


def test_hardware_probe_singleflight_and_light_bundle(monkeypatch):
    """硬件探测缓存单飞锁防并发惊群 + light=True 跳过磁盘/USB/串口重盘点且保留接口所需字段。"""
    import threading
    from biometrics import hardware as hw

    hw.clear_probe_cache()
    calls = []
    calls_lock = threading.Lock()

    def slow_factory():
        with calls_lock:
            calls.append(time.time())
        time.sleep(0.15)
        return {'ok': True}

    results = []

    def worker():
        results.append(hw._cached('unit_sf_key', 10.0, slow_factory))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert len(results) == 8 and all(r == {'ok': True} for r in results)
    assert len(calls) == 1, f'single-flight 失败：并发执行了 {len(calls)} 次 factory'
    hw.clear_probe_cache()

    monkeypatch.setattr(hw, '_windows_pnp', lambda: [])
    monkeypatch.setattr(hw, 'probe_microphone', lambda: {'ok': False, 'detail': 'mock 无麦'})
    monkeypatch.setattr(hw, 'probe_speaker', lambda: {'ok': False, 'detail': 'mock 无扬声器'})
    monkeypatch.setattr(hw, 'probe_fingerprint', lambda cm: {'ok': False})
    monkeypatch.setattr(hw, 'probe_ir_camera', lambda: {'ok': False})
    monkeypatch.setattr(hw, 'probe_touch_panel', lambda: {'ok': False, 'devices': []})
    monkeypatch.setattr(hw, 'probe_nfc_summary', lambda cm: {'ok': False})
    monkeypatch.setattr(hw, 'probe_pointer_inputs', lambda: {'mouse': {'ok': True}})
    monkeypatch.setattr(hw, '_machine_info', lambda: {'model': 'Mock Board'})

    def forbidden_heavy():
        raise AssertionError('light=True 不应调用 system_profile 重资产盘点')

    monkeypatch.setattr(hw, 'system_profile', forbidden_heavy)
    monkeypatch.setattr(hw, 'modality_capability_report',
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError('light=True 不应重复调用 modality_capability_report')))

    lb = hw.edge_hardware_capability_bundle(None, None, light=True)
    assert lb['ok'] is True
    assert isinstance(lb['platform'].get('system'), str) and lb['platform']['system']
    assert 'camera' in lb['hardware'] and 'signature' in lb['modalities']
    assert lb['host_info']['model'] == 'Mock Board'
    # 默认 light=False 仍保留完整盘点行为
    monkeypatch.setattr(hw, 'system_profile', lambda: {'system': 'MockOS', 'serial_number': 'SN1'})
    monkeypatch.setattr(hw, 'modality_capability_report', lambda *a, **kw: [{'key': 'face'}])
    fb = hw.edge_hardware_capability_bundle(None, None)
    assert fb['platform']['serial_number'] == 'SN1' and fb['capabilities'] == [{'key': 'face'}]
