"""云边同步的接收端：``POST /api/sync/events``。

配套 ``biometrics/sync.py`` 的客户端：
- 校验 ``X-Caos-Timestamp`` + ``X-Caos-Signature``（HMAC-SHA256，默认 ±300s）；
- 按 ``idempotency_key`` 幂等入库，重放只计 duplicate；
- 事件落本地 SQLite（默认 ``dd/sync_inbox.db``），供管理后台查询与后续上云。

设计取舍：接收端只做“收下 + 去重 + 可查”，不在请求里做业务副作用，
避免云端抖动把端侧卡住；业务处理由后台任务读 inbox 完成。
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from flask import jsonify, request

from biometrics.sync import verify_signature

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
'''


class SyncInbox:
    """接收端存储；线程安全，WAL 模式，读多写少。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)) or '.', exist_ok=True)
        self._lock = threading.RLock()
        with self._conn() as conn:
            conn.executescript(_SCHEMA)

    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        return conn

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


def _server_secret(config_manager: Any) -> str:
    secret = os.environ.get('CAOS_SYNC_SECRET', '').strip()
    if secret:
        return secret
    try:
        return str((config_manager.get_section('Sync') or {}).get('secret') or '').strip()
    except Exception:
        return ''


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
        return jsonify(store.stats())

    @app.route('/api/sync/settings', methods=['GET', 'POST'])
    def api_sync_settings():
        """首次登录后的云边配置：读写 config.ini [Sync]，密钥只回显是否已配置。"""
        if request.method == 'POST':
            data = request.get_json(silent=True) or {}
            values = {}
            for key in ('endpoint', 'device_id'):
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
        return jsonify({
            'endpoint': section.get('endpoint') or '',
            'device_id': section.get('device_id') or '',
            'has_secret': bool(secret),
            'secret_hint': (secret[:6] + '…') if secret else '',
            'inbox': store.stats(limit=1),
        })

    return store
