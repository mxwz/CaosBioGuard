"""定期日志清理、云端日志幂等、HTTPS 代理 gzip/真实 IP 与警告清理回归测试。

全部数据库与 ini 均落在 tmp_path / 隔离 CAOS_DATA_DIR，网络只用 127.0.0.1 临时端口。
"""

from __future__ import annotations

import asyncio
import datetime as dt_mod
import gzip
import hashlib
import importlib.util
import json
import re
import sqlite3
import ssl
import sys
import tempfile
import time
import types
import warnings
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load_https_proxy_module():
    spec = importlib.util.spec_from_file_location('caos_https_proxy_under_test', REPO_ROOT / 'deploy' / 'https_proxy.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_mgr(tmp_path, extra_ini=''):
    from managers import ConfigManager, SyncDatabaseManager

    ini = tmp_path / 'test_cloud.ini'
    ini.write_text(
        '[General]\nMode = Test\nStartMode = Sync\nSyncInterval = 30\n'
        '[WebAdmin]\nhost =\nport = 6100\n'
        + extra_ini,
        encoding='utf-8',
    )
    cm = ConfigManager(str(ini))
    mgr = SyncDatabaseManager(
        database_path=str(tmp_path / 'faces.pkl'),
        sqlite_path=str(tmp_path / 'records.db'),
    )
    mgr.config_manager = cm
    return mgr


def _sql_rows(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. 定期自动日志清理
# ---------------------------------------------------------------------------

def test_maintenance_cleans_noise_keeps_warnings_and_pending_business(tmp_path):
    mgr = _make_mgr(tmp_path)
    p = mgr.sqlite_path
    now = dt_mod.datetime.now()
    old40 = (now - dt_mod.timedelta(days=40)).strftime('%Y-%m-%d %H:%M:%S')
    old120 = (now - dt_mod.timedelta(days=120)).strftime('%Y-%m-%d %H:%M:%S')
    fresh = now.strftime('%Y-%m-%d %H:%M:%S')

    seeds = [
        # (level, message, timestamp, module, sync_status)
        ('INFO', 'GET /static/a.css HTTP/1.1" 200', fresh, 'werkzeug', 'pending'),          # 噪声 pending 清
        ('INFO', 'GET /favicon.ico 200', old40, 'werkzeug', 'synced'),                        # 噪声 synced 清
        ('DEBUG', 'Starting new HTTPS connection', fresh, 'urllib3.connectionpool', 'pending'),  # 噪声 DEBUG 清
        ('INFO', 'loop event', fresh, 'asyncio', 'pending'),                                  # 噪声清
        ('INFO', 'pil resize', fresh, 'PIL.Image', 'pending'),                                # PIL 噪声清
        ('WARNING', 'GET /missing HTTP/1.1" 404', fresh, 'werkzeug', 'pending'),              # 保留：HTTP 错误告警
        ('WARNING', 'Bad request body', old40, 'werkzeug', 'synced'),                         # 保留：虽老但 synced 且是 WARNING（非 INFO）
        ('INFO', 'Face model loaded', fresh, 'web_admin.app', 'pending'),                     # 保留：非噪声 pending
        ('INFO', 'Normal synced recent', fresh, 'app', 'synced'),                             # 保留：未到保留期
        ('INFO', 'Old synced app log', old40, 'app', 'synced'),                               # 清：超 30 天保留期的已同步日志
        ('INFO', 'Pilot service tick', fresh, 'pilot_service', 'pending'),                    # 保留：前缀是 pilot 不是 PIL
    ]
    conn = sqlite3.connect(p)
    for row in seeds:
        conn.execute(
            "INSERT INTO system_logs (level, message, timestamp, module, device_id, sync_status) VALUES (?, ?, ?, ?, 'dev1', ?)",
            row,
        )
    # admin_logs：老的 pending 不删，超 90 天 synced 删，近期 synced 不删
    for ts, st, marker in [(old120, 'pending', 'old-pending'), (old120, 'synced', 'old-synced'), (fresh, 'synced', 'fresh-synced')]:
        conn.execute(
            "INSERT INTO admin_logs (admin_name, action, target, details, sensitivity, timestamp, device_id, sync_status) "
            "VALUES ('admin', 'login', ?, '', 'normal', ?, 'dev1', ?)",
            (marker, ts, st),
        )
    # 业务考勤/门禁 pending 哪怕非常老也绝不能删
    conn.execute(
        "INSERT INTO attendance_records (user_name, timestamp, status, remarks, device_id, sync_status) "
        "VALUES ('alice', ?, 'Normal', '', 'dev1', 'pending')", (old120,)
    )
    conn.execute(
        "INSERT INTO access_records (user_name, timestamp, direction, status, remarks, device_id, sync_status) "
        "VALUES ('bob', ?, 'In', 'Allowed', '', 'dev1', 'pending')", (old120,)
    )
    conn.commit()
    conn.close()

    stats = mgr.run_log_maintenance()
    assert stats['noise_system_logs'] == 5, stats
    assert stats['retention_system_logs'] == 1, stats
    assert stats['retention_admin_logs'] == 1, stats

    msgs = {r[0] for r in _sql_rows(p, "SELECT message FROM system_logs")}
    assert msgs == {
        'GET /missing HTTP/1.1" 404',
        'Bad request body',
        'Face model loaded',
        'Normal synced recent',
        'Pilot service tick',
    }, msgs

    adm_markers = {r[0] for r in _sql_rows(p, "SELECT target FROM admin_logs")}
    assert adm_markers == {'old-pending', 'fresh-synced'}, adm_markers
    assert _sql_rows(p, "SELECT COUNT(*) FROM attendance_records")[0][0] == 1
    assert _sql_rows(p, "SELECT COUNT(*) FROM access_records")[0][0] == 1


def test_maintenance_respects_config_switches(tmp_path):
    mgr = _make_mgr(
        tmp_path,
        '[Maintenance]\nauto_log_cleanup = false\nnoise_log_cleanup = true\n'
        'log_retention_days = 0\nadmin_log_retention_days = 0\ncleanup_interval_hours = 999\n',
    )
    _sql_rows(mgr.sqlite_path, "INSERT INTO system_logs (level, message, module, sync_status) VALUES ('INFO', 'x', 'werkzeug', 'pending')")
    # auto_log_cleanup=false 且非 force：不动
    st = mgr.run_log_maintenance(force=False)
    assert st['deleted_total'] == 0
    # force 但 auto_log_cleanup=false：仍不动（保留人工 force 也不越过总开关）
    st2 = mgr.run_log_maintenance(force=True)
    assert st2['deleted_total'] == 0
    assert _sql_rows(mgr.sqlite_path, "SELECT COUNT(*) FROM system_logs")[0][0] == 1

    # 总开关打开但子项关闭：全部不删，interval 钳制到 <=168
    cfg = tmp_path / 'test_cloud.ini'
    cfg.write_text(
        cfg.read_text(encoding='utf-8')
        .replace('auto_log_cleanup = false', 'auto_log_cleanup = true')
        .replace('noise_log_cleanup = true', 'noise_log_cleanup = false'),
        encoding='utf-8',
    )
    mgr2 = _make_mgr(
        tmp_path,
        '[Maintenance]\nauto_log_cleanup = true\nnoise_log_cleanup = false\n'
        'log_retention_days = 0\nadmin_log_retention_days = 0\ncleanup_interval_hours = 999\n',
    )
    _sql_rows(mgr2.sqlite_path, "INSERT INTO system_logs (level, message, timestamp, module, sync_status) VALUES ('INFO', 'x', '2026-12-28 00:00:00', 'werkzeug', 'pending')")
    st3 = mgr2.run_log_maintenance(force=True)
    assert st3['deleted_total'] == 0
    assert mgr2._log_maintenance_settings()['cleanup_interval_hours'] == 168


def test_maintenance_background_service_lifecycle(tmp_path):
    mgr = _make_mgr(tmp_path)
    _sql_rows(mgr.sqlite_path, "INSERT INTO system_logs (level, message, module, sync_status) VALUES ('INFO', 'noise', 'werkzeug', 'pending')")
    assert mgr.start_log_maintenance_service(run_immediately=True, initial_delay=0) is True
    deadline = time.time() + 5
    while time.time() < deadline:
        if _sql_rows(mgr.sqlite_path, "SELECT COUNT(*) FROM system_logs")[0][0] == 0:
            break
        time.sleep(0.05)
    assert _sql_rows(mgr.sqlite_path, "SELECT COUNT(*) FROM system_logs")[0][0] == 0
    mgr.stop_log_maintenance_service()
    assert getattr(mgr, '_log_maintenance_thread', None) is None
    # 幂等停止
    mgr.stop_log_maintenance_service()


def test_production_entrypoint_starts_log_maintenance():
    src = (REPO_ROOT / 'web_admin' / 'app.py').read_text(encoding='utf-8')
    main_pos = src.index("if __name__ == '__main__':")
    assert 'start_log_maintenance_service' in src[main_pos:], '生产启动入口未拉起定期日志清理服务'


# ---------------------------------------------------------------------------
# 2. sync_data 自喂养阻断 + datetime 字符串绑定
# ---------------------------------------------------------------------------

def test_sync_data_does_not_self_feed_db_logs_and_no_datetime_warning(tmp_path):
    from managers import DatabaseLogHandler

    mgr = _make_mgr(tmp_path)
    handler = DatabaseLogHandler(mgr)
    root = __import__('logging').getLogger()
    root.addHandler(handler)
    old_level = root.level
    root.setLevel(20)  # INFO

    try:
        # 用通用 fake MySQL 连接跑完整 sync_data（无用户 face 推送）
        conn = _FakeMysqlConn()
        mgr.get_mysql_connection = lambda: conn
        _sql_rows(
            mgr.sqlite_path,
            "INSERT INTO system_logs (level, message, module, device_id, sync_status) VALUES ('INFO', 'real-event', 'biz', 'dev1', 'pending')",
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            mgr.sync_data()
        dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning) and 'datetime adapter' in str(w.message)]
        assert dep_warnings == [], f'仍有 datetime adapter 弃用警告: {dep_warnings}'

        rows = _sql_rows(mgr.sqlite_path, "SELECT level, message, module, sync_status, sync_timestamp FROM system_logs")
        assert len(rows) == 1, f'sync_data 把同步日志自身写回了 system_logs: {rows}'
        assert rows[0][3] == 'synced'
        assert isinstance(rows[0][4], str) and re.match(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$', rows[0][4]), rows[0][4]
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)


# ---------------------------------------------------------------------------
# 3. 云端 MySQL 日志幂等（含断电崩溃恢复与权限不足降级）
# ---------------------------------------------------------------------------

class _FakeMysqlCursor:
    def __init__(self, conn):
        self.conn = conn
        self._last = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass

    def fetchone(self):
        return self._last.pop(0) if self._last else None

    def fetchall(self):
        out, self._last = self._last, []
        return out

    def execute(self, sql, params=None):
        s = ' '.join(str(sql).split())
        up = s.upper()
        params = tuple(params or ())
        conn = self.conn

        if up.startswith('SHOW COLUMNS FROM SYSTEM_LOGS') or up.startswith('SHOW COLUMNS FROM ADMIN_LOGS'):
            table = 'system_logs' if 'SYSTEM_LOGS' in up else 'admin_logs'
            self._last = [{'Field': 'sync_uid'}] if conn.has_col[table] else []
            return 1 if conn.has_col[table] else 0

        if up.startswith('SHOW INDEX FROM'):
            table = 'system_logs' if 'SYSTEM_LOGS' in up else 'admin_logs'
            if conn.has_unique[table]:
                self._last = [{'Key_name': f'uk_{table}_sync_uid', 'Non_unique': 0, 'Column_name': 'sync_uid'}]
                return 1
            self._last = []
            return 0

        if up.startswith('ALTER TABLE'):
            if not conn.allow_alter:
                raise RuntimeError('(1142, "ALTER command denied to user")')
            table = 'system_logs' if 'system_logs' in s else 'admin_logs'
            if 'ADD COLUMN sync_uid' in s:
                conn.has_col[table] = True
            if 'UNIQUE' in s and 'sync_uid' in s:
                if not conn.has_col[table]:
                    raise RuntimeError('Key column sync_uid doesn\'t exist')
                conn.has_unique[table] = True
            conn.alter_calls.append(s)
            self._last = []
            return 0

        if up.startswith('INSERT'):
            m = re.search(r'INSERT\s+(IGNORE\s+)?INTO\s+(\w+)\s*\(([^)]+)\)\s*VALUES', s, flags=re.I)
            if not m:
                # 兼容测试脚手架中任意简单 INSERT 计数
                conn.executed_inserts.append((s, params))
                self._last = []
                return 1
            ignore = bool(m.group(1))
            table = m.group(2)
            cols = [c.strip() for c in m.group(3).split(',')]
            assert len(cols) == len(params), f'{cols} vs {params}'
            if 'sync_uid' in cols and not conn.has_col.get(table, False):
                raise RuntimeError("(1054, \"Unknown column 'sync_uid' in 'field list'\")")
            row = dict(zip(cols, params))
            if 'sync_uid' in row and row['sync_uid'] is not None and conn.has_unique.get(table, False):
                if row['sync_uid'] in conn.uid_index.setdefault(table, set()):
                    if not ignore:
                        raise RuntimeError('(1062, "Duplicate entry for key uk_sync_uid")')
                    conn.ignored_dup_count[table] = conn.ignored_dup_count.get(table, 0) + 1
                    self._last = []
                    return 0
                conn.uid_index[table].add(row['sync_uid'])
            conn.rows[table].append(row)
            conn.executed_inserts.append((s, params))
            self._last = []
            return 1

        if up.startswith('SELECT') and 'DEVICE_INFO' in up:
            self._last = [None]
            return 0
        if up.startswith('SELECT') and 'FACES' in up:
            self._last = []
            return 0
        self._last = []
        return 0


class _FakeMysqlConn:
    def __init__(self, allow_alter=True, with_sync_uid=False, has_unique=False):
        self.allow_alter = allow_alter
        self.has_col = {'system_logs': with_sync_uid, 'admin_logs': with_sync_uid}
        self.has_unique = {'system_logs': has_unique, 'admin_logs': has_unique}
        self.rows = {'system_logs': [], 'admin_logs': [], 'attendance_records': [], 'access_records': []}
        self.uid_index = {}
        self.alter_calls = []
        self.executed_inserts = []
        self.ignored_dup_count = {}
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self, *a, **kw):
        return _FakeMysqlCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def _seed_logs(path, count, module='biz', message='same message'):
    conn = sqlite3.connect(path)
    try:
        for _ in range(count):
            conn.execute(
                "INSERT INTO system_logs (level, message, timestamp, module, device_id, sync_status) "
                "VALUES ('INFO', ?, '2026-12-28 12:00:00', ?, 'node-A', 'pending')",
                (message, module),
            )
        conn.commit()
    finally:
        conn.close()


def test_mysql_log_sync_idempotent_across_crash_between_commits(tmp_path, monkeypatch):
    import managers as m_mod

    mgr = _make_mgr(tmp_path)
    _seed_logs(mgr.sqlite_path, 5, message='identical text')  # 5 条内容完全一样的日志也必须全部保留
    fake = _FakeMysqlConn(allow_alter=True, with_sync_uid=False)
    mgr.get_mysql_connection = lambda: fake

    # 第一次运行：假 MySQL 已经 commit 成功后，本地 SQLite 回写 synced 提交时模拟断电失败一次
    real_connect = sqlite3.connect
    state = {'crash_armed': True}

    class _CrashConn:
        def __init__(self, inner):
            self._inner = inner
            self._crash_on_next_commit = False

        def cursor(self, *a, **kw):
            return _CrashCursor(self, self._inner.cursor(*a, **kw))

        def execute(self, *a, **kw):
            return self._inner.execute(*a, **kw)

        def executemany(self, *a, **kw):
            return self._inner.executemany(*a, **kw)

        def commit(self):
            if self._crash_on_next_commit and state['crash_armed']:
                state['crash_armed'] = False
                raise sqlite3.OperationalError('simulated power loss before marking synced')
            return self._inner.commit()

        def rollback(self):
            return self._inner.rollback()

        def close(self):
            return self._inner.close()

    class _CrashCursor:
        def __init__(self, outer, inner):
            self.outer = outer
            self.inner = inner

        def execute(self, sql, params=()):
            if str(sql).lstrip().upper().startswith('UPDATE SYSTEM_LOGS SET SYNC_STATUS'):
                self.outer._crash_on_next_commit = True
            return self.inner.execute(sql, params)

        def fetchall(self):
            return self.inner.fetchall()

        def fetchone(self):
            return self.inner.fetchone()

    def fake_sqlite_connect(*a, **kw):
        return _CrashConn(real_connect(*a, **kw))

    monkeypatch.setattr(m_mod.sqlite3, 'connect', fake_sqlite_connect)
    try:
        mgr.sync_data()  # 外层捕获异常回滚，本地仍是 pending
    except Exception:
        pass

    # 第一阶段后：假 MySQL 已收到 5 条，本地仍全部 pending（重试条件成立）
    assert len(fake.rows['system_logs']) == 5, f'首次应已写入远端 5 条: {len(fake.rows["system_logs"])}'
    assert _sql_rows(mgr.sqlite_path, "SELECT COUNT(*) FROM system_logs WHERE sync_status='pending'")[0][0] == 5

    # 第二次运行：重试必须全部标为 synced，且远端不能变成 10 条
    mgr.sync_data()
    assert _sql_rows(mgr.sqlite_path, "SELECT COUNT(*) FROM system_logs WHERE sync_status='pending'")[0][0] == 0
    assert len(fake.rows['system_logs']) == 5, f'重试产生了重复日志: {len(fake.rows["system_logs"])} 条'
    # 5 条原本完全同文的消息因本地行 ID 不同而全部保留，没有被误去重
    uids = [r['sync_uid'] for r in fake.rows['system_logs']]
    assert all(uids) and len(set(uids)) == 5 and all(len(u) == 64 for u in uids)
    # sync_data 发出的日志同步 SQL 必须是 INSERT IGNORE
    sys_inserts = [s for s, _ in fake.executed_inserts if 'INTO system_logs' in s]
    assert sys_inserts and all('INSERT IGNORE' in s.upper() for s in sys_inserts), sys_inserts


def test_mysql_log_sync_falls_back_when_alter_denied(tmp_path):
    mgr = _make_mgr(tmp_path)
    _seed_logs(mgr.sqlite_path, 3)
    fake = _FakeMysqlConn(allow_alter=False, with_sync_uid=False)
    mgr.get_mysql_connection = lambda: fake

    mgr.sync_data()  # 不应抛错卡死
    assert _sql_rows(mgr.sqlite_path, "SELECT COUNT(*) FROM system_logs WHERE sync_status='pending'")[0][0] == 0
    assert len(fake.rows['system_logs']) == 3
    # 降级路径不能带不存在的 sync_uid 列
    sys_sqls = [s for s, _ in fake.executed_inserts if 'system_logs' in s]
    assert all('sync_uid' not in s for s in sys_sqls), sys_sqls


# ---------------------------------------------------------------------------
# 4. kiosk 断连信号警告修复
# ---------------------------------------------------------------------------

def test_kiosk_stop_camera_worker_disconnects_without_warnings():
    import gc
    from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
    from PySide6.QtWidgets import QApplication

    qapp = QApplication.instance() or QApplication([])
    assert qapp is not None

    import importlib
    kiosk_mod = importlib.import_module('sideUI.kiosk.app')
    fn = None
    for name in dir(kiosk_mod):
        obj = getattr(kiosk_mod, name)
        if isinstance(obj, type) and '_stop_camera_worker' in obj.__dict__:
            fn = obj.__dict__['_stop_camera_worker']
            break
    assert fn is not None, '未找到 _stop_camera_worker 定义'

    class FakeWorker(QObject):
        frameReady = Signal(object)
        statusChanged = Signal(str)

        def stop(self):
            pass

        def wait(self, ms=None):
            return True

    for connect_mode in ('none', 'camera', 'demo'):
        worker = FakeWorker()
        holder = types.SimpleNamespace(
            _camera=worker,
            seen=[],
        )
        holder._on_frame = lambda *a: holder.seen.append(('frame', a))
        holder._on_demo_frame = lambda *a: holder.seen.append(('demo', a))
        holder._on_camera_status = lambda *a: holder.seen.append(('status', a))
        if connect_mode == 'camera':
            worker.frameReady.connect(holder._on_frame)
            worker.statusChanged.connect(holder._on_camera_status)
        elif connect_mode == 'demo':
            worker.frameReady.connect(holder._on_demo_frame)
            worker.statusChanged.connect(holder._on_camera_status)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            fn(holder)
        rt_warns = [w for w in caught if issubclass(w.category, RuntimeWarning)]
        assert rt_warns == [], f'{connect_mode} 模式仍产生断连警告: {[str(w.message) for w in rt_warns]}'
        assert holder._camera is None

        holder.seen.clear()
        worker.frameReady.emit('x')
        worker.statusChanged.emit('s')
        assert holder.seen == [], f'{connect_mode} 模式信号未被真正断开: {holder.seen}'
        del holder

    # 立即回收 DeferredDelete 与 Python 引用，确保 Qt QObject 不在解释器退出阶段残留析构
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    gc.collect()


# ---------------------------------------------------------------------------
# 5. 可信代理 X-Forwarded-For / X-Forwarded-Proto 中间件
# ---------------------------------------------------------------------------

def _run_mw_case(mw_cls, token_value, environ):
    environ = dict(environ)
    environ.setdefault('REQUEST_METHOD', 'GET')
    environ.setdefault('PATH_INFO', '/')
    environ.setdefault('SERVER_NAME', 'localhost')
    environ.setdefault('SERVER_PORT', '6100')
    environ.setdefault('HTTP_HOST', 'localhost:6100')
    environ.setdefault('wsgi.url_scheme', 'http')
    environ.setdefault('REMOTE_ADDR', '127.0.0.1')
    seen = {}

    def recorder(e, sr):
        seen.update(e)
        return [b'ok']

    mw = mw_cls(
        _app=recorder,
        trusted_proxies='127.0.0.1,::1',
        expected_token=(lambda: token_value) if token_value is not None else (lambda: ''),
    )
    status_calls = []
    body = mw(environ, lambda s, h, *a: status_calls.append(s))
    return seen, body


def test_trusted_proxy_middleware_enforces_trust_and_spoof_protection():
    import web_admin.app as web_app  # noqa: PLC0415

    cls = getattr(web_app, 'TrustedProxyMiddleware', None)
    assert cls is not None, 'web_admin.app 缺少 TrustedProxyMiddleware'

    # 可信回环代理 + 正确 token + 合法 XFF + https
    seen, _ = _run_mw_case(cls, 'secret-proxy-token', {
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_X_FORWARDED_FOR': '203.0.113.45',
        'HTTP_X_FORWARDED_PROTO': 'https',
        'HTTP_X_CAOS_PROXY_TOKEN': 'secret-proxy-token',
    })
    assert seen['REMOTE_ADDR'] == '203.0.113.45'
    assert seen['wsgi.url_scheme'] == 'https'

    # 外部直连 IP 伪造 XFF 一律忽略
    seen2, _ = _run_mw_case(cls, 'secret-proxy-token', {
        'REMOTE_ADDR': '192.168.1.88',
        'HTTP_X_FORWARDED_FOR': '1.2.3.4',
        'HTTP_X_CAOS_PROXY_TOKEN': 'secret-proxy-token',
    })
    assert seen2['REMOTE_ADDR'] == '192.168.1.88'

    # 回环但 token 错误或缺失：不信任
    seen3, _ = _run_mw_case(cls, 'secret-proxy-token', {
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_X_FORWARDED_FOR': '203.0.113.45',
        'HTTP_X_CAOS_PROXY_TOKEN': 'wrong-token',
    })
    assert seen3['REMOTE_ADDR'] == '127.0.0.1'
    seen4, _ = _run_mw_case(cls, 'secret-proxy-token', {
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_X_FORWARDED_FOR': '203.0.113.45',
    })
    assert seen4['REMOTE_ADDR'] == '127.0.0.1'

    # 伪造链：客户端自带 6.6.6.6，代理追加真实 IP -> 从右往左取最近不可信 IP
    seen5, _ = _run_mw_case(cls, 'secret-proxy-token', {
        'REMOTE_ADDR': '127.0.0.1',
        'HTTP_X_FORWARDED_FOR': '6.6.6.6, 198.51.100.7',
        'HTTP_X_CAOS_PROXY_TOKEN': 'secret-proxy-token',
    })
    assert seen5['REMOTE_ADDR'] == '198.51.100.7'


# ---------------------------------------------------------------------------
# 6. HTTPS 代理端到端：gzip 压缩文本、流式不压缩、X-Forwarded-* 透传
# ---------------------------------------------------------------------------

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
    head_text = raw_head.decode('iso-8859-1')
    head_lines = head_text.split('\r\n')
    status = int(head_lines[0].split()[1])
    headers = {}
    for line in head_lines[1:]:
        if ':' in line:
            k, v = line.split(':', 1)
            headers[k.strip().lower()] = v.strip()
    body = b''
    if 'content-length' in headers:
        body = await asyncio.wait_for(reader.readexactly(int(headers['content-length'])), timeout=10)
    elif 'chunked' in headers.get('transfer-encoding', '').lower():
        chunks = []
        while True:
            size_line = await reader.readline()
            n = int(size_line.strip().split(b';')[0], 16)
            if n == 0:
                await reader.readline()
                break
            chunks.append(await reader.readexactly(n))
            await reader.readline()
        body = b''.join(chunks)
    return status, headers, body


def test_https_proxy_gzip_and_forwarded_headers_end_to_end(tmp_path, monkeypatch):
    proxy_mod = _load_https_proxy_module()
    cert_path, key_path = _make_self_signed_cert(tmp_path)
    css_body = ('body { background: #0b1020; color: #e2e8f0; }\n' * 400).encode('utf-8')
    sse_body = b'data: hello\n\ndata: world\n\n'
    mjpeg_body = b'--frame\r\nContent-Type: image/jpeg\r\n\r\nfakejpegbytes\r\n'
    upstream_seen = {}

    async def scenario():
        async def handle_upstream(reader, writer):
            try:
                head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), timeout=10)
                text = head.decode('iso-8859-1')
                first = text.split('\r\n')[0]
                path = first.split()[1]
                assert first.split()[2].startswith('HTTP/'), f'上游收到的首行不是合法请求行: {first!r}'
                hdrs = {}
                for line in text.split('\r\n')[1:]:
                    if ':' in line:
                        k, v = line.split(':', 1)
                        hdrs[k.strip().lower()] = v.strip()
                upstream_seen.setdefault(path, []).append(hdrs)

                if path == '/static/test.css':
                    writer.write(
                        b'HTTP/1.1 200 OK\r\nContent-Type: text/css; charset=utf-8\r\n'
                        + f'Content-Length: {len(css_body)}\r\nConnection: close\r\n\r\n'.encode()
                        + css_body
                    )
                elif path == '/api/stream':
                    writer.write(
                        b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n'
                        b'Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n'
                        + f'{len(sse_body):x}\r\n'.encode() + sse_body + b'\r\n0\r\n\r\n'
                    )
                else:
                    writer.write(
                        b'HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\n'
                        + f'Content-Length: {len(mjpeg_body)}\r\nConnection: close\r\n\r\n'.encode()
                        + mjpeg_body
                    )
                await writer.drain()
            except Exception:
                pass
            finally:
                with __import__('contextlib').suppress(Exception):
                    writer.close()

        upstream_srv = await asyncio.start_server(handle_upstream, '127.0.0.1', 0)
        upstream_port = upstream_srv.sockets[0].getsockname()[1]

        proxy_srv = await proxy_mod.start_proxy_server(
            '127.0.0.1', 0, '127.0.0.1', upstream_port,
            cert=cert_path, key=key_path,
            enable_gzip=True,
            proxy_token='proxy-shared-token',
        )
        proxy_port = proxy_srv.sockets[0].getsockname()[1]

        client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client_ctx.check_hostname = False
        client_ctx.verify_mode = ssl.CERT_NONE

        async def do_request(path, accept_encoding='gzip'):
            r, w = await asyncio.open_connection('127.0.0.1', proxy_port, ssl=client_ctx, server_hostname='127.0.0.1')
            req = (
                f'GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{proxy_port}\r\n'
                f'X-Forwarded-For: 6.6.6.6\r\nX-Caos-Proxy-Token: forged-token\r\n'
            )
            if accept_encoding is not None:
                req += f'Accept-Encoding: {accept_encoding}\r\n'
            req += 'Connection: close\r\n\r\n'
            w.write(req.encode())
            await w.drain()
            res = await _read_http_response(r)
            w.close()
            with __import__('contextlib').suppress(Exception):
                await w.wait_closed()
            return res

        try:
            st_css, h_css, b_css = await do_request('/static/test.css')
            st_css_q0, h_css_q0, b_css_q0 = await do_request('/static/test.css', accept_encoding='gzip;q=0')
            st_sse, h_sse, b_sse = await do_request('/api/stream')
            st_mj, h_mj, b_mj = await do_request('/camera/snapshot')
        finally:
            proxy_srv.close()
            upstream_srv.close()
            await proxy_srv.wait_closed()
            await upstream_srv.wait_closed()
        return (
            st_css, h_css, b_css,
            st_css_q0, h_css_q0, b_css_q0,
            st_sse, h_sse, b_sse,
            st_mj, h_mj, b_mj,
            upstream_seen,
        )

    (
        st_css, h_css, b_css,
        st_css_q0, h_css_q0, b_css_q0,
        st_sse, h_sse, b_sse,
        st_mj, h_mj, b_mj,
        upstream_seen,
    ) = asyncio.run(scenario())

    # 1) 文本 CSS 被 gzip，解压后与原内容一致，Vary 含 Accept-Encoding
    assert st_css == 200
    assert h_css.get('content-encoding') == 'gzip'
    assert 'accept-encoding' in h_css.get('vary', '').lower()
    assert gzip.decompress(b_css) == css_body
    assert len(b_css) < len(css_body) // 5

    # 2) 客户端拒绝 gzip（gzip;q=0）→ 原样返回
    assert st_css_q0 == 200
    assert h_css_q0.get('content-encoding') is None
    assert b_css_q0 == css_body

    # 3) SSE 流式与 MJPEG 不缓冲不压缩，内容无损
    assert h_sse.get('content-encoding') is None
    assert b_sse == sse_body
    assert h_mj.get('content-encoding') is None
    assert b_mj == mjpeg_body

    # 4) 上游收到真实客户端 IP 与 https 协议，伪造的 XFF / Token 被覆盖
    for path in ('/static/test.css', '/api/stream', '/camera/snapshot'):
        hdr = upstream_seen[path][0]
        assert hdr.get('x-forwarded-for') == '127.0.0.1', (path, hdr.get('x-forwarded-for'))
        assert hdr.get('x-forwarded-proto') == 'https'
        assert hdr.get('x-caos-proxy-token') == 'proxy-shared-token'


def test_proxy_to_middleware_real_ip_end_to_end(tmp_path):
    """真实 TLS 代理 + 真实 WSGI 服务 + TrustedProxyMiddleware 联调：验证真实 IP 恢复与防伪造边界。"""
    import json as _json
    import threading
    from wsgiref.simple_server import WSGIServer, WSGIRequestHandler, make_server

    import web_admin.app as web_app  # noqa: PLC0415

    proxy_mod = _load_https_proxy_module()
    cert_path, key_path = _make_self_signed_cert(tmp_path)
    token = 'shared-secret-e2e'

    class QuietHandler(WSGIRequestHandler):
        def log_message(self, *a):
            pass

    def raw_app(environ, start_response):
        body = _json.dumps({
            'remote_addr': environ.get('REMOTE_ADDR'),
            'scheme': environ.get('wsgi.url_scheme'),
            'xff': environ.get('HTTP_X_FORWARDED_FOR'),
        }).encode('utf-8')
        start_response('200 OK', [('Content-Type', 'application/json'), ('Content-Length', str(len(body)))])
        return [body]

    mw = web_app.TrustedProxyMiddleware(
        raw_app,
        trusted_proxies='127.0.0.1,::1',
        expected_token=lambda: token,
    )
    httpd = make_server('127.0.0.1', 0, mw, server_class=WSGIServer, handler_class=QuietHandler)
    backend_port = httpd.server_port
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()

    async def run_case():
        proxy_srv = await proxy_mod.start_proxy_server(
            '127.0.0.1', 0, '127.0.0.1', backend_port,
            cert=cert_path, key=key_path, proxy_token=token,
        )
        proxy_port = proxy_srv.sockets[0].getsockname()[1]
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        async def https_req(headers_extra=''):
            r, w = await asyncio.open_connection('127.0.0.1', proxy_port, ssl=ctx)
            w.write(
                f'GET /api/check HTTP/1.1\r\nHost: 127.0.0.1:{proxy_port}\r\n'
                f'X-Forwarded-For: 6.6.6.6\r\nX-Caos-Proxy-Token: evil\r\n'
                f'{headers_extra}Connection: close\r\n\r\n'.encode()
            )
            await w.drain()
            raw = await asyncio.wait_for(r.read(), timeout=10)
            w.close()
            return _json.loads(raw.split(b'\r\n\r\n', 1)[1].decode())

        try:
            via_proxy = await https_req()
            via_proxy_another_ip = via_proxy  # 本机连接源为 127.0.0.1；另模拟带可信链 XFF 场景见 middleware 单测
        finally:
            proxy_srv.close()
            await proxy_srv.wait_closed()
        return via_proxy, via_proxy_another_ip

    try:
        via_proxy, _ = asyncio.run(run_case())

        # 直连后端 6100（来源为 127.0.0.1，但无正确 token）：不能伪造 XFF
        def direct_call(extra_env):
            out = {}
            def start_response(status, headers):
                out['status'] = status
            env = {
                'REQUEST_METHOD': 'GET', 'PATH_INFO': '/api/check',
                'SERVER_NAME': 'localhost', 'SERVER_PORT': str(backend_port),
                'wsgi.url_scheme': 'http', 'REMOTE_ADDR': '127.0.0.1',
                'HTTP_X_FORWARDED_FOR': '6.6.6.6',
                **extra_env,
            }
            body = b''.join(mw(env, start_response))
            return _json.loads(body.decode())

        direct_forged = direct_call({'HTTP_X_CAOS_PROXY_TOKEN': 'evil'})
        direct_token_ok = direct_call({'HTTP_X_CAOS_PROXY_TOKEN': token})
        # 模拟非回环远端直连伪造 XFF（即便提供正确 token，因 REMOTE_ADDR 不可信也拒绝）
        non_loop_forged = direct_call({'REMOTE_ADDR': '198.51.100.77', 'HTTP_X_CAOS_PROXY_TOKEN': token})
    finally:
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=5)

    # 经 HTTPS 代理访问：后端看到的是 TLS 客户端真实来源 IP（本机为 127.0.0.1）而非伪造的 6.6.6.6，scheme 为 https
    assert via_proxy['remote_addr'] == '127.0.0.1', via_proxy
    assert via_proxy['scheme'] == 'https', via_proxy
    assert via_proxy['xff'] is None or via_proxy['xff'].startswith('127.0.0.1')
    # 无 token 的直连伪造不采信；非可信来源即使伪造 token 也不采信；回环+正确 token 视为可信代理透传 XFF
    assert direct_forged['remote_addr'] == '127.0.0.1'
    assert non_loop_forged['remote_addr'] == '198.51.100.77'
    assert direct_token_ok['remote_addr'] == '6.6.6.6'
