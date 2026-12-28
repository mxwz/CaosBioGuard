"""2026-12-28 第三轮复审（复查 v0.10.15-dev 整改 + 深审 v0.10.16-dev 新代码）回归测试。

覆盖：
- v0.10.16-dev HTTPS 桥接新缺陷：Expect 100-continue 死等/误把 100 当最终响应、chunked 裸透传丢
  XFF/token、CL+TE 双长度头请求走私风险、代理令牌文件并发覆盖竞态。
- 同步诚实性与退避：/api/sync_now 假成功、sync_data 并发重叠、init_mysql_db 绕过退避与 MySQL 连接泄漏、
  MySQL 失败日志自喂养堆积、维护线程 initial_delay 语义反置。
- 资源与安全：SQLite 热点方法异常路径连接泄漏、ConfigManager 非原子覆盖写 config.ini 损坏风险、
  legacy MD5 登录不升级 PBKDF2、全局请求体上限缺失、TrustedProxyMiddleware 懒加载/令牌缓存分支覆盖。
- 边缘端：EventStore 无保留上限、_stop_camera_worker 属性缺失打断清理。
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt_mod
import importlib.util
import json
import os
import sqlite3
import ssl
import sys
import time
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT), str(REPO_ROOT / 'web_admin')):
    if _p not in sys.path:
        sys.path.insert(0, _p)


@pytest.fixture(autouse=True)
def _clean_web_login_state():
    yield
    for mod_name in ('app',):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            if hasattr(mod, '_LOGIN_ATTEMPTS'):
                mod._LOGIN_ATTEMPTS.clear()
            if hasattr(mod, '_LOOPBACK_FAIL_TS'):
                mod._LOOPBACK_FAIL_TS.clear()
    try:
        from sideUI.kiosk.data import EventStore  # noqa: F401
    except Exception:
        pass


def _load_proxy_mod():
    spec = importlib.util.spec_from_file_location('caos_https_proxy_reaudit', REPO_ROOT / 'deploy' / 'https_proxy.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_mgr(tmp_path, sync_interval=30):
    from managers import ConfigManager, SyncDatabaseManager

    ini = tmp_path / 'test_cloud.ini'
    ini.write_text(
        f'[General]\nMode = Test\nStartMode = Sync\nSyncInterval = {sync_interval}\n'
        '[WebAdmin]\nhost =\nport = 6100\n',
        encoding='utf-8',
    )
    cm = ConfigManager(str(ini))
    mgr = SyncDatabaseManager(
        database_path=str(tmp_path / 'faces.pkl'),
        sqlite_path=str(tmp_path / 'records.db'),
    )
    mgr.config_manager = cm
    return mgr


def _sql_count(path, table):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    finally:
        conn.close()


def _make_self_signed_cert(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, '127.0.0.1')])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(dt_mod.datetime.now(dt_mod.timezone.utc) - dt_mod.timedelta(minutes=1))
        .not_valid_after(dt_mod.datetime.now(dt_mod.timezone.utc) + dt_mod.timedelta(hours=1))
        .sign(key, hashes.SHA256())
    )
    key_path = tmp_path / 'key.pem'
    cert_path = tmp_path / 'cert.pem'
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    ))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(cert_path), str(key_path)


async def _read_http_response(reader):
    raw_head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), timeout=10)
    lines = raw_head[:-4].decode('iso-8859-1').split('\r\n')
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        if ':' in line:
            k, v = line.split(':', 1)
            headers[k.strip().lower()] = v.strip()
    body = b''
    if 'content-length' in headers:
        body = await asyncio.wait_for(reader.readexactly(int(headers['content-length'])), timeout=10)
    elif 'chunked' in headers.get('transfer-encoding', '').lower():
        chunks = []
        while True:
            n = int((await reader.readline()).strip().split(b';')[0], 16)
            if n == 0:
                while True:
                    trailer = await reader.readline()
                    if trailer in (b'\r\n', b'\n', b''):
                        break
                break
            chunks.append(await reader.readexactly(n))
            await reader.readline()
        body = b''.join(chunks)
    return status, headers, body


# ---------------------------------------------------------------------------
# 1. 手动同步假成功 + 并发互斥 + 失败日志不自喂养
# ---------------------------------------------------------------------------

def test_sync_now_and_api_sync_now_report_real_outcome(tmp_path, monkeypatch):
    import app as web_app

    mgr = _make_mgr(tmp_path)
    # 未启用云端 MySQL 时手动同步不得谎报成功
    monkeypatch.setattr(mgr, '_mysql_should_connect', lambda: False)
    assert mgr.sync_data_now() is False, '未启用 MySQL 时 sync_data_now 谎报成功'
    msg = getattr(mgr, '_last_sync_message', '')
    assert msg and ('MySQL' in msg or '云端' in msg)

    # 内部抛错也应返回 False
    def _boom():
        raise RuntimeError('simulated network explode')

    monkeypatch.setattr(mgr, '_mysql_should_connect', lambda: True)
    monkeypatch.setattr(mgr, 'sync_data', _boom)
    assert mgr.sync_data_now() is False

    # Web API 层：sync_data_now 为 False 时返回 JSON success=False 和可读原因，HTTP 仍 200
    fake_db = types.SimpleNamespace(
        sync_data_now=lambda: False,
        _last_sync_message='无法连接云端 MySQL（处于断网或未就绪退避期）',
    )
    monkeypatch.setattr(web_app, 'db_manager', fake_db)
    client = web_app.app.test_client()
    with client.session_transaction() as s:
        s['logged_in'] = True
        s['user'] = 'admin'
        s['last_active'] = time.time()
    r = client.post('/api/sync_now')
    assert r.status_code == 200
    data = r.get_json()
    assert data['success'] is False, f'API 假成功: {data}'
    assert 'MySQL' in data['message']

    fake_db.sync_data_now = lambda: True
    fake_db._last_sync_message = '同步成功'
    r2 = client.post('/api/sync_now')
    assert r2.status_code == 200 and r2.get_json()['success'] is True


def test_sync_data_mutex_blocks_overlap_and_skips_failed_reconnect_logs(tmp_path, monkeypatch):
    import logging
    import managers as m_mod

    mgr = _make_mgr(tmp_path)
    assert hasattr(mgr, '_sync_lock'), 'sync_data 缺少互斥锁 _sync_lock'
    # 手动占用锁模拟另一线程正在同步，本次应立即返回 False 而不并发执行
    mgr._sync_lock.acquire()
    try:
        t0 = time.perf_counter()
        ok = mgr.sync_data()
        assert ok is False and (time.perf_counter() - t0) < 0.5
    finally:
        mgr._sync_lock.release()

    # 挂一个真实 DatabaseLogHandler 到 managers.logger，验证 MySQL 连接失败日志不进库自喂养
    from managers import DatabaseLogHandler
    h = DatabaseLogHandler(mgr)
    m_mod.logger.addHandler(h)
    old_level = m_mod.logger.level
    m_mod.logger.setLevel(logging.ERROR)
    try:
        before = _sql_count(mgr.sqlite_path, 'system_logs')
        monkeypatch.setattr(mgr, '_mysql_should_connect', lambda: True)
        monkeypatch.setattr(mgr.config_manager, 'get_network_mode', lambda: 'Online')
        monkeypatch.setattr(mgr, '_mysql_schema_ready', True)
        monkeypatch.setattr(mgr, '_mysql_backoff_until', 0.0)

        def _fail_connect(*a, **kw):
            raise m_mod.pymysql.err.OperationalError(2003, "Can't connect to MySQL server (simulated)")

        monkeypatch.setattr(m_mod.pymysql, 'connect', _fail_connect)
        assert mgr.get_mysql_connection() is None
        assert mgr.sync_data_now() is False
        after = _sql_count(mgr.sqlite_path, 'system_logs')
        assert after == before, f'MySQL 不可达重连错误写进 system_logs 造成自喂养积压（+{after - before} 行）'
    finally:
        m_mod.logger.removeHandler(h)
        m_mod.logger.setLevel(old_level)


def test_mysql_init_respects_backoff_and_closes_mysql_conn_on_ddl_error(tmp_path, monkeypatch):
    import managers as m_mod

    mgr = _make_mgr(tmp_path)
    monkeypatch.setattr(mgr, '_mysql_should_connect', lambda: True)
    monkeypatch.setattr(mgr.config_manager, 'get_network_mode', lambda: 'Online')

    made = []

    class FakeCursor:
        def __init__(self, outer):
            self.outer = outer

        def execute(self, sql, *a):
            s = str(sql).lstrip().upper()
            if s.startswith('CREATE DATABASE'):
                raise m_mod.pymysql.err.OperationalError(1044, 'Access denied for user to database (simulated)')
            return 1

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class FakeMysql:
        def __init__(self):
            self.closed = False
            self.rolled_back = False

        def cursor(self):
            return FakeCursor(self)

        def commit(self):
            pass

        def rollback(self):
            self.rolled_back = True

        def close(self):
            self.closed = True

    # A) init_mysql_db 的 server 级连接在 CREATE DATABASE 失败时必须关闭，且失败后进入退避
    def _connect_factory(*a, **kw):
        c = FakeMysql()
        made.append((dict(kw), c))
        return c

    monkeypatch.setattr(m_mod.pymysql, 'connect', _connect_factory)
    mgr._mysql_schema_ready = False
    mgr._mysql_initializing = False
    mgr._mysql_backoff_until = 0.0
    mgr._mysql_probe_interval = 15

    got = mgr.get_mysql_connection()
    assert got is None
    assert made and all(c.closed for _kw, c in made), 'init_mysql_db 失败路径泄漏了 pymysql 连接（未 close）'

    calls_after_first = len(made)
    mgr._mysql_backoff_until = time.time() + 15
    # 退避期内连续再调 3 次 get_mysql_connection，不能再触发任何新 pymysql.connect 或 init_mysql_db
    for _ in range(3):
        assert mgr.get_mysql_connection() is None
    assert len(made) == calls_after_first, (
        f'退避期被 init_mysql_db 绕过：退避内又发起了 {len(made) - calls_after_first} 次 MySQL TCP 连接'
    )


# ---------------------------------------------------------------------------
# 2. initial_delay 语义 + ConfigManager 原子写 + SQLite 连接 finally close
# ---------------------------------------------------------------------------

def test_maintenance_initial_delay_not_added_to_interval(tmp_path):
    mgr = _make_mgr(tmp_path)
    c = sqlite3.connect(mgr.sqlite_path)
    c.execute("INSERT INTO system_logs (level, message, module, sync_status) VALUES ('INFO', 'n', 'werkzeug', 'pending')")
    c.commit()
    c.close()
    assert mgr.start_log_maintenance_service(run_immediately=False, initial_delay=0.05) is True
    try:
        deadline = time.time() + 2.5
        while time.time() < deadline and _sql_count(mgr.sqlite_path, 'system_logs') > 0:
            time.sleep(0.03)
        assert _sql_count(mgr.sqlite_path, 'system_logs') == 0, (
            'run_immediately=False 时首次清理被推迟了 initial_delay + interval（interval 默认 6 小时），应在 initial_delay 后执行'
        )
    finally:
        mgr.stop_log_maintenance_service()


def test_config_manager_atomic_write_keeps_original_on_error(tmp_path, monkeypatch):
    from managers import ConfigManager

    ini = tmp_path / 'atomic_test.ini'
    cm = ConfigManager(str(ini))
    before = Path(cm.config_path).read_bytes()

    real_write = cm.config.write

    def _failing_write(f, *a, **kw):
        f.write('[General]\nCorrupted = yes\n')
        raise RuntimeError('simulated power loss mid write')

    monkeypatch.setattr(cm.config, 'write', _failing_write)
    with pytest.raises(RuntimeError):
        cm.set_sync_interval(45)
    assert Path(cm.config_path).read_bytes() == before, '非原子写导致原 config.ini 被半写入覆盖/截断'

    leftovers = list(Path(cm.config_path).parent.glob('*.tmp'))
    assert not leftovers, f'写失败后残留临时文件: {leftovers}'

    monkeypatch.setattr(cm.config, 'write', real_write)
    cm.set_sync_interval(45)
    assert cm.get_sync_interval() == 45


def test_hot_sqlite_methods_close_conn_on_sql_error(tmp_path, monkeypatch):
    import managers as m_mod

    db_path = tmp_path / 'hot.db'
    real_conn = sqlite3.connect(str(db_path))
    real_conn.execute('CREATE TABLE attendance_records (user_name TEXT, status TEXT, timestamp TEXT, device_id TEXT, sync_status TEXT, remarks TEXT)')
    real_conn.execute('CREATE TABLE access_records (user_name TEXT, direction TEXT, status TEXT, timestamp TEXT, device_id TEXT, sync_status TEXT, remarks TEXT)')
    real_conn.execute('CREATE TABLE device_info (device_id TEXT PRIMARY KEY, machine_code TEXT, uid TEXT, last_seen TEXT, ip_address TEXT, registered_at TEXT)')
    real_conn.execute('CREATE TABLE faces (user_name TEXT, embedding BLOB, groups TEXT, list_type TEXT, metadata TEXT, device_id TEXT, sync_status TEXT, updated_at TEXT)')
    real_conn.commit()
    real_conn.close()

    made = []

    class FailOnInsertCursor:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, *a, **kw):
            if str(sql).lstrip().upper().startswith(('INSERT', 'SELECT')):
                raise sqlite3.OperationalError('database is locked (simulated)')
            return self._cur.execute(sql, *a, **kw)

        def fetchall(self):
            return self._cur.fetchall()

    class TrackingConn:
        def __init__(self, real):
            self._real = real
            self.closed = False

        def cursor(self):
            return FailOnInsertCursor(self._real.cursor())

        def execute(self, sql, *a, **kw):
            raise sqlite3.OperationalError('database is locked (simulated)')

        def commit(self):
            self._real.commit()

        def close(self):
            self.closed = True
            self._real.close()

    real_connect = sqlite3.connect

    def fake_connect(*a, **kw):
        tc = TrackingConn(real_connect(a[0] if a else kw.get('database', db_path)))
        made.append(tc)
        return tc

    monkeypatch.setattr(m_mod.sqlite3, 'connect', fake_connect)
    obj = types.SimpleNamespace(
        sqlite_path=str(db_path),
        device_id='dev-x',
        config_manager=types.SimpleNamespace(get_sync_interval=lambda: 60),
        sync_data_now=lambda: True,
        _local_identity_ids=lambda: set(),
    )
    m_mod.DatabaseManagerBase.add_attendance_record(obj, 'u', 'Normal')
    m_mod.DatabaseManagerBase.add_access_record(obj, 'u', 'In', 'Allowed')
    m_mod.DatabaseManagerBase.register_device(obj, 'dev-edge')
    m_mod.DatabaseManagerBase._get_local_devices(obj)
    assert made and all(c.closed for c in made), 'SQLite 写/读异常路径未关闭连接（句柄泄漏）'


# ---------------------------------------------------------------------------
# 3. HTTPS 桥接：Expect 100-continue / 上游 interim 1xx / chunked / CL+TE / 令牌并发 / 上限
# ---------------------------------------------------------------------------

class _FakeUpstream:
    """模拟真实 WSGI 行为：收到 Expect 会先回 100 Continue 再读 body；记录所有到达上游的原始请求头与 body。"""

    def __init__(self):
        self.seen = []
        self.server = None
        self.port = 0

    async def __aenter__(self):
        async def handler(reader, writer):
            try:
                head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), timeout=10)
            except Exception:
                writer.close()
                return
            text = head[:-4].decode('iso-8859-1')
            lines = text.split('\r\n')
            req_line = lines[0]
            path = req_line.split()[1] if len(req_line.split()) > 1 else '/'
            hdrs = {}
            raw_hdrs = []
            for line in lines[1:]:
                if ':' in line:
                    k, v = line.split(':', 1)
                    hdrs[k.strip().lower()] = v.strip()
                    raw_hdrs.append(line)

            # 严格按 CL 读取；若同时出现 CL 和 TE 记录走私标记（本测试用自定义逻辑显式暴露）
            has_clte = 'content-length' in hdrs and 'transfer-encoding' in hdrs
            body = b''
            if 'content-length' in hdrs and hdrs['content-length'].isdigit():
                n = int(hdrs['content-length'])
                if n > 0:
                    body = await asyncio.wait_for(reader.readexactly(n), timeout=10)
            self.seen.append({
                'req_line': req_line, 'path': path, 'headers': hdrs, 'raw_headers': raw_hdrs,
                'body': body, 'has_clte': has_clte,
            })

            if path == '/interim100':
                writer.write(
                    b'HTTP/1.1 100 Continue\r\n\r\n'
                    b'HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\nConnection: close\r\n\r\nHELLO'
                )
            elif 'expect' in hdrs and hdrs['expect'].lower() == '100-continue':
                # 模拟 Werkzeug/Waitress 收到 Expect: 100-continue 的行为（本轮代理已在上游前剥离 expect 才不会走到）
                ok_payload = b'{"ok":true}'
                writer.write(b'HTTP/1.1 100 Continue\r\n\r\n')
                writer.write(
                    f'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(ok_payload)}\r\nConnection: close\r\n\r\n'.encode()
                    + ok_payload
                )
            else:
                payload = json.dumps({
                    'len': len(body),
                    'body': body.decode('utf-8', errors='replace'),
                    'token': hdrs.get('x-caos-proxy-token', ''),
                    'xff': hdrs.get('x-forwarded-for', ''),
                    'xfp': hdrs.get('x-forwarded-proto', ''),
                    'te': hdrs.get('transfer-encoding', ''),
                    'cl': hdrs.get('content-length', ''),
                    'has_clte': has_clte,
                }).encode('utf-8')
                writer.write(
                    b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n'
                    + f'Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n'.encode()
                    + payload
                )
            with contextlib.suppress(Exception):
                await writer.drain()
            writer.close()

        self.server = await asyncio.start_server(handler, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


async def _run_proxy_pair(tmp_path, proxy_mod, upstream, proxy_token='reaudit-proxy-token-123', **proxy_kw):
    cert_path, key_path = _make_self_signed_cert(tmp_path)
    proxy_server = await proxy_mod.start_proxy_server(
        '127.0.0.1', 0, '127.0.0.1', upstream.port,
        cert=cert_path, key=key_path,
        proxy_token=proxy_token, **proxy_kw,
    )
    port = proxy_server.sockets[0].getsockname()[1]

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    async def connect():
        return await asyncio.open_connection('127.0.0.1', port, ssl=ctx)

    return proxy_server, port, connect


def test_https_proxy_expect_100_continue_and_no_interim_100_leak(tmp_path):
    proxy_mod = _load_proxy_mod()

    async def scenario():
        async with _FakeUpstream() as up:
            proxy_server, _port, connect = await _run_proxy_pair(tmp_path, proxy_mod, up)
            try:
                # 1) 严格 curl 风格客户端：发头 -> 等 100 Continue -> 再发 2KB body
                r, w = await connect()
                payload = b'Z' * 2048
                w.write(
                    b'POST /upload HTTP/1.1\r\nHost: myhost:8443\r\nContent-Type: application/octet-stream\r\n'
                    b'Content-Length: 2048\r\nExpect: 100-continue\r\n\r\n'
                )
                await w.drain()
                interim = await asyncio.wait_for(r.readuntil(b'\r\n\r\n'), timeout=5)
                assert interim.startswith(b'HTTP/1.1 100'), f'代理未即时回 100 Continue: {interim[:80]!r}'
                w.write(payload)
                await w.drain()
                st, hdrs, body = await _read_http_response(r)
                w.close()
                with contextlib.suppress(Exception):
                    await w.wait_closed()
                assert st == 200, f'代理把非 200（如 100）当最终响应返回: {st}, body={body[:100]!r}'
                j = json.loads(body.decode('utf-8'))
                assert j['len'] == 2048 and j['body'] == 'Z' * 2048
                assert 'expect' not in {h.split(':')[0].strip().lower() for h in up.seen[-1]['raw_headers']}
                assert up.seen[-1]['headers'].get('x-caos-proxy-token') == 'reaudit-proxy-token-123'
                assert up.seen[-1]['headers'].get('x-forwarded-proto') == 'https'

                # 2) 上游主动发 100 后再发 200：代理必须跳过 100 把最终 200 交给客户端
                r2, w2 = await connect()
                w2.write(b'GET /interim100 HTTP/1.1\r\nHost: myhost:8443\r\n\r\n')
                await w2.drain()
                st2, _h2, body2 = await _read_http_response(r2)
                w2.close()
                with contextlib.suppress(Exception):
                    await w2.wait_closed()
                assert st2 == 200 and body2 == b'HELLO', f'上游 interim 100 泄漏给客户端: status={st2}, body={body2!r}'
            finally:
                proxy_server.close()
                await proxy_server.wait_closed()

    asyncio.run(asyncio.wait_for(scenario(), timeout=25))


def test_https_proxy_chunked_and_clte_normalized_with_forwarded_headers(tmp_path):
    proxy_mod = _load_proxy_mod()

    async def scenario():
        async with _FakeUpstream() as up:
            proxy_server, _port, connect = await _run_proxy_pair(tmp_path, proxy_mod, up)
            try:
                # chunked 上传（带 trailer）必须被代理规范成 Content-Length，且 XFF/XFP/令牌齐全
                r, w = await connect()
                w.write(
                    b'POST /chunky HTTP/1.1\r\nHost: h:8443\r\nTransfer-Encoding: chunked\r\n'
                    b'Content-Type: application/json\r\n\r\n'
                    b'4\r\nWiki\r\n5\r\npedia\r\n0\r\nX-Trail: 1\r\n\r\n'
                )
                await w.drain()
                st, _h, body = await _read_http_response(r)
                w.close()
                with contextlib.suppress(Exception):
                    await w.wait_closed()
                assert st == 200
                j = json.loads(body.decode('utf-8'))
                assert j['body'] == 'Wikipedia'
                assert j['te'] == '', f'转发到上游仍残留 Transfer-Encoding: {j}'
                assert j['cl'] == str(len('Wikipedia'))
                assert j['token'] == 'reaudit-proxy-token-123', 'chunked 透传丢失 X-Caos-Proxy-Token'
                assert j['xfp'] == 'https'
                assert j['xff'], 'chunked 透传丢失 X-Forwarded-For'

                # CL + TE 同时存在（请求走私特征）：转发上游绝不能出现双长度头
                r2, w2 = await connect()
                w2.write(
                    b'POST /clte HTTP/1.1\r\nHost: h:8443\r\nConnection: close\r\n'
                    b'Content-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n'
                    b'4\r\nABCD\r\n0\r\n\r\n'
                )
                await w2.drain()
                st2, _h2, body2 = await _read_http_response(r2)
                w2.close()
                with contextlib.suppress(Exception):
                    await w2.wait_closed()
                assert st2 == 200
                j2 = json.loads(body2.decode('utf-8'))
                assert j2['te'] == '' and not j2['has_clte'], f'CL+TE 走私头被原样转发: {j2}'
                cl_count = sum(1 for h in up.seen[-1]['raw_headers'] if h.lower().startswith('content-length:'))
                assert cl_count == 1, f'上游收到多个 Content-Length 头: {up.seen[-1]["raw_headers"]}'
            finally:
                proxy_server.close()
                await proxy_server.wait_closed()

    asyncio.run(asyncio.wait_for(scenario(), timeout=25))


def test_https_proxy_body_size_cap_returns_413_without_forwarding(tmp_path):
    proxy_mod = _load_proxy_mod()

    async def scenario():
        async with _FakeUpstream() as up:
            try:
                proxy_server, _port, connect = await _run_proxy_pair(
                    tmp_path, proxy_mod, up, max_body_bytes=1024
                )
            except TypeError as exc:
                pytest.fail(f'start_proxy_server 不支持 max_body_bytes 参数: {exc}')
            try:
                r, w = await connect()
                w.write(
                    b'POST /big HTTP/1.1\r\nHost: h\r\nContent-Length: 4096\r\nContent-Type: text/plain\r\n\r\n'
                    + b'x' * 4096
                )
                await w.drain()
                st, _h, _b = await _read_http_response(r)
                w.close()
                with contextlib.suppress(Exception):
                    await w.wait_closed()
                assert st == 413, f'超过代理 body 上限未返回 413，而是 {st}'
                assert up.seen == [], '超限请求仍被转发给了上游'
            finally:
                proxy_server.close()
                await proxy_server.wait_closed()

    asyncio.run(asyncio.wait_for(scenario(), timeout=20))


def test_resolve_proxy_token_race_returns_persisted_winner(tmp_path, monkeypatch):
    proxy_mod = _load_proxy_mod()
    monkeypatch.setattr(proxy_mod, 'ROOT', tmp_path)
    token_file = tmp_path / 'dd' / 'tls' / 'proxy_token'
    token_file.parent.mkdir(parents=True)
    token_file.write_text('  already-on-disk-token  \n', encoding='utf-8')
    assert proxy_mod.resolve_proxy_token(None, create=True) == 'already-on-disk-token'

    # 模拟冷启动并发竞态：两个进程同时看到文件不存在，B 抢先落盘，A 必须读到 B 的令牌而不是覆盖成自己的
    token_file.unlink()
    real_open = os.open
    injected = {'done': False}

    def racing_open(path, flags, mode=0o777, *a, **kw):
        if (not injected['done']) and Path(path) == token_file and (flags & os.O_CREAT):
            injected['done'] = True
            token_file.write_text('winner-token-from-process-B', encoding='utf-8')
            if flags & getattr(os, 'O_EXCL', 0):
                # O_EXCL 下操作系统会报 FileExistsError，交由下方真实 os.open 触发
                pass
        return real_open(path, flags, mode, *a, **kw)

    monkeypatch.setattr(os, 'open', racing_open)
    got = proxy_mod.resolve_proxy_token(None, create=True)
    assert injected['done'], 'resolve_proxy_token 未使用 os.open 独占创建（O_EXCL）防止并发覆盖'
    assert got == 'winner-token-from-process-B', f'并发冷启动令牌不一致（内存与磁盘不一致）: {got!r}'
    assert token_file.read_text(encoding='utf-8').strip() == 'winner-token-from-process-B'


# ---------------------------------------------------------------------------
# 4. 后端 Web：legacy MD5 升级 PBKDF2、全局 body 上限 413、代理懒加载与 CSRF
# ---------------------------------------------------------------------------

def test_legacy_md5_password_upgraded_to_pbkdf2_on_login(monkeypatch):
    import app as web_app

    password = 'LegacyPass#123456'
    salt = 'legacy-salt-9'
    md5_stored = web_app.hash_password(password, salt)
    monkeypatch.setitem(web_app.app.config, 'ADMIN_TOKEN', md5_stored)
    monkeypatch.setitem(web_app.app.config, 'ADMIN_SALT', salt)

    saved = {}

    def _fake_save(host, port=6100, token=None, salt=None, protocol=None):
        saved.update(host=host, port=port, token=token, salt=salt)
        return True

    monkeypatch.setattr(web_app.config_manager, 'set_web_admin_config', _fake_save)
    monkeypatch.setattr(web_app.config_manager, 'get_web_admin_config', lambda: {'host': '0.0.0.0', 'port': 6100, 'salt': salt})
    monkeypatch.setattr(web_app.db_manager, 'add_admin_log', lambda *a, **kw: True)

    client = web_app.app.test_client()
    r = client.post('/login', data={'login_type': 'password', 'password': password}, follow_redirects=False)
    assert r.status_code in (302, 303), f'旧 MD5 密码登录失败: {r.status_code}'

    assert saved.get('token', '').startswith('pbkdf2_sha256$'), 'legacy MD5 登录成功未透明升级为 PBKDF2'
    assert web_app.app.config.get('ADMIN_TOKEN') == saved['token']
    assert web_app.verify_password(password, saved['token']), '升级后的 PBKDF2 哈希校验不通过'


def test_global_request_body_limit_returns_json_413(monkeypatch):
    import app as web_app

    assert web_app._max_upload_bytes() >= 50 * 1024 * 1024, '全局上限小于插件包自身 50MiB 上限，会误伤合法上传'
    monkeypatch.setitem(web_app.app.config, 'MAX_CONTENT_LENGTH', 1024)
    client = web_app.app.test_client()
    with client.session_transaction() as s:
        s['logged_in'] = True
        s['user'] = 'admin'
        s['last_active'] = time.time()
    r = client.post('/api/sync_now', data=b'x' * 4096, content_type='application/json')
    assert r.status_code == 413
    assert r.is_json and r.get_json().get('success') is False

    src = (REPO_ROOT / 'web_admin' / 'app.py').read_text(encoding='utf-8')
    assert 'max_request_body_size' in src, '_run_waitress 未设置 max_request_body_size，WSGI 层仍可收超大 body'


def test_trusted_proxy_lazy_spec_and_default_token_and_https_csrf(monkeypatch):
    import app as web_app

    cls = web_app.TrustedProxyMiddleware
    # 1) trusted_proxies=None 懒加载读 WebAdmin.trusted_proxies（支持网段和 loopback）
    monkeypatch.setattr(web_app.config_manager, 'get_section',
                        lambda sec: {'trusted_proxies': 'loopback,10.0.0.0/8'} if sec == 'WebAdmin' else {})
    seen = {}

    def _rec(e, sr):
        seen.update(e)
        return [b'ok']

    mw = cls(_app=_rec, trusted_proxies=None, expected_token='tok-lazy')
    mw({
        'REMOTE_ADDR': '10.1.2.3', 'HTTP_X_FORWARDED_FOR': '198.51.100.77',
        'HTTP_X_FORWARDED_PROTO': 'https', 'HTTP_X_CAOS_PROXY_TOKEN': 'tok-lazy',
    }, lambda s, h: None)
    assert seen.get('REMOTE_ADDR') == '198.51.100.77' and seen.get('wsgi.url_scheme') == 'https'

    # 2) _default_proxy_token：env 优先，2 秒缓存内读缓存；env 缺省读文件
    monkeypatch.setenv('CAOS_PROXY_TOKEN', 'env-token-abc')
    assert web_app._default_proxy_token() == 'env-token-abc'
    monkeypatch.delenv('CAOS_PROXY_TOKEN', raising=False)

    # 3) HTTPS 代理端到端进 Flask：同源 https Origin 写放行、跨站 403、真实 IP 生效
    monkeypatch.setitem(web_app._PROXY_TOKEN_CACHE, 'ts', time.time())
    monkeypatch.setitem(web_app._PROXY_TOKEN_CACHE, 'value', 'csrf-proxy-token')

    captured = {}

    def _sync_ok():
        from flask import request as _req
        captured['remote_addr'] = _req.remote_addr
        captured['scheme'] = _req.scheme
        return True

    monkeypatch.setattr(web_app.db_manager, 'sync_data_now', _sync_ok)
    client = web_app.app.test_client()
    with client.session_transaction() as s:
        s['logged_in'] = True
        s['user'] = 'admin'
        s['last_active'] = time.time()
        s.permanent = True

    r_ok = client.post(
        '/api/sync_now',
        base_url='https://localhost:8443',
        headers={
            'Origin': 'https://localhost:8443',
            'X-Forwarded-For': '203.0.113.99',
            'X-Forwarded-Proto': 'https',
            'X-Caos-Proxy-Token': 'csrf-proxy-token',
        },
    )
    assert r_ok.status_code == 200 and r_ok.get_json().get('success') is True
    assert captured.get('remote_addr') == '203.0.113.99', f'Flask 未拿到代理后的真实客户端 IP: {captured}'
    assert captured.get('scheme') == 'https'

    r_bad = client.post(
        '/api/sync_now',
        base_url='https://localhost:8443',
        headers={
            'Origin': 'https://evil.example',
            'X-Forwarded-For': '203.0.113.99',
            'X-Forwarded-Proto': 'https',
            'X-Caos-Proxy-Token': 'csrf-proxy-token',
        },
    )
    assert r_bad.status_code == 403


# ---------------------------------------------------------------------------
# 5. 边缘端：EventStore 保留上限 + kiosk 停止采集线程健壮性
# ---------------------------------------------------------------------------

def test_event_store_retention_and_max_rows_and_idempotent_close(tmp_path):
    from sideUI.kiosk.data import EdgeEvent, EventStore

    store = EventStore(db_path=tmp_path / 'kiosk_ev.db', retention_days=30, max_rows=100)
    now = time.time()
    for i in range(6):
        store.add(EdgeEvent(ts=now - 90 * 86400 - i, subject='old', modality='face', score=0.5, liveness=0.5, passed=True))
    for i in range(3):
        store.add(EdgeEvent(ts=now - i, subject=f'new{i}', modality='face', score=0.9, liveness=0.9, passed=True))
    # 触发一次显式/节流保留清理
    store.prune(force=True)
    rows = store.recent(limit=100)
    assert len(rows) == 3, f'超期边缘事件未被清理: 剩余 {len(rows)} 条'
    assert all(r.subject.startswith('new') for r in rows)

    # 最大行数上限：插入 20 条新行后不超过 max_rows=5（使用小上限实例验证）
    store.close()
    store2 = EventStore(db_path=tmp_path / 'kiosk_ev2.db', retention_days=3650, max_rows=5)
    for i in range(20):
        store2.add(EdgeEvent(ts=now + i, subject=f's{i}', modality='face', score=0.9, liveness=0.9, passed=True))
    store2.prune(force=True)
    assert len(store2.recent(limit=100)) <= 5, f'EventStore 未按 max_rows 封顶: {len(store2.recent(limit=100))}'
    store2.close()
    store2.close()  # 幂等 close 不抛 ProgrammingError


def test_kiosk_stop_camera_worker_survives_missing_slot_attrs():
    from sideUI.kiosk.app import KioskWindow

    calls = []

    class FakeSig:
        def __init__(self, name):
            self.name = name

        def disconnect(self, slot):
            calls.append(('disc', self.name, slot))

    class FakeWorker:
        def __init__(self):
            self.frameReady = FakeSig('frameReady')
            self.statusChanged = FakeSig('statusChanged')
            self.stopped = False

        def stop(self):
            self.stopped = True

        def wait(self, ms):
            calls.append(('wait', ms))
            return True

        def deleteLater(self):
            calls.append(('del',))

    w = FakeWorker()
    # holder 只有 _on_frame，没有 _on_demo_frame / _on_camera_status —— 不得因此抛 AttributeError 漏停线程
    holder = types.SimpleNamespace(_camera=w, _on_frame=object())
    KioskWindow._stop_camera_worker(holder)
    assert holder._camera is None and w.stopped is True, '槽属性缺失时 _stop_camera_worker 中断了采集线程停止流程'
    assert ('wait', 3000) in calls and ('del',) in calls
