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
import logging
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

logger = logging.getLogger(__name__)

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

    def get_command(self, command_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM sync_commands WHERE id=?',
                               (int(command_id),)).fetchone()
        if not row:
            return None
        item = dict(row)
        try:
            item['payload'] = json.loads(item.get('payload') or '{}')
        except Exception:
            item['payload'] = {}
        return item

    def take_commands(self, device_id: Any, limit: int = 20) -> List[Dict[str, Any]]:
        now = time.time()
        if isinstance(device_id, (list, tuple, set)):
            labels = []
            for d in device_id:
                s = str(d or '').strip()
                if s and s not in labels:
                    labels.append(s)
        else:
            s = str(device_id or '').strip()
            labels = [s] if s else []
        if not labels:
            return []
        placeholders = ','.join('?' for _ in labels)
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM sync_commands WHERE device_id IN ({placeholders})"
                " AND status IN ('pending','delivered') ORDER BY id ASC LIMIT ?",
                (*labels, int(limit))).fetchall()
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

    def ack_command(self, command_id: int, ok: bool, message: str = '',
                    device_id: Any = None) -> bool:
        """确认命令执行结果。

        ``device_id`` 传入 str 或标签集合时，强制校验该命令确实属于这些标签：
        非本设备命令直接返回 False，绝不更新命令状态，也绝不把其关联冲突标为 resolved。
        """
        allowed = None
        if device_id is not None:
            raw_list = device_id if isinstance(device_id, (list, tuple, set)) else [device_id]
            allowed = [str(d).strip() for d in raw_list if str(d or '').strip()]
            if not allowed:
                return False
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM sync_commands WHERE id=?',
                               (int(command_id),)).fetchone()
            if not row:
                return False
            if allowed is not None and str(row['device_id'] or '') not in allowed:
                return False
            status = 'acked' if ok else 'failed'
            # 认知运行时远端麦克风听写：仅 mind.live.listen 命令允许携带短音频（上限约 400 KB base64），
            # 其余命令仍保持 2000 字符上限，避免普通命令回执被滥用撑大数据库。
            try:
                cmd_type = str(row['type'] or '')
            except Exception:  # noqa: BLE001
                cmd_type = ''
            result_limit = 400000 if cmd_type == 'mind.live.listen' else 2000
            result_text = str(message or '')[:result_limit]
            if allowed is None:
                cur = conn.execute(
                    'UPDATE sync_commands SET status=?, result=?, acked_at=? WHERE id=?',
                    (status, result_text, time.time(), int(command_id)))
            else:
                placeholders = ','.join('?' for _ in allowed)
                cur = conn.execute(
                    f'UPDATE sync_commands SET status=?, result=?, acked_at=? WHERE id=? AND device_id IN ({placeholders})',
                    (status, result_text, time.time(), int(command_id), *allowed))
            if not cur.rowcount:
                return False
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


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _admin_session_ok() -> tuple[bool, int]:
    from flask import session
    from web_admin.device_guard import is_admin_session
    if not session.get('logged_in') and 'user' not in session:
        return False, 401
    if not is_admin_session(session, _project_root()):
        return False, 403
    return True, 200


def _verify_sync_signature(config_manager: Any) -> tuple[bool, str]:
    from biometrics.sync import allow_legacy_signature, verify_request_signature
    from web_admin.device_guard import secret_candidates
    raw_body = request.get_data(cache=True)
    raw_q = request.query_string.decode('utf-8', errors='replace') if request.query_string else ''
    target = request.path + (f'?{raw_q}' if raw_q else '')
    return verify_request_signature(
        secret_candidates(config_manager), request.method, target, raw_body,
        request.headers, allow_legacy=allow_legacy_signature(config_manager),
        path_decoded=True)


def _has_any_secret(config_manager: Any) -> bool:
    from web_admin.device_guard import secret_candidates
    return bool(secret_candidates(config_manager))


def _edge_split_ini_target(config_manager: Any) -> Optional[str]:
    """返回需要同步写回的 ``edge.ini`` 路径（仅当真实分体运行、含 edge 角色且与 config_manager 不同文件）。"""
    if str(os.environ.get('CAOS_RUNTIME_SPLIT_INI') or '').strip() != '1':
        return None
    services = str(os.environ.get('CAOS_NODE_SERVICES') or '').strip()
    roles = {s.strip().lower() for s in services.split(',') if s.strip()}
    if roles and 'edge' not in roles:
        return None
    try:
        from config_paths import edge_config_path
        ep = os.path.realpath(str(edge_config_path()))
        cp = os.path.realpath(str(getattr(config_manager, 'config_path', '') or ''))
        if os.path.exists(ep) and ep != cp:
            return ep
    except Exception:
        pass
    return None


def _write_edge_ini_sync(edge_ini: str, values: Dict[str, Any]) -> None:
    """原子更新 edge.ini 的 [Sync] 指定键，保留其他所有节和键。"""
    import configparser
    parser = configparser.ConfigParser()
    parser.read(edge_ini, encoding='utf-8')
    if not parser.has_section('Sync'):
        parser.add_section('Sync')
    for k, v in values.items():
        parser.set('Sync', k, str(v))
    tmp = edge_ini + '.sync_tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        parser.write(fh)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, edge_ini)


def _signed_ok(config_manager: Any, raw: str = '') -> bool:
    """统一 V2 验签（兼容 X-Sync-* 与 X-Caos-*，绑定方法、路径/query、body、nonce）。"""
    ok, _reason = _verify_sync_signature(config_manager)
    return bool(ok)


def init_sync_receiver(app, config_manager, db_path: str,
                       inbox: Optional[SyncInbox] = None) -> SyncInbox:
    """在 Flask app 上挂 ``/api/sync/events`` 与 ``/api/sync/stats``。"""
    store = inbox or SyncInbox(db_path)

    @app.route('/api/sync/events', methods=['POST'])
    def api_sync_events():
        raw = request.get_data(as_text=True)
        if not _has_any_secret(config_manager):
            # 没配密钥就拒绝，避免“谁都能往库里写”
            return jsonify({'message': '服务端未配置 [Sync] secret'}), 503
        ok_sig, sig_reason = _verify_sync_signature(config_manager)
        if not ok_sig:
            return jsonify({'message': f'签名校验失败：{sig_reason}'}), 401
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return jsonify({'message': '请求体不是合法 JSON'}), 400
        events = body.get('events') or []
        if not isinstance(events, list):
            return jsonify({'message': 'events 必须是数组'}), 400
        body_dev = str(body.get('device_id') or '').strip()
        hdr_dev = str(request.headers.get('X-Caos-Device') or '').strip()
        if body_dev and hdr_dev and body_dev != hdr_dev:
            return jsonify({'message': 'body.device_id 与 X-Caos-Device 不一致'}), 400
        device_id = body_dev or hdr_dev
        if not device_id:
            return jsonify({'message': 'device_id 不能为空'}), 400
        from web_admin.device_guard import check_sync_operation
        ok_dev, st, msg, info = check_sync_operation(
            request, purpose='events', device_id_param=device_id)
        if not ok_dev:
            return jsonify({'message': msg}), st
        device_id = str(info.get('effective_device_id') or device_id)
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
            ok_admin, admin_st = _admin_session_ok()
            if not ok_admin:
                return jsonify({'message': '需要管理员权限' if admin_st == 403 else 'Unauthorized'}), admin_st
            status = str(request.args.get('status') or 'pending')
            rows = store.list_conflicts(status=status,
                                        limit=int(request.args.get('limit') or 100))
            return jsonify({'status': 'ok', 'data': rows})

        raw = request.get_data(as_text=True)
        if not _has_any_secret(config_manager):
            return jsonify({'message': '服务端未配置 [Sync] secret'}), 503
        if not _signed_ok(config_manager, raw):
            return jsonify({'message': '签名校验失败'}), 401
        try:
            body = json.loads(raw or '{}')
        except json.JSONDecodeError:
            return jsonify({'message': '请求体不是合法 JSON'}), 400
        if not isinstance(body, dict):
            return jsonify({'message': '请求体必须是 JSON 对象'}), 400
        key = str(body.get('object_key') or '').strip()
        if not key:
            return jsonify({'message': 'object_key 不能为空'}), 400
        conflict_dev = str(body.get('device_id') or '').strip()
        if not conflict_dev:
            return jsonify({'message': 'device_id 不能为空'}), 400
        from web_admin.device_guard import check_sync_operation
        ok_dev, st, msg, info = check_sync_operation(
            request, purpose='conflict', device_id_param=conflict_dev)
        if not ok_dev:
            return jsonify({'message': msg}), st
        conflict_dev = str(info.get('effective_device_id') or conflict_dev)
        cid = store.record_conflict(
            key, str(body.get('kind') or ''), body.get('local'), body.get('remote'),
            body.get('base'), conflict_dev)
        return jsonify({'status': 'ok', 'id': cid})

    @app.route('/api/sync/conflicts/<int:conflict_id>/resolve', methods=['POST'])
    def api_sync_conflict_resolve(conflict_id: int):
        ok_admin, admin_st = _admin_session_ok()
        if not ok_admin:
            return jsonify({'message': '需要管理员权限（普通员工不能下发人脸删除/裁决命令）' if admin_st == 403 else 'Unauthorized'}), admin_st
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
        """边缘轮询待执行命令（HMAC V2 + 已审批设备 Ed25519 私钥签名 + 归属校验）。"""
        raw = request.get_data(as_text=True)
        if not _has_any_secret(config_manager):
            return jsonify({'message': '服务端未配置 [Sync] secret'}), 503
        if not _signed_ok(config_manager, raw):
            return jsonify({'message': '签名校验失败'}), 401
        from web_admin.device_guard import check_sync_operation
        ok_dev, st, msg, info = check_sync_operation(
            request, purpose='commands', device_id_param=request.args.get('device_id'))
        if not ok_dev:
            return jsonify({'message': msg}), st
        device_id = str(info.get('effective_device_id') or '').strip()
        allowed = info.get('allowed_device_ids') or ([device_id] if device_id else [])
        if not allowed:
            return jsonify({'message': 'device_id 不能为空'}), 400
        return jsonify({'status': 'ok', 'data': store.take_commands(allowed)})

    @app.route('/api/sync/commands/<int:command_id>/ack', methods=['POST'])
    def api_sync_command_ack(command_id: int):
        raw = request.get_data(as_text=True)
        if not _has_any_secret(config_manager):
            return jsonify({'message': '服务端未配置 [Sync] secret'}), 503
        if not _signed_ok(config_manager, raw):
            return jsonify({'message': '签名校验失败'}), 401
        try:
            body = json.loads(raw or '{}')
        except json.JSONDecodeError:
            return jsonify({'message': '请求体不是合法 JSON'}), 400
        if not isinstance(body, dict):
            return jsonify({'message': '请求体必须是 JSON 对象'}), 400
        from web_admin.device_guard import check_sync_operation
        ok_dev, st, msg, info = check_sync_operation(
            request, purpose='ack', device_id_param=(request.args.get('device_id') or body.get('device_id')))
        if not ok_dev:
            return jsonify({'message': msg}), st
        ok = store.ack_command(command_id, bool(body.get('ok')),
                               str(body.get('message') or ''),
                               device_id=info.get('allowed_device_ids'))
        return jsonify({'status': 'ok' if ok else 'not_found'})

    @app.route('/api/sync/settings', methods=['GET', 'POST'])
    def api_sync_settings():
        """云边同步配置读写：仅管理员可读改（普通员工/匿名一律拒绝，防篡改 endpoint/secret/device_id）。"""
        ok_admin, admin_st = _admin_session_ok()
        if not ok_admin:
            return jsonify({'message': '需要管理员权限' if admin_st == 403 else 'Unauthorized'}), admin_st
        edge_ini = _edge_split_ini_target(config_manager)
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
                if edge_ini:
                    try:
                        _write_edge_ini_sync(edge_ini, values)
                    except Exception as exc:
                        return jsonify({'message': f'写入 edge.ini 失败：{exc}'}), 500

        section = config_manager.get_section('Sync') or {}
        if edge_ini:
            # 纯边缘节点 Qt 读 edge.ini：后台展示以 edge.ini 当前生效配置为准
            try:
                import configparser
                parser = configparser.ConfigParser()
                parser.read(edge_ini, encoding='utf-8')
                edge_sec = dict(parser.items('Sync')) if parser.has_section('Sync') else {}
                merged = dict(section)
                merged.update(edge_sec)
                section = merged
            except Exception:
                pass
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

