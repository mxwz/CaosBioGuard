"""云边同步加固：Outbox + HMAC + 幂等键 + 指数退避。

设计目标（对应审计结论）：
- 边缘端不再直接 ``requests.post`` 云端，而是先落本地 outbox，断网可恢复；
- 每条事件带 ``idempotency_key``，云端按 key 去重，重放安全；
- 请求体与时间戳做 HMAC-SHA256，防篡改/重放；
- 失败按指数退避 + 抖动重排，避免雪崩；
- 批量为单位确认，成功才标记 acked，保留审计记录。

云端只需实现 ``POST /api/sync/events``：校验签名、按 idempotency_key 去重、
返回 ``{"accepted": [...], "duplicates": [...]}``。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import re
import sqlite3
from contextlib import contextmanager
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


def canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def sign_payload(secret: str, timestamp: int, body: str) -> str:
    message = f'{timestamp}.{body}'.encode('utf-8')
    return hmac.new(secret.encode('utf-8'), message, hashlib.sha256).hexdigest()


def verify_signature(secret: str, timestamp: int, body: str, signature: str,
                     max_skew: int = 300) -> bool:
    if abs(int(time.time()) - int(timestamp)) > max_skew:
        return False
    return hmac.compare_digest(sign_payload(secret, timestamp, body), signature or '')


# ---------------------------------------------------------------------------
# V2 防重放请求签名：绑定 HTTP 方法 + 路径 + 规范化 query + body 哈希 + 一次性 nonce。
# 旧 V1 只签 ``timestamp.body``，GET/DELETE 的 query/path（如 device_id、人脸姓名、命令 id）
# 不在签名内，抓到一个签名可在 300s 窗口内篡改参数或跨接口重放；因此 V2 默认强制，
# 仅当显式配置 allow_legacy_signature=true 时才临时接受 V1（默认关闭，防降级）。
# ---------------------------------------------------------------------------

_NONCE_RE = re.compile(r'^[A-Za-z0-9_-]{8,128}$')
_NONCE_DB_READY: set = set()
_NONCE_DB_LOCK = threading.Lock()


def canonical_request_target(url_or_path: str, path_decoded: bool = False) -> str:
    """返回规范化 ``path?query``：路径百分号编码、query 按 (键,值) 排序并统一编码。

    ``path_decoded=True`` 用于服务端传入已解码的 ``request.path``（直接 quote）；
    ``False`` 用于客户端传入已编码的完整 URL（先 unquote 再 quote，二者结果字节级一致）。
    """
    raw = str(url_or_path or '').strip()
    parts = urllib.parse.urlsplit(raw)
    raw_path = parts.path or '/'
    if not raw_path.startswith('/'):
        raw_path = '/' + raw_path
    decoded_path = raw_path if path_decoded else urllib.parse.unquote(raw_path)
    path = urllib.parse.quote(decoded_path, safe='/')
    if parts.query:
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        pairs.sort(key=lambda kv: (kv[0], kv[1]))
        encoded = urllib.parse.urlencode(pairs)
        if encoded:
            return f'{path}?{encoded}'
    return path


def _to_body_bytes(body: Any) -> bytes:
    if body is None:
        return b''
    if isinstance(body, bytes):
        return body
    if isinstance(body, bytearray):
        return bytes(body)
    if isinstance(body, str):
        return body.encode('utf-8')
    return bytes(body)


def build_v2_signature(secret: str, method: str, url_or_path: str,
                       timestamp: Any, body: Any, *, path_decoded: bool = False) -> str:
    """计算 V2 HMAC-SHA256（十六进制字符串）。"""
    ts_str = str(int(float(timestamp)))
    body_sha = hashlib.sha256(_to_body_bytes(body)).hexdigest()
    target = canonical_request_target(url_or_path, path_decoded=path_decoded)
    material = '\n'.join(('CAOS-SYNC-V2', str(method or 'GET').upper(),
                          target, ts_str, body_sha))
    return hmac.new(str(secret or '').encode('utf-8'),
                    material.encode('utf-8'), hashlib.sha256).hexdigest()


def sync_auth_headers(secret: str, method: str, url_or_path: str, body: Any = b'',
                      *, style: str = 'sync', timestamp: Any = None,
                      nonce: Optional[str] = None) -> Dict[str, str]:
    """构造 V2 签名头；``style='sync'`` 用 X-Sync-*，``style='caos'`` 用 X-Caos-*。"""
    ts = str(int(time.time())) if timestamp is None else str(int(float(timestamp)))
    nonce = nonce or uuid.uuid4().hex
    sig = build_v2_signature(secret, method, url_or_path, ts, body)
    if style == 'caos':
        return {
            'X-Caos-Timestamp': ts,
            'X-Caos-Signature': sig,
            'X-Caos-Version': '2',
            'X-Sync-Nonce': nonce,
            'X-Caos-Nonce': nonce,
        }
    return {
        'X-Sync-Timestamp': ts,
        'X-Sync-Signature': sig,
        'X-Sync-Version': '2',
        'X-Sync-Nonce': nonce,
    }


def default_nonce_db_path() -> str:
    explicit = os.environ.get('CAOS_NONCE_DB', '').strip()
    if explicit:
        return explicit
    env_dir = os.environ.get('CAOS_DATA_DIR', '').strip()
    if env_dir:
        return os.path.join(env_dir, 'sync_nonces.db')
    from biometrics.paths import data_dir
    return os.path.join(str(data_dir()), 'sync_nonces.db')


class NonceStore:
    """基于 SQLite 的一次性 nonce 占用表：跨线程、跨进程、重启后窗口内均不可重放。"""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or default_nonce_db_path()

    def _ensure(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.db_path)) or '.'
        os.makedirs(parent, exist_ok=True)
        if self.db_path in _NONCE_DB_READY:
            return
        with _NONCE_DB_LOCK:
            if self.db_path in _NONCE_DB_READY:
                return
            conn = sqlite3.connect(self.db_path, timeout=10)
            try:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute(
                    'CREATE TABLE IF NOT EXISTS sync_nonces ('
                    ' nonce TEXT PRIMARY KEY, expires_at REAL NOT NULL)'
                )
                conn.commit()
            finally:
                conn.close()
            _NONCE_DB_READY.add(self.db_path)

    def claim(self, nonce: str, ttl: float = 360.0) -> bool:
        """原子占用一个 nonce；若该 nonce 在有效期内已使用过则返回 False。"""
        nonce = str(nonce or '').strip()
        if not _NONCE_RE.match(nonce):
            return False
        self._ensure()
        now = time.time()
        conn = sqlite3.connect(self.db_path, timeout=10)
        try:
            with conn:
                conn.execute('DELETE FROM sync_nonces WHERE expires_at<?', (now,))
                try:
                    conn.execute(
                        'INSERT INTO sync_nonces(nonce, expires_at) VALUES(?,?)',
                        (nonce, now + max(60.0, float(ttl))),
                    )
                except sqlite3.IntegrityError:
                    return False
            return True
        except sqlite3.Error:
            # 数据库异常时 fail-closed（拒绝无法证明唯一性的请求），绝不静默放行重放
            return False
        finally:
            conn.close()


def allow_legacy_signature(config_manager: Any = None) -> bool:
    """默认 False（只接受 V2）；显式设置环境变量或 ``[Sync] allow_legacy_signature`` 才临时兼容旧客户端。"""
    env = os.environ.get('CAOS_SYNC_ALLOW_LEGACY', '').strip().lower()
    if env in ('1', 'true', 'yes', 'on'):
        return True
    if env in ('0', 'false', 'no', 'off'):
        return False
    if config_manager is not None:
        try:
            raw = str((config_manager.get_section('Sync') or {}).get(
                'allow_legacy_signature', '') or '').strip().lower()
            if raw in ('1', 'true', 'yes', 'on'):
                return True
        except Exception:
            pass
    return False


def _candidate_secret_list(secret_or_list: Any) -> List[str]:
    if isinstance(secret_or_list, (list, tuple, set)):
        raw_items = list(secret_or_list)
    else:
        raw_items = [secret_or_list]
    out: List[str] = []
    for item in raw_items:
        val = str(item or '').strip()
        if val and val not in out:
            out.append(val)
    return out


def verify_request_signature(secret_or_list: Any, method: str, url_or_path: str,
                             body: Any, headers: Any, *,
                             allow_legacy: bool = False,
                             nonce_store: Optional[NonceStore] = None,
                             max_skew: int = 300,
                             path_decoded: bool = False) -> Tuple[bool, str]:
    """统一校验 X-Sync-* 或 X-Caos-* 请求签名（默认强制 V2 + nonce 防重放）。

    安全性细节：nonce 只有在 HMAC 与时间窗校验通过后才写入占用表，
    外部伪造请求无法抢先烧掉合法客户端即将使用的 nonce。
    """
    if secret_or_list is None or (
            isinstance(secret_or_list, str) and not secret_or_list.strip()):
        return False, '服务端未配置同步密钥'
    candidates = _candidate_secret_list(secret_or_list)
    if not candidates:
        return False, '服务端未配置同步密钥'

    sync_sig = headers.get('X-Sync-Signature') or ''
    caos_sig = headers.get('X-Caos-Signature') or ''
    if sync_sig:
        prefix = 'X-Sync'
        signature = sync_sig
    elif caos_sig:
        prefix = 'X-Caos'
        signature = caos_sig
    else:
        return False, '缺少签名头'

    ts_raw = str(headers.get(f'{prefix}-Timestamp') or '').strip()
    ver = str(headers.get(f'{prefix}-Version') or '').strip()
    if prefix == 'X-Caos' and not ver:
        ver = str(headers.get('X-Sync-Version') or '').strip()
    nonce = str(headers.get('X-Sync-Nonce') or headers.get('X-Caos-Nonce') or '').strip()

    try:
        ts_val = float(ts_raw)
    except (TypeError, ValueError):
        return False, '时间戳格式非法'

    is_v2 = (ver == '2') or bool(nonce) or (not ver and not allow_legacy)
    if ver and ver != '2':
        return False, f'不支持的签名版本: {ver}'

    if is_v2:
        if abs(time.time() - ts_val) > max_skew:
            return False, '时间戳超出允许窗口'
        if not _NONCE_RE.match(nonce):
            return False, '缺少合法 nonce 或 nonce 格式非法'
        matched_secret = None
        for sec in candidates:
            expected = build_v2_signature(sec, method, url_or_path, ts_raw, body,
                                          path_decoded=path_decoded)
            if hmac.compare_digest(expected, signature):
                matched_secret = sec
                break
        if matched_secret is None:
            return False, '签名不匹配（V2）'
        ns = nonce_store or NonceStore()
        if not ns.claim(nonce, ttl=max_skew + 60.0):
            return False, '重放请求已拒绝（nonce 已被使用或不可用）'
        return True, 'ok'

    # legacy V1：默认不进入此处（allow_legacy=True 才放开）
    if abs(time.time() - ts_val) > max_skew:
        return False, '时间戳超出允许窗口'
    body_bytes = _to_body_bytes(body)
    legacy_payload = ts_raw.encode('utf-8') + b'.' + body_bytes
    for sec in candidates:
        expected = hmac.new(sec.encode('utf-8'), legacy_payload, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, signature):
            return True, 'legacy-ok'
    return False, '签名不匹配（legacy）'


def verify_device_signature_headers(headers: Any, max_skew: int = 300) -> Tuple[bool, str]:
    """校验请求上的 Ed25519 设备签名头（证明持有该 X-Device-UID 对应私钥）。"""
    uid = str(headers.get('X-Device-UID') or '').strip()
    pubkey = str(headers.get('X-Device-PubKey') or '').strip()
    ts = str(headers.get('X-Device-Timestamp') or '').strip()
    sig = str(headers.get('X-Device-Signature') or '').strip()
    if not uid or not pubkey or not ts or not sig:
        return False, '设备签名头不完整'
    try:
        if abs(time.time() - float(ts)) > max_skew:
            return False, '设备签名时间戳过期'
        import base64
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        raw_key = base64.b64decode(pubkey, validate=True)
        public = Ed25519PublicKey.from_public_bytes(raw_key)
        sig_ver = str(headers.get('X-Device-SigVer') or '').strip()
        if sig_ver == '2':
            # v2 签名绑定机器指纹、主板哈希与旧指纹候选：防止明文头伪造触发指纹自动迁移
            hw = str(headers.get('X-Device-Hardware') or '').strip()
            board = str(headers.get('X-Device-Board') or '').strip()
            hw_alt = str(headers.get('X-Device-Hardware-Alt') or '').strip()
            msg = f'v2.{uid}.{ts}.{hw}.{board}.{hw_alt}.'.encode('utf-8')
        else:
            msg = f'{uid}.{ts}.'.encode('utf-8')
        public.verify(base64.b64decode(sig, validate=True), msg)
        return True, 'ok'
    except Exception:
        return False, '设备签名校验失败'


@dataclass
class SyncConfig:
    endpoint: str = ''
    secret: str = ''
    device_id: str = 'edge'
    batch_size: int = 20
    max_attempts: int = 8
    base_delay: float = 2.0
    timeout: float = 8.0

    @classmethod
    def from_config(cls, config_manager: Any, default_device: str = 'edge') -> 'SyncConfig':
        try:
            section = config_manager.get_section('Sync') or {}
        except Exception:
            section = {}
        return cls(
            endpoint=str(section.get('endpoint') or ''),
            secret=str(section.get('secret') or ''),
            device_id=str(section.get('device_id') or default_device),
            batch_size=max(1, int(section.get('batch_size') or 20)),
            max_attempts=max(1, int(section.get('max_attempts') or 8)),
            base_delay=max(0.5, float(section.get('base_delay') or 2.0)),
            timeout=max(1.0, float(section.get('timeout') or 8.0)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {'endpoint': self.endpoint, 'device_id': self.device_id,
                'batch_size': self.batch_size, 'max_attempts': self.max_attempts,
                'base_delay': self.base_delay, 'timeout': self.timeout,
                'has_secret': bool(self.secret)}


class SyncOutbox:
    """SQLite 持久化 outbox；线程安全，进程重启不丢。"""

    def __init__(self, db_path: str = './dd/sync_outbox.db'):
        from .paths import resolve_store_db_path
        self.db_path = resolve_store_db_path(db_path)
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)) or '.', exist_ok=True)
        with self._conn() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS sync_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                payload TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_at REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                acked_at REAL
            )''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_outbox_status ON sync_outbox(status, next_at)')

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def enqueue(self, event_type: str, payload: Dict[str, Any],
                key: Optional[str] = None) -> str:
        key = key or f'{event_type}:{uuid.uuid4().hex}'
        with self._lock, self._conn() as conn:
            existing = conn.execute('SELECT id FROM sync_outbox WHERE idempotency_key=?', (key,)).fetchone()
            if existing:
                return key
            conn.execute(
                'INSERT INTO sync_outbox(event_type,payload,idempotency_key,created_at) VALUES(?,?,?,?)',
                (event_type, canonical_json(payload), key, time.time()),
            )
        return key

    def pending(self, limit: int = 20, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = time.time() if now is None else now
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_outbox WHERE status IN ('pending','retry') AND next_at<=? "
                'ORDER BY id ASC LIMIT ?', (now, limit)
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_acked(self, keys: List[str]) -> int:
        if not keys:
            return 0
        with self._lock, self._conn() as conn:
            n = 0
            for key in keys:
                cur = conn.execute(
                    "UPDATE sync_outbox SET status='acked', acked_at=? WHERE idempotency_key=?",
                    (time.time(), key),
                )
                n += cur.rowcount
        return n

    def mark_retry(self, key: str, error: str, next_at: float, max_attempts: int) -> str:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT attempts FROM sync_outbox WHERE idempotency_key=?', (key,)).fetchone()
            attempts = int(row['attempts'] if row else 0) + 1
            status = 'dead' if attempts >= max_attempts else 'retry'
            conn.execute(
                'UPDATE sync_outbox SET attempts=?, status=?, next_at=?, last_error=? WHERE idempotency_key=?',
                (attempts, status, next_at, error[:500], key),
            )
        return status

    def mark_deferred(self, key: str, error: str, next_at: float) -> None:
        """传输失败或对端 4xx/5xx 暂拒的可恢复重试：累加 attempts 供指数退避增长，但绝不转 dead。

        断网、云端重启、设备审批暂挂、密钥轮换或策略变更都可能导致持续拒绝；一旦误判 dead，
        通行/考勤事件就会永久不再上报。只有业务端明确丢弃的事件才应进入 dead 状态。
        """
        with self._lock, self._conn() as conn:
            conn.execute(
                "UPDATE sync_outbox SET attempts=attempts+1, status='retry', next_at=?, last_error=? WHERE idempotency_key=?",
                (next_at, error[:500], key),
            )

    def stats(self) -> Dict[str, int]:
        with self._lock, self._conn() as conn:
            rows = conn.execute('SELECT status, COUNT(*) AS n FROM sync_outbox GROUP BY status').fetchall()
        return {r['status']: int(r['n']) for r in rows}

    def dead_letters(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_outbox WHERE status='dead' ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]


Transport = Callable[[str, str, Dict[str, str], float], Dict[str, Any]]


def _urllib_transport(url: str, body: str, headers: Dict[str, str], timeout: float) -> Dict[str, Any]:
    req = urllib.request.Request(url, data=body.encode('utf-8'), headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode('utf-8')
    return json.loads(raw) if raw else {}


class SyncClient:
    """把 outbox 批量推送到云端；可注入 transport 便于测试。"""

    def __init__(self, config: SyncConfig, outbox: SyncOutbox,
                 transport: Optional[Transport] = None):
        self.config = config
        self.outbox = outbox
        self.transport = transport or _urllib_transport

    def _next_at(self, attempts: int) -> float:
        delay = min(self.config.base_delay * (2 ** max(attempts - 1, 0)), 3600.0)
        return time.time() + delay + random.uniform(0, delay * 0.3)

    def flush(self, limit: Optional[int] = None) -> Dict[str, Any]:
        limit = limit or self.config.batch_size
        items = self.outbox.pending(limit)
        if not items:
            return {'sent': 0, 'acked': 0, 'failed': 0, 'duplicates': 0}
        if not self.config.endpoint or not self.config.secret:
            return {'sent': 0, 'acked': 0, 'failed': 0, 'error': '缺少 [Sync] endpoint/secret'}

        events = [{'idempotency_key': it['idempotency_key'],
                   'type': it['event_type'],
                   'payload': json.loads(it['payload']),
                   'created_at': it['created_at']} for it in items]
        envelope = {'device_id': self.config.device_id, 'events': events,
                    'sent_at': time.time()}
        body = canonical_json(envelope)
        headers = {
            'Content-Type': 'application/json; charset=utf-8',
            'X-Caos-Device': self.config.device_id,
            **sync_auth_headers(self.config.secret, 'POST', self.config.endpoint,
                                body.encode('utf-8'), style='caos'),
        }
        # 设备名单启用 device_guard 后，已登记设备必须携带 Ed25519 设备私钥签名头（X-Device-*），
        # 仅靠共享 HMAC 会被判 legacy 未带私钥签名而返回 403（生产实测导致 access 通行事件被误杀为 dead）。
        try:
            from managers import local_edge_device_headers
            dev_headers = local_edge_device_headers() or {}
            if isinstance(dev_headers, dict):
                headers.update(dev_headers)
        except Exception:
            pass
        try:
            result = self.transport(self.config.endpoint, body, headers, self.config.timeout)
        except Exception as exc:
            import urllib.error
            is_policy_reject = isinstance(exc, urllib.error.HTTPError) and 400 <= int(exc.code or 0) < 500
            for it in items:
                if is_policy_reject:
                    # 4xx 策略拒绝：固定较慢重试（60s~900s），不触发指数暴涨，恢复审批/密钥后自动续传
                    delay = min(900.0, max(60.0, self.config.base_delay * (2 ** min(int(it['attempts']), 5))))
                    next_at = time.time() + delay
                    err_msg = f'HTTP {int(exc.code)} policy reject: {str(exc)[:200]}'
                else:
                    # 断网/超时/5xx：指数退避（封顶 1 小时），始终可恢复，绝不转 dead 丢数据
                    next_at = self._next_at(int(it['attempts']) + 1)
                    err_msg = str(exc)
                self.outbox.mark_deferred(it['idempotency_key'], err_msg, next_at)
            return {'sent': 0, 'acked': 0, 'failed': len(items), 'error': str(exc)}

        accepted = result.get('accepted') or []
        duplicates = result.get('duplicates') or []
        acked = self.outbox.mark_acked(list(accepted)) if accepted else 0
        if duplicates:
            self.outbox.mark_acked(list(duplicates))
        failed = len(items) - len(accepted) - len(duplicates)
        if failed > 0:
            for it in items:
                if it['idempotency_key'] not in accepted and it['idempotency_key'] not in duplicates:
                    self.outbox.mark_deferred(it['idempotency_key'], '云端未确认',
                                              self._next_at(int(it['attempts']) + 1))
        return {'sent': len(items), 'acked': acked, 'failed': max(failed, 0),
                'duplicates': len(duplicates)}
