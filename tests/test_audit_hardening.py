"""2026-12-28 全栈安全与资源审计回归测试。

每条用例对应一项已在代码中定位、可复现的具体缺陷；不访问外部网络、不触碰真实库。
"""

from __future__ import annotations

import io
import json
import logging
import os
import pickle
import socket
import sqlite3
import struct
import sys
import threading
import time
import types
import zipfile
from pathlib import Path
from unittest import mock

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
WEB_ADMIN_DIR = REPO_ROOT / 'web_admin'
if str(WEB_ADMIN_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_ADMIN_DIR))


# ---------------------------------------------------------------------------
# 配置管理：显式参数必须优先于环境变量
# ---------------------------------------------------------------------------

def test_config_manager_explicit_path_beats_env(monkeypatch, tmp_path):
    from managers import ConfigManager

    env_ini = tmp_path / 'env_cloud.ini'
    env_ini.write_text('[WebAdmin]\nhost = from-env\nport = 1111\n', encoding='utf-8')
    explicit_ini = tmp_path / 'explicit.ini'
    explicit_ini.write_text('[WebAdmin]\nhost = explicit-host\nport = 2222\n', encoding='utf-8')

    monkeypatch.setenv('CAOS_CONFIG_PATH', str(env_ini))
    cm = ConfigManager(str(explicit_ini))
    assert Path(cm.config_path) == explicit_ini
    assert cm.get_web_admin_config()['host'] == 'explicit-host'

    cm_default = ConfigManager()
    assert cm_default.get_web_admin_config()['host'] == 'from-env'


# ---------------------------------------------------------------------------
# 5 个生物特征/同步存储：_conn() 上下文退出必须真正 close 连接
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('kind', ['bio', 'capture', 'consent', 'outbox', 'inbox'])
def test_biometric_stores_conn_context_closes_handles(kind, tmp_path):
    from cryptography.fernet import Fernet
    from biometrics.store import BioTemplateStore, TemplateCipher
    from biometrics.capture_store import CaptureRepository
    cipher = TemplateCipher(Fernet.generate_key())
    from biometrics.consent import ConsentRepository
    from biometrics.sync import SyncOutbox
    from biometrics.sync_server import SyncInbox

    db_path = tmp_path / f'{kind}.db'
    if kind == 'bio':
        store = BioTemplateStore(str(db_path), cipher=cipher)
    elif kind == 'capture':
        store = CaptureRepository(str(db_path), cipher=cipher)
    elif kind == 'consent':
        store = ConsentRepository(str(db_path))
    elif kind == 'outbox':
        store = SyncOutbox(str(db_path))
    else:
        store = SyncInbox(str(db_path))

    with store._conn() as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS audit_probe (id INTEGER PRIMARY KEY, v TEXT)')
        conn.execute("INSERT INTO audit_probe (v) VALUES ('commit-me')")
    # conn 变量仍在局部作用域内：若 _conn 真关闭了句柄，任何操作都会抛 ProgrammingError
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute('SELECT 1')

    with pytest.raises(RuntimeError):
        with store._conn() as c2:
            c2.execute("INSERT INTO audit_probe (v) VALUES ('rollback-me')")
            raise RuntimeError('force rollback')
    with pytest.raises(sqlite3.ProgrammingError):
        c2.execute('SELECT 1')

    # 验证 commit / rollback 语义未变，同时 Windows 下文件句柄已释放可直接删除
    con = sqlite3.connect(str(db_path))
    rows = con.execute('SELECT v FROM audit_probe').fetchall()
    con.close()
    assert [r[0] for r in rows] == ['commit-me']

    store._lock.acquire()
    try:
        os.remove(str(db_path))
    finally:
        store._lock.release()
    assert not db_path.exists()


# ---------------------------------------------------------------------------
# 反序列化安全：阻断 pickle RCE，同时保持 numpy 模板数据兼容
# ---------------------------------------------------------------------------

def test_safe_pickle_blocks_rce_and_loads_numpy(tmp_path):
    from safe_serialization import safe_pickle_load, safe_pickle_loads

    marker = tmp_path / 'pwned_marker.txt'
    payload_expr = f"__import__('pathlib').Path({str(marker)!r}).write_text('pwned')"

    class EvilEval:
        def __reduce__(self):
            return (eval, (payload_expr,))

    class EvilSystem:
        def __reduce__(self):
            import os as _os
            return (_os.system, (f"echo bad > \"{marker}\"",))

    for cls in (EvilEval, EvilSystem):
        payload = pickle.dumps(cls())
        with pytest.raises(pickle.UnpicklingError):
            safe_pickle_loads(payload)
        assert not marker.exists(), '恶意 pickle 触发了代码执行！'

    rng = np.random.RandomState(7)
    vec = rng.randn(256).astype(np.float32)
    obj = {
        'alice': {
            'embedding': vec,
            'quality': np.float32(0.88),
            'groups': 'all',
            'meta': {'tags': ['face', 'v2'], 'count': 3, 'flag': True},
            'raw': b'\x00\x01\x02',
        }
    }
    roundtrip = safe_pickle_loads(pickle.dumps(obj))
    assert np.allclose(roundtrip['alice']['embedding'], vec)
    assert roundtrip['alice']['groups'] == 'all'
    assert roundtrip['alice']['meta'] == obj['alice']['meta']
    assert roundtrip['alice']['raw'] == b'\x00\x01\x02'

    pkl_file = tmp_path / 'legacy.pkl'
    pkl_file.write_bytes(pickle.dumps(obj))
    with open(pkl_file, 'rb') as f:
        loaded = safe_pickle_load(f)
    assert np.allclose(loaded['alice']['embedding'], vec)


# ---------------------------------------------------------------------------
# 插件/模板压缩包：防解压炸弹、符号链接、条目数/字节上限，接口干净 4xx
# ---------------------------------------------------------------------------

def _make_zip(entries: list[tuple[str, bytes]], symlink_names: tuple[str, ...] = ()) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            if name in symlink_names:
                info = zipfile.ZipInfo(name)
                info.external_attr = (0o120777 << 16)  # symlink mode
                zf.writestr(info, data)
            else:
                zf.writestr(name, data)
    return buf.getvalue()


def test_archive_rejects_bombs_symlinks_and_limits(monkeypatch):
    from biometrics.plugins import archive

    # 合法压缩包照常解压
    good = _make_zip([('pkg/plugin.toml', b'name="demo"\n'), ('pkg/engine.py', b'x = 1\n')])
    tmp, root = archive.safe_extract_zip(good, 'plugin.toml')
    try:
        assert (root / 'plugin.toml').exists()
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    # 1) 高压缩比炸弹：压缩后只有几十字节，解压后 200KB；限制总解压字节 10KB 时必须拒绝
    bomb = _make_zip([('plugin.toml', b'name="bomb"'), ('big.txt', b'A' * 200_000)])
    monkeypatch.setattr(archive, 'MAX_TOTAL_BYTES', 10_000, raising=False)
    leaked_tmp = None
    try:
        with pytest.raises(ValueError):
            tmp2, _ = archive.safe_extract_zip(bomb, 'plugin.toml')
            leaked_tmp = tmp2
    finally:
        if leaked_tmp is not None:
            import shutil
            shutil.rmtree(leaked_tmp, ignore_errors=True)

    # 2) 条目数上限
    monkeypatch.setattr(archive, 'MAX_ENTRIES', 2, raising=False)
    too_many = _make_zip([('plugin.toml', b'1'), ('a.txt', b'2'), ('b.txt', b'3')])
    leaked_tmp = None
    try:
        with pytest.raises(ValueError):
            tmp3, _ = archive.safe_extract_zip(too_many, 'plugin.toml')
            leaked_tmp = tmp3
    finally:
        if leaked_tmp is not None:
            import shutil
            shutil.rmtree(leaked_tmp, ignore_errors=True)

    # 3) 符号链接拒绝（恢复条目数限制）
    monkeypatch.setattr(archive, 'MAX_ENTRIES', 1000, raising=False)
    link_zip = _make_zip(
        [('plugin.toml', b'1'), ('link.py', b'/etc/passwd')], symlink_names=('link.py',))
    leaked_tmp = None
    try:
        with pytest.raises(ValueError):
            tmp4, _ = archive.safe_extract_zip(link_zip, 'plugin.toml')
            leaked_tmp = tmp4
    finally:
        if leaked_tmp is not None:
            import shutil
            shutil.rmtree(leaked_tmp, ignore_errors=True)

    # 4) 压缩包原始字节上限
    monkeypatch.setattr(archive, 'MAX_ARCHIVE_BYTES', 32, raising=False)
    with pytest.raises(ValueError):
        archive.safe_extract_zip(good, 'plugin.toml')

    # 5) 路径越界拒绝后不残留 caos_plugin_upload_* 临时目录
    temp_root = Path(tempfile.gettempdir())
    before = set(temp_root.glob('caos_plugin_upload_*'))
    traversal = _make_zip([('plugin.toml', b'1'), ('../escape.txt', b'x')])
    with pytest.raises(ValueError):
        archive.safe_extract_zip(traversal, 'plugin.toml')
    after = set(temp_root.glob('caos_plugin_upload_*'))
    assert after - before == set()


import tempfile  # noqa: E402


# ---------------------------------------------------------------------------
# Web 端点鉴权、CSRF、CORS、会话空闲超时、登录限流与 HMAC 配对
# ---------------------------------------------------------------------------

@pytest.fixture(scope='module')
def web_app_module():
    import app as web_app  # noqa: PLC0415
    return web_app


@pytest.fixture(autouse=True)
def _clean_login_state():
    yield
    for mod_name in ('app',):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, '_LOGIN_ATTEMPTS'):
            mod._LOGIN_ATTEMPTS.clear()
        if mod is not None and hasattr(mod, '_LOOPBACK_FAIL_TS'):
            mod._LOOPBACK_FAIL_TS.clear()


def _login_session(client, user='admin'):
    with client.session_transaction() as s:
        s['logged_in'] = True
        s['user'] = user
        s['last_active'] = time.time()
        s.permanent = True


def test_unauthenticated_face_image_sync_now_and_sync_stats_blocked(web_app_module, monkeypatch):
    web_app = web_app_module
    anon = web_app.app.test_client()

    # 1) /face_image/<name> 匿名不可读（允许 401/302，不允许直接返回 200/404 资源响应）
    r_img = anon.get('/face_image/nonexistent_user_xyz', follow_redirects=False)
    assert r_img.status_code in (302, 401), f'匿名读取人脸原图未被拦截: {r_img.status_code}'

    # 登录后的浏览器会话仍可正常访问（资源不存在返回 404，但不能被踢回登录）
    auth_client = web_app.app.test_client()
    _login_session(auth_client)
    r_img_ok = auth_client.get('/face_image/nonexistent_user_xyz', follow_redirects=False)
    assert r_img_ok.status_code not in (302, 401)

    # 2) /api/sync_now 匿名触发同步被拒绝且无禁止副作用
    calls = []
    monkeypatch.setattr(web_app.db_manager, 'sync_data_now',
                        lambda *a, **kw: calls.append(1) or True)
    r_sync = anon.post('/api/sync_now', follow_redirects=False)
    assert r_sync.status_code in (302, 401)
    assert calls == [], '未登录请求触发了真实同步副作用！'

    # 3) /api/sync/stats 匿名不可读，登录后可读
    r_stats_anon = anon.get('/api/sync/stats', follow_redirects=False)
    assert r_stats_anon.status_code in (401, 302), f'匿名读取同步统计未被拦截: {r_stats_anon.status_code}'
    r_stats_auth = auth_client.get('/api/sync/stats', follow_redirects=False)
    assert r_stats_auth.status_code == 200


def test_csrf_blocks_cross_site_cookie_post_but_allows_bearer_and_same_site(web_app_module, monkeypatch):
    web_app = web_app_module
    calls = []
    monkeypatch.setattr(web_app.db_manager, 'sync_data_now',
                        lambda *a, **kw: calls.append(1) or True)
    # 模拟已配置 WebAdmin token 供 Bearer 桥接
    orig_get_web = web_app.config_manager.get_web_admin_config
    monkeypatch.setattr(web_app.config_manager, 'get_web_admin_config',
                        lambda: dict(orig_get_web() or {}, token='csrf-test-token-123'))

    client = web_app.app.test_client()
    _login_session(client)

    # 跨站伪造 POST（携带受害者 Cookie，Sec-Fetch-Site: cross-site + 外部 Origin）→ 403 且不执行副作用
    r_cross = client.post(
        '/api/sync_now',
        headers={'Origin': 'https://evil.example.com', 'Sec-Fetch-Site': 'cross-site'},
        follow_redirects=False,
    )
    assert r_cross.status_code == 403, f'跨站 Cookie POST 未被拦截: {r_cross.status_code}'
    assert calls == []

    # Origin 与 Host 不一致但未带 Sec-Fetch-Site 同样拒绝
    r_origin_mismatch = client.post(
        '/api/sync_now', headers={'Origin': 'https://evil.example.com'}, follow_redirects=False)
    assert r_origin_mismatch.status_code == 403
    assert calls == []

    # 同源 POST 正常放行
    host = web_app.app.test_client  # 默认 test_client Host 为 localhost
    r_same = client.post(
        '/api/sync_now', headers={'Origin': 'http://localhost'}, follow_redirects=False)
    assert r_same.status_code == 200, f'同源 POST 被误伤: {r_same.status_code} {r_same.data[:100]}'
    assert len(calls) == 1

    # 带有效 Bearer token 的 API 客户端跨域请求不依赖 Cookie 环境凭证，不受 CSRF 拦截
    fresh = web_app.app.test_client()
    r_bearer = fresh.post(
        '/api/sync_now',
        headers={'Authorization': 'Bearer csrf-test-token-123',
                 'Origin': 'https://evil.example.com'},
        follow_redirects=False,
    )
    assert r_bearer.status_code == 200
    assert len(calls) == 2


def test_cors_policy_no_reflective_credentials_and_headers_merged(web_app_module, monkeypatch):
    web_app = web_app_module
    orig_section = web_app.config_manager.get_section
    cors_value = {'v': '*'}
    monkeypatch.setattr(web_app.config_manager, 'get_section',
                        lambda name: (dict(orig_section(name) or {}, cors_origins=cors_value['v'])
                                      if name == 'WebAdmin' else orig_section(name)))

    client = web_app.app.test_client()
    r_star = client.get('/api/health', headers={'Origin': 'https://evil.example.com'})
    acao = r_star.headers.get('Access-Control-Allow-Origin')
    acac = r_star.headers.get('Access-Control-Allow-Credentials')
    assert acao in (None, '*'), f'通配 CORS 反射了任意 Origin: {acao}'
    assert acac != 'true', '通配 CORS 开启了 Allow-Credentials'

    cors_value['v'] = 'https://admin.example.com'
    r_allowed = client.get(
        '/api/biometrics/modalities', headers={'Origin': 'https://admin.example.com'})
    assert r_allowed.headers.get('Access-Control-Allow-Origin') == 'https://admin.example.com'
    assert r_allowed.headers.get('Access-Control-Allow-Credentials') == 'true'
    allow_headers = r_allowed.headers.get('Access-Control-Allow-Headers', '')
    assert 'X-Auth-Token' in allow_headers and 'X-Sync-Signature' in allow_headers, (
        f'合并后 Allow-Headers 丢失自定义头: {allow_headers}')

    r_disallowed = client.get('/api/health', headers={'Origin': 'https://other.example.com'})
    assert r_disallowed.headers.get('Access-Control-Allow-Origin') != 'https://other.example.com'

    # 基础安全响应头
    assert r_star.headers.get('X-Content-Type-Options') == 'nosniff'
    has_frame_protection = (
        r_star.headers.get('X-Frame-Options') is not None
        or 'frame-ancestors' in (r_star.headers.get('Content-Security-Policy') or '')
    )
    assert has_frame_protection, '缺少点击劫持防护响应头'


def test_biometric_and_mobile_api_session_idle_timeout(web_app_module, monkeypatch):
    web_app = web_app_module
    monkeypatch.setattr(web_app.config_manager, 'get_session_timeout', lambda: 1)
    client = web_app.app.test_client()
    with client.session_transaction() as s:
        s['logged_in'] = True
        s['user'] = 'admin'
        s['last_active'] = time.time() - 3600  # 1 小时未活动，远超 1 分钟超时
    resp = client.get('/api/biometrics/modalities')
    assert resp.status_code == 401, f'超时会话在生物特征 API 上仍可访问: {resp.status_code}'
    with client.session_transaction() as s:
        assert not s.get('logged_in'), '超时后 session.logged_in 未被清除'


def test_login_rate_limit_covers_all_modalities_isolates_clients_and_bounded(web_app_module, monkeypatch):
    web_app = web_app_module
    web_app._LOGIN_ATTEMPTS.clear()
    monkeypatch.setattr(web_app.db_manager, 'add_admin_log', lambda *a, **kw: True)
    ok_state = {'ok': False}
    monkeypatch.setattr(web_app, 'verify_password',
                        lambda pw, h, s: ok_state['ok'] and pw == 'good-pass')

    # 1) 回环 IP（经 TCP HTTPS 代理所有请求来源都是 127.0.0.1）攻击者不能把其他客户端一起封死
    victim = web_app.app.test_client()
    attacker = web_app.app.test_client()

    monkeypatch.setattr(
        web_app, 'verify_signature_login',
        lambda *a, **kw: types.SimpleNamespace(passed=False, subject='', score=0.1))
    for _ in range(5):
        attacker.post('/login', data={'login_type': 'signature', 'strokes': '[[[0,0,1]]]'},
                      environ_base={'REMOTE_ADDR': '127.0.0.1'})

    # 攻击者自己的桶应已被限流
    ok_state['ok'] = True
    attacker.post('/login', data={'login_type': 'password', 'password': 'good-pass'},
                  environ_base={'REMOTE_ADDR': '127.0.0.1'})
    with attacker.session_transaction() as s:
        assert not s.get('logged_in'), '声纹/签名连续失败未计入登录限流'

    # 另一个正常浏览器（同处 127.0.0.1 回环代理后）不应被攻击者连带封禁
    victim.post('/login', data={'login_type': 'password', 'password': 'good-pass'},
                environ_base={'REMOTE_ADDR': '127.0.0.1'})
    with victim.session_transaction() as s:
        assert s.get('logged_in') is True, '回环来源单客户端触发限流连带封禁了其他正常用户'

    # 丢弃 Cookie 暴力换桶的回环脚本仍受全局回环速率上限约束
    sprayer = web_app.app.test_client()
    ok_state['ok'] = True
    blocked_sprayer = False
    for _ in range(60):
        sprayer.delete_cookie('session')
        resp = sprayer.post('/login', data={'login_type': 'password', 'password': 'bad'},
                            environ_base={'REMOTE_ADDR': '127.0.0.1'}, follow_redirects=False)
        if resp.status_code == 429:
            blocked_sprayer = True
            break
    assert blocked_sprayer, '丢弃 Cookie 的回环密码喷洒未被全局限速拦截（应返回 429）'

    # 2) _LOGIN_ATTEMPTS 有容量上限与过期清理
    web_app._LOGIN_ATTEMPTS.clear()
    monkeypatch.setattr(web_app, '_LOGIN_ATTEMPTS_MAX', 200, raising=False)
    for i in range(350):
        web_app._record_failed_login(f'10.0.0.{i}')
    assert len(web_app._LOGIN_ATTEMPTS) <= 220, (
        f'_LOGIN_ATTEMPTS 无上限增长: {len(web_app._LOGIN_ATTEMPTS)}')
    web_app._LOGIN_ATTEMPTS.clear()


def test_hmac_secret_key_alignment_and_wire_signature(monkeypatch):
    import managers
    from edge_auth import sync_secret

    class FakeCM:
        def get_section(self, name):
            if name == 'Sync':
                return {'secret': 'paired-secret-xyz', 'token': 'sync-bearer-1'}
            if name == 'Security':
                return {'sync_token': 'sync-bearer-1'}
            return {}

        def get_web_admin_config(self):
            return {'token': 'web-tok'}

    cm = FakeCM()
    assert managers._sync_hmac(cm) == 'paired-secret-xyz'
    assert sync_secret(cm) == 'paired-secret-xyz', 'edge_auth.sync_secret 未与客户端对齐 Sync.secret'

    import app as web_app
    orig_section = web_app.config_manager.get_section
    monkeypatch.setattr(web_app.config_manager, 'get_section',
                        lambda name: (FakeCM().get_section(name) or orig_section(name)))
    assert web_app._sync_hmac_secret() == 'paired-secret-xyz', '服务端 _sync_hmac_secret 未读取 Sync.secret'
    assert web_app._expected_token('sync') == 'sync-bearer-1'

    # 服务端 _valid_sync_signature 行为：无签名拒绝、过期时间戳拒绝、合法 V2 签名通过
    from biometrics.sync import build_v2_signature, sync_auth_headers
    body = b'{"hello":"world"}'
    ts = str(int(time.time()))
    with web_app.app.test_request_context(
            '/api/face/sync/push', method='POST', data=body,
            headers={'Content-Type': 'application/json',
                     **sync_auth_headers('paired-secret-xyz', 'POST', '/api/face/sync/push', body)}):
        assert web_app._valid_sync_signature() is True
    # 篡改 body 或缺签名必须拒绝
    with web_app.app.test_request_context(
            '/api/face/sync/push', method='POST', data=b'{"hello":"evil"}',
            headers={'Content-Type': 'application/json',
                     **sync_auth_headers('paired-secret-xyz', 'POST', '/api/face/sync/push', body)}):
        assert web_app._valid_sync_signature() is False
    stale_ts = str(int(time.time()) - 3600)
    stale_headers = {
        'X-Sync-Version': '2',
        'X-Sync-Nonce': 'stale_nonce_123456',
        'X-Sync-Timestamp': stale_ts,
        'X-Sync-Signature': build_v2_signature('paired-secret-xyz', 'POST',
                                               '/api/face/sync/push', stale_ts, body),
    }
    with web_app.app.test_request_context(
            '/api/face/sync/push', method='POST', data=body,
            headers={'Content-Type': 'application/json', **stale_headers}):
        assert web_app._valid_sync_signature() is False, '过期时间戳签名仍通过'
    with web_app.app.test_request_context(
            '/api/face/sync/push', method='POST', data=body, headers={'Content-Type': 'application/json'}):
        assert web_app._valid_sync_signature() is False, '未带签名的请求在配置密钥后仍通过验签'


def test_managers_no_bare_requests_verbs():
    """managers.py 内所有云同步 HTTP 请求统一走签名通道，杜绝裸 requests 调用绕过 HMAC。"""
    import ast

    src = (REPO_ROOT / 'managers.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    bare = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            val = node.func.value
            if isinstance(val, ast.Name) and val.id == 'requests' and node.func.attr in (
                    'get', 'post', 'delete', 'put', 'patch'):
                bare.append(node.lineno)
    assert bare == [], f'managers.py 存在未走签名封装的裸 requests 调用行: {bare}'


# ---------------------------------------------------------------------------
# SQLite records 库：WAL、同步索引、日志处理器降噪与异常连接关闭
# ---------------------------------------------------------------------------

def test_records_db_wal_indexes_and_log_handler_hardening(tmp_path, monkeypatch):
    from managers import DatabaseManagerBase, DatabaseLogHandler

    dbm = DatabaseManagerBase(
        database_path=str(tmp_path / 'faces.pkl'),
        sqlite_path=str(tmp_path / 'records.db'),
    )
    try:
        conn = sqlite3.connect(str(tmp_path / 'records.db'))
        jm = conn.execute('PRAGMA journal_mode').fetchone()[0]
        assert str(jm).lower() == 'wal', f'records.db 未开启 WAL: {jm}'
        indexes = {r[1] for r in conn.execute(
            "PRAGMA index_list('system_logs')").fetchall()}
        assert indexes, 'system_logs 未建立任何同步/时间索引'
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM system_logs WHERE sync_status='pending' "
            "ORDER BY id ASC LIMIT 500").fetchall()
        plan_text = ' '.join(str(r) for r in plan)
        assert 'INDEX' in plan_text.upper(), f'同步 pending 查询未走索引: {plan_text}'
        conn.close()

        # 日志处理器降噪：过滤 werkzeug/urllib3 的 INFO 噪声，但保留 WARNING/ERROR
        calls = []
        fake_db = types.SimpleNamespace(
            add_system_log=lambda **kw: calls.append(kw) or True)
        handler = DatabaseLogHandler(fake_db)
        rec_info = logging.LogRecord('werkzeug', logging.INFO, __file__, 1, 'GET /static/a.js 200', (), None)
        rec_warn = logging.LogRecord('werkzeug', logging.WARNING, __file__, 1, 'slow request', (), None)
        handler.emit(rec_info)
        handler.emit(rec_warn)
        assert len(calls) == 1 and calls[0]['level'] == 'WARNING', (
            f'日志处理器未过滤 werkzeug INFO 噪声: {len(calls)}')
    finally:
        # 关闭线程池，确保临时目录可以干净删除
        if hasattr(dbm, '_write_executor'):
            dbm._write_executor.shutdown(wait=False)


def test_add_system_log_and_admin_log_close_conn_on_error_and_do_not_recurse(tmp_path, monkeypatch):
    import managers

    # 不创建真实 DatabaseManager（避免启动额外线程），直接绑定未绑定方法测试连接生命周期
    obj = types.SimpleNamespace(
        sqlite_path=str(tmp_path / 'err.db'),
        device_id='dev-test',
        config_manager=types.SimpleNamespace(get_sync_interval=lambda: 60),
        sync_data_now=lambda: True,
    )
    sqlite3.connect(obj.sqlite_path).close()

    real_connect = sqlite3.connect
    made_conns = []

    class TrackingConn:
        def __init__(self, real):
            self._real = real
            self.closed = False

        def cursor(self):
            cur = self._real.cursor()
            # 对 INSERT 抛异常模拟写库失败
            class FailCursor:
                def execute(self, *a, **kw):
                    if str(a[0]).lstrip().upper().startswith('INSERT'):
                        raise sqlite3.OperationalError('database is locked')
                    return cur.execute(*a, **kw)
            return FailCursor()

        def commit(self):
            return self._real.commit()

        def close(self):
            self.closed = True
            self._real.close()

    def fake_connect(*a, **kw):
        tc = TrackingConn(real_connect(*a, **kw))
        made_conns.append(tc)
        return tc

    monkeypatch.setattr(managers.sqlite3, 'connect', fake_connect)
    # 若实现内部调用 logger.error 触发数据库日志处理器，全局处理器会再次进入写库造成递归；
    # 用计数器监控 managers.logger.error 调用频次并验证测试返回
    err_calls = []
    monkeypatch.setattr(managers, 'logger', types.SimpleNamespace(
        error=lambda *a, **kw: err_calls.append(1),
        warning=lambda *a, **kw: None,
        info=lambda *a, **kw: None,
    ))

    assert managers.DatabaseManagerBase.add_system_log(obj, 'INFO', 'hello') is False
    assert managers.DatabaseManagerBase.add_admin_log(
        obj, 'admin', 'act', 't', 'd', 'low') is False
    assert made_conns, '未触发任何 sqlite 连接'
    assert all(c.closed for c in made_conns), 'add_system_log/add_admin_log 异常路径未关闭连接'
    # 写系统日志失败不应再回灌 logger（否则写库故障时日志本身又进库自激）
    assert err_calls == [], f'日志写库失败又调用 logger 形成反馈回路（{len(err_calls)} 次）'


# ---------------------------------------------------------------------------
# 边缘侧：IPC 报文上限、继电器并发/过期定时器安全、快照落盘与主题样式复杂度
# ---------------------------------------------------------------------------

def test_ipc_rejects_invalid_or_oversized_content_length_and_cleans_token(tmp_path, monkeypatch):
    from sideUI.terminal import ipc as ipc_mod

    live_dir = tmp_path / 'live'
    monkeypatch.setattr(ipc_mod, 'LIVE_DIR', live_dir)
    monkeypatch.setattr(ipc_mod, 'IPC_PATH', live_dir / 'ipc.json')

    server = ipc_mod.CameraIpcServer(lambda payload: {'ok': True, 'echo': payload})
    port = server.start()
    try:
        assert (live_dir / 'ipc.json').exists()

        def raw_post(content_length: int, body: bytes = b'') -> bytes:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(3.0)
            s.connect(('127.0.0.1', port))
            req = (
                f"POST /camera/apply HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                f"X-Caos-Ipc: {server.token}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {content_length}\r\nConnection: close\r\n\r\n"
            ).encode('utf-8') + body
            s.sendall(req)
            # 半关闭写端：若服务端试图 read(length) 读到 EOF，也会立刻返回而不会卡死测试
            s.shutdown(socket.SHUT_WR)
            chunks = []
            try:
                while True:
                    data = s.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
            except socket.timeout:
                pass
            finally:
                s.close()
            return b''.join(chunks)

        resp_neg = raw_post(-1)
        assert b' 400 ' in resp_neg.split(b'\r\n', 1)[0] or b' 413 ' in resp_neg.split(b'\r\n', 1)[0], (
            f'负数 Content-Length 未被拒绝: {resp_neg[:80]!r}')

        # 声明 2MB 但只发送极小合法 JSON 体：必须在读取前直接按超限拒绝 413
        resp_big = raw_post(2 * 1024 * 1024, b'{}')
        assert b' 413 ' in resp_big.split(b'\r\n', 1)[0], (
            f'超大 Content-Length 未返回 413: {resp_big[:80]!r}')

        # 正常 POST 不受影响
        ok_body = b'{"a": 1}'
        resp_ok = raw_post(len(ok_body), ok_body)
        assert b' 200 ' in resp_ok.split(b'\r\n', 1)[0] and b'"a": 1' in resp_ok
    finally:
        server.stop()
    assert not (live_dir / 'ipc.json').exists(), 'IPC 停止后 ipc.json 未清理'


def test_serial_relay_timer_generation_and_atomic_scheduling(monkeypatch):
    from hardware import controllers as hw

    class FakeTimer:
        instances = []

        def __init__(self, seconds, function, args=(), kwargs=None):
            self.seconds = seconds
            self.function = function
            self.args = args
            self.kwargs = kwargs or {}
            self.cancelled = False
            self.daemon = True
            self.started = False
            FakeTimer.instances.append(self)

        def cancel(self):
            self.cancelled = True

        def start(self):
            self.started = True

        def is_alive(self):
            return self.started and not self.cancelled

        def fire(self):
            self.function(*self.args, **self.kwargs)

    FakeTimer.instances.clear()
    monkeypatch.setattr(hw.threading, 'Timer', FakeTimer)

    relay = hw.SerialRelay('COM_FAKE', 'A0 01', 'A0 02')
    sent = []
    monkeypatch.setattr(relay, '_send', lambda cmd: sent.append(cmd))

    # 1) 连续两次调度必须先取消旧定时器
    relay.open()
    relay._schedule_close(5.0)
    t_old = FakeTimer.instances[-1]
    relay._schedule_close(10.0)
    assert t_old.cancelled is True, '_schedule_close 覆盖旧定时器时未先 cancel 旧定时器'

    # 2) 旧的已触发回调即使晚到（cancel 无法阻止已启动回调）也不能把新一轮开门提前落锁
    FakeTimer.instances.clear()
    relay2 = hw.SerialRelay('COM_FAKE', 'A0 01', 'A0 02')
    sent2 = []
    monkeypatch.setattr(relay2, '_send', lambda cmd: sent2.append(cmd))
    relay2.pulse(1.0)
    t1 = FakeTimer.instances[-1]
    relay2.pulse(10.0)
    t2 = FakeTimer.instances[-1]
    sent2.clear()

    # 模拟 t1 在 cancel 前已进入调度队列、现在才执行回调
    t1.fire()
    assert relay2.state is True, '过期自动落锁回调把新一轮刚打开的门提前关闭了！'
    assert relay2.close_command not in sent2

    # 当前生效的 t2 到期则正常落锁
    t2.fire()
    assert relay2.state is False, '当前生效的自动落锁定时器未能正常关门'
    assert relay2.close_command in sent2


def test_simulated_relay_stale_timer_does_not_close_new_session(monkeypatch):
    from hardware import controllers as hw

    timers = []

    class FakeTimer:
        def __init__(self, seconds, function, args=(), kwargs=None):
            self.function, self.args, self.kwargs = function, args, kwargs or {}
            self.cancelled = False
            timers.append(self)

        def cancel(self):
            self.cancelled = True

        def start(self):
            pass

        def fire(self):
            self.function(*self.args, **self.kwargs)

    monkeypatch.setattr(hw.threading, 'Timer', FakeTimer)
    relay = hw.SimulatedRelay()
    relay.pulse(0.1)
    t1 = timers[-1]
    relay.pulse(5.0)
    t1.fire()  # 旧定时器晚到回调
    assert relay.state is True, 'SimulatedRelay 旧定时器回调关闭了新一轮会话'
    relay.close()


def test_livesnapshot_never_resurrects_real_frame_after_demo_and_throttles_meta(monkeypatch, tmp_path):
    from sideUI.terminal import livefeed

    monkeypatch.setattr(livefeed, 'LIVE_DIR', tmp_path)
    monkeypatch.setattr(livefeed, 'SHOT_PATH', tmp_path / 'active.jpg')
    monkeypatch.setattr(livefeed, 'META_PATH', tmp_path / 'active.json')

    import cv2
    real_imencode = cv2.imencode
    started = threading.Event()
    release = threading.Event()
    encode_count = [0]
    lock = threading.Lock()

    def blocking_imencode(ext, img, params=None):
        with lock:
            encode_count[0] += 1
            first = encode_count[0] == 1
        if first:
            started.set()
            release.wait(timeout=3.0)
        return real_imencode(ext, img, params or [])

    monkeypatch.setattr(cv2, 'imencode', blocking_imencode)

    snap = livefeed.LiveSnapshot(interval=0.0, width=160)
    frame = np.full((120, 160, 3), 127, dtype=np.uint8)
    pub_thread = threading.Thread(target=lambda: snap.publish(frame), daemon=True)
    pub_thread.start()
    assert started.wait(timeout=2.0), 'publish 未进入图像编码'

    mode_thread = threading.Thread(target=lambda: snap.set_mode('demo'), daemon=True)
    mode_thread.start()
    mode_thread.join(timeout=1.0)
    release.set()
    pub_thread.join(timeout=3.0)
    if hasattr(snap, 'flush'):
        snap.flush(timeout=2.0)
    time.sleep(0.1)

    assert not (tmp_path / 'active.jpg').exists(), (
        '切换到演示模式后，在途真实摄像头帧被重新写回了 active.jpg（隐私泄漏）')

    # 元数据写盘节流：interval 很小连续发布多帧时，active.json 不应每帧都重写
    monkeypatch.setattr(cv2, 'imencode', real_imencode)
    snap2 = livefeed.LiveSnapshot(interval=0.02, width=160)
    snap2._write_meta_count = 0
    orig_write_meta = snap2._write_meta

    def counting_meta(now, width=0):
        snap2._write_meta_count += 1
        return orig_write_meta(now, width)

    snap2._write_meta = counting_meta
    for _ in range(10):
        snap2.publish(frame)
        time.sleep(0.04)
    if hasattr(snap2, 'flush'):
        snap2.flush(timeout=2.0)
    time.sleep(0.05)
    assert snap2._write_meta_count <= 3, (
        f'低帧率快照元数据未节流，{snap2._write_meta_count} 次 JSON 落盘（目标 ≤3）')
    if hasattr(snap2, 'close'):
        snap2.close()
    if hasattr(snap, 'close'):
        snap.close()


def test_terminal_theme_dedupes_global_stylesheet_and_syncs_instances():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PySide6.QtWidgets import QApplication

    qapp = QApplication.instance() or QApplication([])
    from sideUI.terminal.tokens import TerminalTheme, qss_for, terminal_qss, THEME_MANAGER
    from ui_kit.theme import THEMES

    other_key = next(k for k in THEMES if k != 'obsidian')
    orig_qss = qapp.styleSheet()
    orig_set = QApplication.setStyleSheet
    calls = []

    def counting_set(self, qss):
        calls.append(qss)
        return orig_set(self, qss)

    t1 = t2 = t3 = None
    try:
        with mock.patch.object(QApplication, 'setStyleSheet', counting_set):
            t1 = TerminalTheme(qapp)
            t2 = TerminalTheme(qapp)
            t3 = TerminalTheme(qapp)
            t1.apply('obsidian')
            assert qapp.styleSheet() == qss_for(THEMES['obsidian']) + terminal_qss(THEMES['obsidian'])

            calls.clear()
            t2.apply('obsidian')
            t3.apply('obsidian')
            t1.apply('obsidian')
            assert calls == [], f'重复应用已生效主题仍触发 {len(calls)} 次全局 setStyleSheet'

            calls.clear()
            t1.apply(other_key)
            assert len(calls) <= 2, (
                f'3 个窗口共存时一次主题切换触发 {len(calls)} 次 setStyleSheet（期望 ≤2）')
            assert t1.key == other_key and t2.key == other_key and t3.key == other_key
            expected = qss_for(THEMES[other_key]) + terminal_qss(THEMES[other_key])
            assert qapp.styleSheet() == expected
    finally:
        THEME_MANAGER._current = THEMES['obsidian']
        orig_set(qapp, orig_qss)


def test_terminal_preview_does_not_probe_cloud_network():
    from sideUI.terminal.shell import TerminalWindow

    probed = []

    class FakeCloudClient:
        def __init__(self, config):
            pass

        def enabled(self):
            return True

        def probe(self, timeout=3):
            probed.append(timeout)
            return 'danger', 'should not be called in preview'

    fake_self = types.SimpleNamespace(
        preview=True,
        _shutting_down=False,
        config=types.SimpleNamespace(),
        cloudProbe=types.SimpleNamespace(emit=lambda *a, **kw: None),
    )
    with mock.patch('sideUI.cloud_sync.CloudSyncClient', FakeCloudClient):
        TerminalWindow._probe_cloud(fake_self)
        time.sleep(0.1)
    assert probed == [], 'preview=True 终端预览模式仍然发起了真实云端网络探测'


# ---------------------------------------------------------------------------
# 前端资源与 XSS 防护静态契约
# ---------------------------------------------------------------------------

def test_logo_png_shrunk_for_112px_display():
    from PIL import Image

    p = REPO_ROOT / 'web_admin' / 'static' / 'logo.png'
    with Image.open(p) as im:
        w, h = im.size
    size_kb = p.stat().st_size / 1024
    assert w <= 512 and h <= 512, f'logo.png 尺寸过大（112px 展示位用了 {w}×{h}）'
    assert size_kb < 200, f'logo.png 体积过大: {size_kb:.1f} KB'


def _template_with_page_scripts(template_name: str) -> str:
    """模板 HTML 拼接其引用的 pages/*.js 外置脚本（严格 CSP 外置后，页面有效代码 = HTML + 外置页脚本）。"""
    import re as _re
    tdir = REPO_ROOT / 'web_admin' / 'templates'
    html = (tdir / template_name).read_text(encoding='utf-8')
    parts = [html]
    for m in _re.finditer(r"filename=['\"](js/pages/[^'\"]+)['\"]", html):
        js_path = REPO_ROOT / 'web_admin' / 'static' / m.group(1)
        parts.append(js_path.read_text(encoding='utf-8'))
    return '\n'.join(parts)


def test_features_detail_modal_escapes_user_controlled_fields():
    html = _template_with_page_scripts('features.html')
    assert 'escHtml(SPEC_MAP[m.modality]' in html or 'escHtml(String(SPEC_MAP' in html
    assert 'escHtml(deviceText)' in html
    assert 'escHtml((row.devices' in html
    assert '${row.groups ===' not in html, 'row.groups 仍未经 escHtml 直接拼入 innerHTML（存储型 XSS）'
    assert 'escHtml(keys)' in html


def test_devices_camera_polling_is_serial_not_setinterval():
    html = _template_with_page_scripts('devices.html')
    poll_section = html[html.index('function onCameraPick'):html.index('function applyCamera')]
    assert 'setInterval' not in poll_section, '摄像头预览仍用 setInterval 无并发控制叠加请求'
    assert 'document.hidden' in poll_section, '后台标签页未暂停/降频摄像头轮询'
    assert 'onload' in poll_section and 'onerror' in poll_section


def test_plugin_upload_rejects_bad_and_oversized_archives_cleanly(web_app_module, monkeypatch):
    from biometrics.plugins import archive as arch

    temp_root = Path(tempfile.gettempdir())
    before_dirs = set(temp_root.glob('caos_plugin_upload_*'))

    client = web_app_module.app.test_client()
    _login_session(client)

    # 1) 损坏 zip（非 ZIP 字节）→ 400 而非 500，无临时目录残留
    r_bad = client.post(
        '/api/biometrics/plugins/install',
        data={'plugin': (io.BytesIO(b'this is not a zip archive'), 'bad.zip')},
        content_type='multipart/form-data',
    )
    assert r_bad.status_code == 400, f'损坏插件包返回了 {r_bad.status_code} 而非 400: {r_bad.data[:120]}'
    after_bad = set(temp_root.glob('caos_plugin_upload_*'))
    assert after_bad - before_dirs == set(), '接口失败路径残留了解压临时目录'

    # 2) 超过原始大小上限 → 413
    monkeypatch.setattr(arch, 'MAX_ARCHIVE_BYTES', 64)
    big_buf = io.BytesIO(b'PK' + b'x' * 500)
    r_big = client.post(
        '/api/biometrics/plugins/install',
        data={'plugin': (big_buf, 'big.zip')},
        content_type='multipart/form-data',
    )
    assert r_big.status_code == 413, f'超限上传包返回了 {r_big.status_code} 而非 413'


def test_edge_auth_authorized_aligns_sync_secret_hmac(monkeypatch, web_app_module):
    from edge_auth import authorized

    class FakeCM:
        def get_section(self, name):
            if name == 'Sync':
                return {'secret': 'edge-pair-secret'}
            return {}
        def get_web_admin_config(self):
            return {'token': 'web-tok'}

    from biometrics.sync import sync_auth_headers

    body = b'{"camera":1}'
    v2_headers = sync_auth_headers('edge-pair-secret', 'POST', '/api/edge/cameras/apply', body)
    with web_app_module.app.test_request_context(
            '/api/edge/cameras/apply', method='POST', data=body,
            headers=v2_headers):
        from flask import request
        assert authorized(FakeCM(), request) is True
    with web_app_module.app.test_request_context(
            '/api/edge/cameras/apply', method='POST', data=body,
            headers={'Authorization': 'Bearer web-tok'}):
        from flask import request
        # 已配置同步密钥时，不能只凭 Bearer token 绕过 HMAC 调用边缘控制接口
        assert authorized(FakeCM(), request) is False


def test_sync_data_drains_multiple_bounded_batches(tmp_path, web_app_module):
    import sqlite3
    import managers as m_mod

    mgr = m_mod.SyncDatabaseManager(
        database_path=str(tmp_path / 'faces.pkl'),
        sqlite_path=str(tmp_path / 'records.db'),
    )
    if getattr(mgr, 'sync_running', False):
        mgr.sync_running = False
    if getattr(mgr, 'sync_thread', None) is not None:
        mgr.sync_thread.join(timeout=2)

    class FakeCursor:
        def __init__(self, conn):
            self.conn = conn
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def execute(self, sql, params=None):
            if sql.strip().upper().startswith('INSERT INTO SYSTEM_LOGS'):
                self.conn.cur_syslog_inserts += 1
        def fetchone(self):
            return None

    class FakeMysql:
        def __init__(self):
            self.cur_syslog_inserts = 0
            self.syslog_batch_sizes = []
        def cursor(self, *a, **kw):
            return FakeCursor(self)
        def commit(self):
            if self.cur_syslog_inserts:
                self.syslog_batch_sizes.append(self.cur_syslog_inserts)
                self.cur_syslog_inserts = 0
        def rollback(self):
            pass
        def close(self):
            pass

    class CmWrap:
        def __init__(self, inner, max_b):
            self._inner = inner
            self._max_b = max_b
        def __getattr__(self, name):
            return getattr(self._inner, name)
        def get_section(self, sec):
            if sec == 'Sync':
                return {'batch_size': 500, 'max_batches_per_run': self._max_b}
            return self._inner.get_section(sec)
        def get_web_admin_config(self):
            return {'host': ''}

    def seed(n):
        c = sqlite3.connect(mgr.sqlite_path)
        try:
            for _ in range(n):
                c.execute(
                    "INSERT INTO system_logs (level, message, timestamp, module, device_id, sync_status) VALUES ('INFO', 'batch-test', '2026-12-28 12:00:00', 'audit', 'dev', 'pending')"
                )
            c.commit()
        finally:
            c.close()

    def pending_count():
        c = sqlite3.connect(mgr.sqlite_path)
        try:
            return c.execute("SELECT COUNT(*) FROM system_logs WHERE sync_status='pending'").fetchone()[0]
        finally:
            c.close()

    c = sqlite3.connect(mgr.sqlite_path)
    c.execute('DELETE FROM system_logs')
    c.commit()
    c.close()

    mysql = FakeMysql()
    mgr.get_mysql_connection = lambda: mysql
    orig_cm = mgr.config_manager
    mgr.config_manager = CmWrap(orig_cm, max_b=20)

    seed(1200)
    mgr.sync_data()
    assert mysql.syslog_batch_sizes == [500, 500, 200], mysql.syslog_batch_sizes
    assert pending_count() == 0

    mysql2 = FakeMysql()
    mgr.get_mysql_connection = lambda: mysql2
    mgr.config_manager = CmWrap(orig_cm, max_b=1)
    seed(1200)
    mgr.sync_data()
    assert mysql2.syslog_batch_sizes == [500], mysql2.syslog_batch_sizes
    assert pending_count() == 700
