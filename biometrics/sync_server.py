"""云边同步的接收端：``POST /api/sync/events``。

配套 ``biometrics/sync.py`` 的客户端：
- 校验 ``X-Caos-Timestamp`` + ``X-Caos-Signature``（HMAC-SHA256，默认 ±300s）；
- 按 ``idempotency_key`` 幂等入库，重放只计 duplicate；
- 事件落本地 SQLite（默认 ``dd/sync_inbox.db``），供管理后台查询与后续上云。

设计取舍：接收端只做“收下 + 去重 + 可查”，不在请求里做业务副作用，
避免云端抖动把端侧卡住；业务处理由后台任务读 inbox 完成。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from flask import jsonify, request

from biometrics.sync import verify_signature

DEFAULT_SYNC_HOST = 'localhost'
DEFAULT_SYNC_PORT = 6100
SYNC_EVENTS_PATH = '/api/sync/events'


def _sync_endpoint_parts(endpoint: str) -> Dict[str, Any]:
    """把完整上报地址拆成后台可编辑的协议/主机/端口/路径。

    未配置时返回 localhost:6100，和后端默认监听保持一致。
    """
    raw = str(endpoint or '').strip()
    if not raw:
        return {
            'scheme': 'http',
            'host': DEFAULT_SYNC_HOST,
            'port': DEFAULT_SYNC_PORT,
            'path': SYNC_EVENTS_PATH,
        }
    if '://' not in raw:
        raw = 'http://' + raw
    parsed = urlparse(raw)
    scheme = (parsed.scheme or 'http').lower()
    host = parsed.hostname or DEFAULT_SYNC_HOST
    try:
        port = parsed.port
    except ValueError:
        port = None
    if not port:
        port = 443 if scheme == 'https' else 80
    return {
        'scheme': scheme,
        'host': host,
        'port': int(port),
        'path': parsed.path or SYNC_EVENTS_PATH,
    }


def _build_sync_endpoint(scheme: str, host: str, port: Any,
                         path: str = SYNC_EVENTS_PATH) -> str:
    """由后台表单的协议、地址、端口生成完整 endpoint。"""
    scheme = str(scheme or 'http').strip().lower()
    if scheme not in ('http', 'https'):
        raise ValueError('协议只支持 http 或 https')
    host = str(host or '').strip().rstrip('/')
    if not host:
        raise ValueError('云端地址不能为空')
    try:
        port_num = int(port)
    except (TypeError, ValueError):
        raise ValueError('端口必须是数字')
    if not 1 <= port_num <= 65535:
        raise ValueError('端口范围必须是 1-65535')
    path = str(path or SYNC_EVENTS_PATH).strip() or SYNC_EVENTS_PATH
    if not path.startswith('/'):
        path = '/' + path
    # IPv6 地址需要方括号，避免拼成 host:port:port
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    return f'{scheme}://{host}:{port_num}{path}'

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS sync_inbox (
    idempotency_key TEXT PRIMARY KEY,
    device_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL DEFAULT 0,
    received_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sync_inbox_device ON sync_inbox(device_id, received_at);
CREATE TABLE IF NOT EXISTS conflict_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_key TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    local_payload TEXT NOT NULL DEFAULT '{}',
    remote_payload TEXT NOT NULL DEFAULT '{}',
    base_payload TEXT NOT NULL DEFAULT '{}',
    device_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL DEFAULT 0,
    resolved_at REAL NOT NULL DEFAULT 0,
    resolution TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_conflict_status ON conflict_audit(status, created_at);
CREATE TABLE IF NOT EXISTS sync_commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0,
    delivered_at REAL NOT NULL DEFAULT 0,
    acked_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_command_device ON sync_commands(device_id, status, created_at);
'''


class SyncInbox:
    """接收端存储；线程安全，WAL 模式，读多写少。"""

    def __init__(self, db_path: str):
        from .paths import resolve_store_db_path
        self.db_path = resolve_store_db_path(db_path)
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)) or '.', exist_ok=True)
        self._lock = threading.RLock()
        # 事件投影回调：accept 成功后把事件写进业务表（记录/设备在线状态）。
        # 由 web_admin/app.py 在 db_manager 就绪后注入，签名 (device_id, event_type, payload, created_at)。
        self.project = None
        with self._conn() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def accept(self, device_id: str, events: List[Dict[str, Any]]) -> Dict[str, List[str]]:
        accepted: List[str] = []
        duplicates: List[str] = []
        now = time.time()
        with self._lock, self._conn() as conn:
            for item in events:
                key = str(item.get('idempotency_key') or '').strip()
                if not key:
                    continue
                payload = item.get('payload')
                try:
                    payload_text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
                except Exception:
                    payload_text = '{}'
                cur = conn.execute(
                    'INSERT OR IGNORE INTO sync_inbox'
                    '(idempotency_key, device_id, event_type, payload, created_at, received_at)'
                    ' VALUES(?,?,?,?,?,?)',
                    (key, device_id or str(item.get('device_id') or ''),
                     str(item.get('type') or ''), payload_text,
                     float(item.get('created_at') or 0), now),
                )
                if cur.rowcount:
                    accepted.append(key)
                    # 幂等键命中才投影，重放不会重复写业务表
                    if self.project is not None:
                        try:
                            self.project(
                                device_id or str(item.get('device_id') or ''),
                                str(item.get('type') or ''),
                                payload if isinstance(payload, dict) else {},
                                float(item.get('created_at') or now),
                            )
                        except Exception as exc:  # 投影失败不影响收件
                            logger.warning(f'同步事件投影失败 {key}: {exc}')
                else:
                    duplicates.append(key)
        return {'accepted': accepted, 'duplicates': duplicates}

    def stats(self, limit: int = 5) -> Dict[str, Any]:
        with self._lock, self._conn() as conn:
            total = conn.execute('SELECT COUNT(*) AS n FROM sync_inbox').fetchone()['n']
            last = conn.execute(
                'SELECT idempotency_key, device_id, event_type, received_at'
                ' FROM sync_inbox ORDER BY received_at DESC LIMIT ?', (limit,)
            ).fetchall()
        return {'total': int(total),
                'recent': [dict(r) for r in last]}

    def record_conflict(self, object_key: str, kind: str, local: Any, remote: Any,
                        base: Any = None, device_id: str = '') -> int:
        """记一条待裁决冲突；同一对象已有 pending 记录时复用，避免每次对账刷屏。"""
        local_text = json.dumps(local or {}, ensure_ascii=False, sort_keys=True)
        remote_text = json.dumps(remote or {}, ensure_ascii=False, sort_keys=True)
        base_text = json.dumps(base or {}, ensure_ascii=False, sort_keys=True)
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM conflict_audit WHERE object_key=? AND status='pending'"
                ' ORDER BY id DESC LIMIT 1', (object_key,)
            ).fetchone()
            if row:
                conn.execute(
                    'UPDATE conflict_audit SET kind=?, local_payload=?, remote_payload=?, base_payload=?'
                    ' WHERE id=?',
                    (kind, local_text, remote_text, base_text, row['id']))
                return int(row['id'])
            cur = conn.execute(
                'INSERT INTO conflict_audit'
                '(object_key, kind, local_payload, remote_payload, base_payload, device_id,'
                ' status, created_at) VALUES(?,?,?,?,?,?,?,?)',
                (object_key, kind, local_text, remote_text, base_text, device_id,
                 'pending', time.time()))
            return int(cur.lastrowid)

    def list_conflicts(self, status: str = 'pending', limit: int = 100) -> List[Dict[str, Any]]:
        sql = 'SELECT * FROM conflict_audit'
        args: List[Any] = []
        if status:
            sql += ' WHERE status=?'
            args.append(status)
        sql += ' ORDER BY created_at DESC LIMIT ?'
        args.append(int(limit))
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            for key in ('local_payload', 'remote_payload', 'base_payload'):
                try:
                    item[key] = json.loads(item.get(key) or '{}')
                except Exception:
                    item[key] = {}
            out.append(item)
        return out

    def resolve_conflict(self, conflict_id: int, resolution: str) -> bool:
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "UPDATE conflict_audit SET status='resolved', resolved_at=?, resolution=?"
                ' WHERE id=? AND status=\'pending\'',
                (time.time(), resolution, int(conflict_id)))
        return bool(cur.rowcount)

    def get_conflict(self, conflict_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM conflict_audit WHERE id=?',
                               (int(conflict_id),)).fetchone()
        return dict(row) if row else None

    def enqueue_command(self, device_id: str, cmd_type: str, payload: Dict[str, Any]) -> int:
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                'INSERT INTO sync_commands(device_id, type, payload, status, created_at)'
                ' VALUES(?,?,?,?,?)',
                (device_id or '', cmd_type, json.dumps(payload, ensure_ascii=False, sort_keys=True),
                 'pending', time.time()))
            return int(cur.lastrowid)

    def take_commands(self, device_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_commands WHERE device_id=? AND status IN ('pending','delivered')"
                ' ORDER BY id ASC LIMIT ?', (device_id, int(limit))).fetchall()
            ids = [r['id'] for r in rows]
            if ids:
                conn.executemany(
                    "UPDATE sync_commands SET status='delivered', delivered_at=?"
                    " WHERE id=? AND status='pending'",
                    [(now, i) for i in ids])
        out = []
        for r in rows:
            item = dict(r)
            try:
                item['payload'] = json.loads(item.get('payload') or '{}')
            except Exception:
                item['payload'] = {}
            out.append(item)
        return out

    def ack_command(self, command_id: int, ok: bool, message: str = '') -> bool:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM sync_commands WHERE id=?',
                               (int(command_id),)).fetchone()
            if not row:
                return False
            status = 'acked' if ok else 'failed'
            conn.execute(
                'UPDATE sync_commands SET status=?, result=?, acked_at=? WHERE id=?',
                (status, message[:2000], time.time(), int(command_id)))
            if ok:
                try:
                    payload = json.loads(row['payload'] or '{}')
                except Exception:
                    payload = {}
                cid = payload.get('conflict_id')
                if cid:
                    conn.execute(
                        "UPDATE conflict_audit SET status='resolved', resolved_at=?, resolution=?"
                        " WHERE id=? AND status='pending'",
                        (time.time(), payload.get('resolution') or 'command', int(cid)))
        return True


def _server_secret(config_manager: Any) -> str:
    secret = os.environ.get('CAOS_SYNC_SECRET', '').strip()
    if secret:
        return secret
    try:
        return str((config_manager.get_section('Sync') or {}).get('secret') or '').strip()
    except Exception:
        return ''


def _signed_ok(config_manager: Any, raw: str) -> bool:
    """兼容两套签名：事件用 X-Caos + 整数时间戳，业务请求用 X-Sync + 浮点时间戳。"""
    secret = _server_secret(config_manager)
    if not secret:
        return False
    candidates = [secret]
    try:
        alt = str((config_manager.get_section('Sync') or {}).get('hmac_secret') or '')
        if alt and alt not in candidates:
            candidates.append(alt)
    except Exception:
        pass

    sync_sig = request.headers.get('X-Sync-Signature')
    if sync_sig:
        ts_raw = request.headers.get('X-Sync-Timestamp') or ''
        try:
            if abs(time.time() - float(ts_raw)) > 300:
                return False
        except ValueError:
            return False
        for s in candidates:
            expected = hmac.new(
                s.encode('utf-8'), ts_raw.encode('utf-8') + b'.' + raw.encode('utf-8'),
                hashlib.sha256).hexdigest()
            if hmac.compare_digest(expected, sync_sig):
                return True
        return False

    try:
        ts = int(request.headers.get('X-Caos-Timestamp') or 0)
    except ValueError:
        ts = 0
    return any(verify_signature(s, ts, raw, request.headers.get('X-Caos-Signature') or '')
               for s in candidates)


def init_sync_receiver(app, config_manager, db_path: str,
                       inbox: Optional[SyncInbox] = None) -> SyncInbox:
    """在 Flask app 上挂 ``/api/sync/events`` 与 ``/api/sync/stats``。"""
    store = inbox or SyncInbox(db_path)

    @app.route('/api/sync/events', methods=['POST'])
    def api_sync_events():
        raw = request.get_data(as_text=True)
        try:
            timestamp = int(request.headers.get('X-Caos-Timestamp') or 0)
        except ValueError:
            timestamp = 0
        signature = request.headers.get('X-Caos-Signature') or ''
        secret = _server_secret(config_manager)
        if not secret:
            # 没配密钥就拒绝，避免“谁都能往库里写”
            return jsonify({'message': '服务端未配置 [Sync] secret'}), 503
        if not verify_signature(secret, timestamp, raw, signature):
            return jsonify({'message': '签名校验失败'}), 401
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return jsonify({'message': '请求体不是合法 JSON'}), 400
        events = body.get('events') or []
        if not isinstance(events, list):
            return jsonify({'message': 'events 必须是数组'}), 400
        device_id = str(body.get('device_id') or request.headers.get('X-Caos-Device') or '')
        result = store.accept(device_id, events)
        return jsonify(result)

    @app.route('/api/sync/stats')
    def api_sync_stats():
        from flask import session
        if not session.get('logged_in') and 'user' not in session:
            return jsonify({'message': 'Unauthorized'}), 401
        return jsonify(store.stats())

    @app.route('/api/sync/conflicts', methods=['GET', 'POST'])
    def api_sync_conflicts():
        """POST：端侧上报一条冲突（签名）；GET：后台查看待裁决列表（需登录）。"""
        if request.method == 'GET':
            from flask import session
            if 'user' not in session:
                return jsonify({'message': 'Unauthorized'}), 401
            status = str(request.args.get('status') or 'pending')
            rows = store.list_conflicts(status=status,
                                        limit=int(request.args.get('limit') or 100))
            return jsonify({'status': 'ok', 'data': rows})

        raw = request.get_data(as_text=True)
        if not _server_secret(config_manager):
            return jsonify({'message': '服务端未配置 [Sync] secret'}), 503
        if not _signed_ok(config_manager, raw):
            return jsonify({'message': '签名校验失败'}), 401
        body = json.loads(raw or '{}')
        key = str(body.get('object_key') or '').strip()
        if not key:
            return jsonify({'message': 'object_key 不能为空'}), 400
        cid = store.record_conflict(
            key, str(body.get('kind') or ''), body.get('local'), body.get('remote'),
            body.get('base'), str(body.get('device_id') or ''))
        return jsonify({'status': 'ok', 'id': cid})

    @app.route('/api/sync/conflicts/<int:conflict_id>/resolve', methods=['POST'])
    def api_sync_conflict_resolve(conflict_id: int):
        from flask import session
        if 'user' not in session:
            return jsonify({'message': 'Unauthorized'}), 401
        data = request.get_json(silent=True) or {}
        resolution = str(data.get('resolution') or '')
        row = store.get_conflict(conflict_id)
        if not row:
            return jsonify({'message': '冲突不存在'}), 404
        # 真正要改数据的裁决，下发给边缘执行；执行 ack 后才标 resolved。
        if resolution in ('keep_local', 'use_remote') and row.get('device_id'):
            cmd_id = store.enqueue_command(
                row['device_id'], 'face_conflict_resolve',
                {'conflict_id': int(conflict_id), 'object_key': row['object_key'],
                 'resolution': resolution})
            return jsonify({'status': 'queued', 'command_id': cmd_id})
        ok = store.resolve_conflict(conflict_id, resolution)
        return jsonify({'status': 'ok' if ok else 'ignored'})

    @app.route('/api/sync/commands', methods=['GET'])
    def api_sync_commands():
        """边缘轮询待执行命令（签名）。"""
        raw = request.get_data(as_text=True)
        if not _server_secret(config_manager):
            return jsonify({'message': '服务端未配置 [Sync] secret'}), 503
        if not _signed_ok(config_manager, raw):
            return jsonify({'message': '签名校验失败'}), 401
        device_id = str(request.args.get('device_id') or '').strip()
        if not device_id:
            return jsonify({'message': 'device_id 不能为空'}), 400
        return jsonify({'status': 'ok', 'data': store.take_commands(device_id)})

    @app.route('/api/sync/commands/<int:command_id>/ack', methods=['POST'])
    def api_sync_command_ack(command_id: int):
        raw = request.get_data(as_text=True)
        if not _server_secret(config_manager):
            return jsonify({'message': '服务端未配置 [Sync] secret'}), 503
        if not _signed_ok(config_manager, raw):
            return jsonify({'message': '签名校验失败'}), 401
        body = json.loads(raw or '{}')
        ok = store.ack_command(command_id, bool(body.get('ok')),
                               str(body.get('message') or ''))
        return jsonify({'status': 'ok' if ok else 'not_found'})

    @app.route('/api/sync/settings', methods=['GET', 'POST'])
    def api_sync_settings():
        """首次登录后的云边配置：读写 config.ini [Sync]，密钥只回显是否已配置。"""
        if request.method == 'POST':
            data = request.get_json(silent=True) or {}
            values = {}
            if any(key in data for key in ('scheme', 'host', 'port')):
                try:
                    values['endpoint'] = _build_sync_endpoint(
                        data.get('scheme') or 'http',
                        data.get('host'),
                        data.get('port'),
                        data.get('path') or SYNC_EVENTS_PATH,
                    )
                except ValueError as exc:
                    return jsonify({'message': str(exc)}), 400
            elif data.get('endpoint'):
                values['endpoint'] = str(data['endpoint']).strip()
            for key in ('device_id',):
                if key in data and str(data[key]).strip():
                    values[key] = str(data[key]).strip()
            if data.get('generate_secret'):
                values['secret'] = data.get('secret') or secrets.token_hex(24)
            elif data.get('secret'):
                values['secret'] = str(data['secret'])
            if values:
                config_manager.set_section('Sync', values)
        section = config_manager.get_section('Sync') or {}
        secret = str(section.get('secret') or '')
        endpoint = str(section.get('endpoint') or '').strip()
        parts = _sync_endpoint_parts(endpoint)
        if not endpoint:
            endpoint = _build_sync_endpoint(
                parts['scheme'], parts['host'], parts['port'], parts['path'])
        return jsonify({
            'endpoint': endpoint,
            'scheme': parts['scheme'],
            'host': parts['host'],
            'port': parts['port'],
            'path': parts['path'],
            'device_id': section.get('device_id') or '',
            'has_secret': bool(secret),
            'secret_hint': (secret[:6] + '…') if secret else '',
            'inbox': store.stats(limit=1),
        })

    return store

