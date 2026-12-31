"""动态码 2FA（TOTP，RFC 6238）凭据存储与校验。

- 兼容 Microsoft Authenticator、Google Authenticator 等标准身份验证器：
  HMAC-SHA1 / 6 位数字 / 30 秒周期，``otpauth://totp/...`` 导入 URI；
- 每名人员一条凭据（存于 ``biometrics.db`` 独立表 ``bio_totp_credentials``），
  密钥经 ``BioTemplateStore.cipher``（Fernet）加密落库，任何列表/状态接口不返回密钥；
- 绑定分两步：``begin_enroll`` 生成待确认密钥并返回二维码 URI/手动密钥，
  ``confirm_enroll`` 校验身份验证器当前 6 位码后才转正；未确认期间不影响旧凭据；
- 防重放：认证成功后记录已使用的 TOTP 时间步 ``last_used_step``，同一 30 秒窗口的码
  不能第二次通过（含提交前后相邻窗口的容忍校验）；
- 防爆破：连续 5 次错误锁定 60 秒，并在 Web API 侧叠加请求限流；
- 内部时间步使用服务器时钟；生产环境应保证树莓派/云端系统时间已 NTP 同步。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import re
import secrets
import struct
import threading
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote, urlencode

ISSUER = 'CaosBioGuard'
DIGITS = 6
PERIOD = 30
ALGORITHM = 'SHA1'
SECRET_BYTES = 20
# 容忍 ±1 个 30 秒时间步（客户端与服务端轻微时钟偏差）
DEFAULT_SKEW = 1
PENDING_TTL_SEC = 600
MAX_FAILS = 5
LOCK_SEC = 60

_SCHEMA_READY: set = set()
_CODE_RE = re.compile(r'^\d{6}$')
_SCHEMA_SQL = '''
    CREATE TABLE IF NOT EXISTS bio_totp_credentials (
        subject TEXT PRIMARY KEY,
        secret_enc BLOB,
        pending_secret_enc BLOB,
        label TEXT NOT NULL DEFAULT '',
        issuer TEXT NOT NULL DEFAULT 'CaosBioGuard',
        created_at REAL,
        updated_at REAL,
        confirmed_at REAL,
        pending_created_at REAL,
        pending_fail_count INTEGER NOT NULL DEFAULT 0,
        last_used_step INTEGER,
        last_used_at REAL,
        fail_count INTEGER NOT NULL DEFAULT 0,
        locked_until REAL NOT NULL DEFAULT 0
    )
'''


# ---------------------------------------------------------------------------
# 纯算法（便于单元测试 / RFC 6238 对照）
# ---------------------------------------------------------------------------


def normalize_base32(secret: str) -> str:
    s = re.sub(r'[\s\-]', '', str(secret or '')).upper().rstrip('=')
    if not s:
        raise ValueError('动态码密钥为空')
    pad = (-len(s)) % 8
    try:
        raw = base64.b32decode(s + '=' * pad, casefold=True)
    except Exception as exc:
        raise ValueError('动态码密钥不是有效的 Base32') from exc
    if len(raw) < 10:
        raise ValueError('动态码密钥长度不足')
    return s


def generate_secret(nbytes: int = SECRET_BYTES) -> str:
    """生成 160 位随机密钥（Base32 无填充大写字符串，32 个字符）。"""
    return base64.b32encode(secrets.token_bytes(int(nbytes))).decode('ascii').rstrip('=')


def hotp(secret: str, counter: int, digits: int = DIGITS) -> str:
    """RFC 4226 HOTP（HMAC-SHA1 动态截断）。"""
    key = base64.b32decode(normalize_base32(secret) + '=' * ((-len(normalize_base32(secret))) % 8))
    digest = hmac.new(key, struct.pack('>Q', int(counter)), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    code_int = ((digest[off] & 0x7F) << 24) | (digest[off + 1] << 16) | (digest[off + 2] << 8) | digest[off + 3]
    return str(code_int % (10 ** int(digits))).zfill(int(digits))


def totp_at(secret: str, timestamp: float, period: int = PERIOD, digits: int = DIGITS) -> str:
    """RFC 6238 TOTP：默认 30 秒、6 位、SHA1。"""
    if float(period) <= 0:
        raise ValueError('period 必须大于 0')
    step = int(float(timestamp) // float(period))
    return hotp(secret, step, digits=digits)


def verify_totp(secret: str, code: str, timestamp: Optional[float] = None,
                period: int = PERIOD, digits: int = DIGITS,
                skew: int = DEFAULT_SKEW) -> Tuple[bool, Optional[int]]:
    """校验动态码；返回 ``(是否通过, 命中的时间步)``。"""
    raw = re.sub(r'\s+', '', str(code or ''))
    if len(raw) != int(digits) or not raw.isdigit():
        return False, None
    ts = time.time() if timestamp is None else float(timestamp)
    step = int(ts // float(period))
    try:
        norm = normalize_base32(secret)
    except ValueError:
        return False, None
    # 常量时间比较所有容忍窗口，避免提前返回泄露命中位置
    matched: Optional[int] = None
    for offset in range(-int(skew), int(skew) + 1):
        cand_step = step + offset
        if cand_step < 0:
            continue
        cand = hotp(norm, cand_step, digits=digits)
        if hmac.compare_digest(cand, raw) and matched is None:
            matched = cand_step
    return (matched is not None), matched


def remaining_seconds(timestamp: Optional[float] = None, period: int = PERIOD) -> int:
    ts = time.time() if timestamp is None else float(timestamp)
    rem = int(period) - (int(ts) % int(period))
    return max(1, min(int(period), rem))


def provisioning_uri(subject: str, secret: str, issuer: str = ISSUER,
                     digits: int = DIGITS, period: int = PERIOD) -> str:
    """生成标准 otpauth URI（Microsoft / Google Authenticator 均可扫）。"""
    subj = str(subject or '').strip() or 'user'
    iss = str(issuer or ISSUER).strip() or ISSUER
    sec = normalize_base32(secret)
    label = quote(f'{iss}:{subj}', safe=':')
    params = urlencode({
        'secret': sec,
        'issuer': iss,
        'algorithm': ALGORITHM,
        'digits': int(digits),
        'period': int(period),
    })
    return f'otpauth://totp/{label}?{params}'


def format_manual_key(secret: str) -> str:
    """手动录入时按 4 位一组展示，方便在手机 App 里输入。"""
    s = str(secret or '').upper()
    return ' '.join(s[i:i + 4] for i in range(0, len(s), 4))


def qr_svg(uri: str, box_size: int = 8, border: int = 2) -> str:
    """把 otpauth URI 渲染成内联 SVG 字符串（依赖纯 Python qrcode 包）。"""
    import qrcode
    import qrcode.image.svg
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=int(box_size),
        border=int(border),
    )
    qr.add_data(str(uri))
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode('utf-8')


# ---------------------------------------------------------------------------
# 存储（独立表，独立线程锁；与 bio_templates 隔离不影响现有模态引擎）
# ---------------------------------------------------------------------------


def _ensure_schema(store: Any) -> None:
    key = str(getattr(store, 'db_path', id(store)))
    if key in _SCHEMA_READY:
        return
    with store._lock, store._conn() as conn:
        conn.execute(_SCHEMA_SQL)
        conn.commit()
    _SCHEMA_READY.add(key)


def _encrypt(store: Any, secret: str) -> bytes:
    cipher = getattr(store, 'cipher', None)
    if cipher is None:
        raise RuntimeError('动态码密钥加密存储未就绪（缺少模板加密器）')
    return cipher.encrypt(str(secret).encode('utf-8'))


def _decrypt(store: Any, blob: Any) -> str:
    if not blob:
        return ''
    cipher = getattr(store, 'cipher', None)
    if cipher is None:
        raise RuntimeError('动态码密钥加密存储未就绪（缺少模板加密器）')
    raw = bytes(blob)
    return cipher.decrypt(raw).decode('utf-8')


def _clean_subject(subject: str) -> str:
    s = str(subject or '').strip()
    if not s:
        raise ValueError('subject 不能为空')
    if len(s) > 128:
        raise ValueError('subject 过长')
    return s


def begin_enroll(store: Any, subject: str, *,
                 issuer: str = ISSUER, label: str = '',
                 now: Optional[float] = None) -> Dict[str, Any]:
    """生成待确认的动态码绑定材料（不影响已有有效凭据，确认后才替换）。"""
    subj = _clean_subject(subject)
    ts = time.time() if now is None else float(now)
    _ensure_schema(store)
    secret = generate_secret()
    enc = _encrypt(store, secret)
    iss = str(issuer or ISSUER).strip()[:64] or ISSUER
    lbl = str(label or '').strip()[:64]
    with store._lock, store._conn() as conn:
        conn.execute('''
            INSERT INTO bio_totp_credentials
                (subject, pending_secret_enc, label, issuer, pending_created_at,
                 pending_fail_count, updated_at)
            VALUES (?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(subject) DO UPDATE SET
                pending_secret_enc=excluded.pending_secret_enc,
                pending_created_at=excluded.pending_created_at,
                pending_fail_count=0,
                updated_at=excluded.updated_at,
                label=CASE WHEN excluded.label != '' THEN excluded.label ELSE bio_totp_credentials.label END,
                issuer=excluded.issuer
        ''', (subj, enc, lbl, iss, ts, ts))
        conn.commit()
    uri = provisioning_uri(subj, secret, issuer=iss)
    return {
        'subject': subj,
        'secret': secret,
        'manual_key': format_manual_key(secret),
        'otpauth_uri': uri,
        'qr_svg': qr_svg(uri),
        'issuer': iss,
        'digits': DIGITS,
        'period': PERIOD,
        'algorithm': ALGORITHM,
        'expires_at': ts + PENDING_TTL_SEC,
        'pending': True,
    }


def confirm_enroll(store: Any, subject: str, code: str, *,
                   now: Optional[float] = None) -> Dict[str, Any]:
    """校验身份验证器当前 6 位码并把待确认密钥转正。"""
    subj = _clean_subject(subject)
    ts = time.time() if now is None else float(now)
    _ensure_schema(store)
    with store._lock, store._conn() as conn:
        row = conn.execute(
            'SELECT * FROM bio_totp_credentials WHERE subject=?', (subj,)
        ).fetchone()
        if not row or not row['pending_secret_enc']:
            return {'ok': False, 'reason': '该人员尚未发起动态码绑定（请先生成二维码）'}
        p_ts = float(row['pending_created_at'] or 0)
        if ts - p_ts > PENDING_TTL_SEC:
            conn.execute(
                'UPDATE bio_totp_credentials SET pending_secret_enc=NULL, pending_created_at=NULL, '
                'pending_fail_count=0 WHERE subject=?', (subj,)
            )
            conn.commit()
            return {'ok': False, 'reason': '二维码已过期（超过 10 分钟），请重新生成后再绑定'}
        try:
            secret = _decrypt(store, row['pending_secret_enc'])
        except Exception:
            return {'ok': False, 'reason': '动态码密钥读取失败，请重新生成二维码'}
        ok, matched_step = verify_totp(secret, code, timestamp=ts)
        if not ok:
            fails = int(row['pending_fail_count'] or 0) + 1
            if fails >= MAX_FAILS:
                conn.execute(
                    'UPDATE bio_totp_credentials SET pending_secret_enc=NULL, pending_created_at=NULL, '
                    'pending_fail_count=0 WHERE subject=?', (subj,)
                )
                conn.commit()
                return {'ok': False, 'reason': '动态码连续验证失败次数过多，本次绑定已作废，请重新生成二维码',
                        'fails': fails, 'reset': True}
            conn.execute(
                'UPDATE bio_totp_credentials SET pending_fail_count=? WHERE subject=?', (fails, subj)
            )
            conn.commit()
            return {'ok': False, 'reason': '动态码不正确或已过期，请核对手机身份验证器当前 6 位码（注意服务器时间需准确）',
                    'fails': fails, 'remaining_attempts': MAX_FAILS - fails}
        conn.execute('''
            UPDATE bio_totp_credentials SET
                secret_enc=?, pending_secret_enc=NULL, pending_created_at=NULL,
                pending_fail_count=0, confirmed_at=?,
                created_at=COALESCE(created_at, ?), updated_at=?,
                last_used_step=NULL, last_used_at=NULL, fail_count=0, locked_until=0
            WHERE subject=?
        ''', (row['pending_secret_enc'], ts, ts, ts, subj))
        conn.commit()
    return {'ok': True, 'subject': subj, 'status': status(store, subj, now=ts)}


def status(store: Any, subject: str, *, now: Optional[float] = None) -> Dict[str, Any]:
    """查询绑定状态（绝不返回密钥或二维码 URI）。"""
    subj = str(subject or '').strip()
    ts = time.time() if now is None else float(now)
    if not subj:
        return {'subject': '', 'bound': False, 'pending': False}
    _ensure_schema(store)
    with store._lock, store._conn() as conn:
        row = conn.execute(
            'SELECT subject, label, issuer, created_at, updated_at, confirmed_at, '
            'pending_secret_enc, pending_created_at, last_used_at, locked_until '
            'FROM bio_totp_credentials WHERE subject=?', (subj,)
        ).fetchone()
    if not row:
        return {'subject': subj, 'bound': False, 'pending': False, 'digits': DIGITS, 'period': PERIOD}
    pending = bool(row['pending_secret_enc']) and (
        ts - float(row['pending_created_at'] or 0) <= PENDING_TTL_SEC
    )
    locked_until = float(row['locked_until'] or 0)
    return {
        'subject': subj,
        'bound': bool(row['confirmed_at']),
        'pending': pending,
        'label': str(row['label'] or ''),
        'issuer': str(row['issuer'] or ISSUER),
        'created_at': row['created_at'],
        'confirmed_at': row['confirmed_at'],
        'updated_at': row['updated_at'],
        'last_used_at': row['last_used_at'],
        'locked': locked_until > ts,
        'lock_remaining_sec': max(0, int(locked_until - ts)) if locked_until > ts else 0,
        'digits': DIGITS,
        'period': PERIOD,
        'algorithm': ALGORITHM,
    }


def is_bound(store: Any, subject: str) -> bool:
    try:
        return bool(status(store, subject).get('bound'))
    except Exception:
        return False


def unbind(store: Any, subject: str) -> bool:
    subj = _clean_subject(subject)
    _ensure_schema(store)
    with store._lock, store._conn() as conn:
        cur = conn.execute('DELETE FROM bio_totp_credentials WHERE subject=?', (subj,))
        conn.commit()
        return bool(cur.rowcount)


def verify_for_subject(store: Any, subject: str, code: str, *,
                       now: Optional[float] = None,
                       consume: bool = True) -> Dict[str, Any]:
    """核验某人的动态码（含防重放与失败锁定）。返回 ``{'passed': bool, 'score': ..., 'reason': ...}``。"""
    subj = str(subject or '').strip()
    ts = time.time() if now is None else float(now)
    raw = re.sub(r'\s+', '', str(code or ''))
    if not subj:
        return {'passed': False, 'score': 0.0, 'reason': '缺少人员标识'}
    if len(raw) != DIGITS or not raw.isdigit():
        return {'passed': False, 'score': 0.0, 'reason': '请输入身份验证器上的 6 位数字动态码'}
    try:
        _ensure_schema(store)
    except Exception:
        return {'passed': False, 'score': 0.0, 'reason': '动态码存储未初始化'}
    with store._lock, store._conn() as conn:
        row = conn.execute(
            'SELECT secret_enc, last_used_step, fail_count, locked_until '
            'FROM bio_totp_credentials WHERE subject=?', (subj,)
        ).fetchone()
        if not row or not row['secret_enc']:
            return {'passed': False, 'score': 0.0,
                    'reason': '尚未绑定动态码身份验证器，请先到「认证因子配置 → 动态码 2FA」扫码绑定'}
        locked_until = float(row['locked_until'] or 0)
        if locked_until > ts:
            remain = max(1, int(locked_until - ts))
            return {'passed': False, 'score': 0.0, 'locked': True,
                    'reason': f'动态码连续验证失败次数过多，请 {remain} 秒后再试'}
        try:
            secret = _decrypt(store, row['secret_enc'])
        except Exception:
            return {'passed': False, 'score': 0.0, 'reason': '动态码密钥读取失败，请重新绑定身份验证器'}
        ok, matched_step = verify_totp(secret, raw, timestamp=ts)
        if not ok:
            fails = int(row['fail_count'] or 0) + 1
            if fails >= MAX_FAILS:
                conn.execute(
                    'UPDATE bio_totp_credentials SET fail_count=0, locked_until=?, updated_at=? WHERE subject=?',
                    (ts + LOCK_SEC, ts, subj)
                )
                conn.commit()
                return {'passed': False, 'score': 0.0, 'locked': True,
                        'reason': f'动态码连续验证失败 {MAX_FAILS} 次，已锁定 {LOCK_SEC} 秒，请稍后再试'}
            conn.execute(
                'UPDATE bio_totp_credentials SET fail_count=?, updated_at=? WHERE subject=?',
                (fails, ts, subj)
            )
            conn.commit()
            return {'passed': False, 'score': 0.0, 'fails': fails,
                    'reason': f'动态码不正确或已过期（已失败 {fails} 次，连续 {MAX_FAILS} 次将锁定 {LOCK_SEC} 秒）'}
        last_step = row['last_used_step']
        if last_step is not None and matched_step is not None and int(matched_step) <= int(last_step):
            return {'passed': False, 'score': 0.0, 'replay': True,
                    'reason': '该动态码已使用过，请等待下一个 6 位动态码刷新后再试（防止重放）'}
        if consume:
            conn.execute(
                'UPDATE bio_totp_credentials SET last_used_step=?, last_used_at=?, fail_count=0, '
                'locked_until=0, updated_at=? WHERE subject=?',
                (int(matched_step), ts, ts, subj)
            )
            conn.commit()
        return {'passed': True, 'score': 1.0, 'matched_step': int(matched_step or 0),
                'reason': '动态码验证通过', 'remaining_sec': remaining_seconds(ts)}


# ---------------------------------------------------------------------------
# 云端 <-> 边缘端同步（仅同步已确认的凭据密文载荷；不走列表/状态接口）
# ---------------------------------------------------------------------------


def export_sync_payload(store: Any, subject: str) -> Optional[Dict[str, Any]]:
    """构造可写入 outbox 的已确认凭据载荷；未绑定返回 None。"""
    subj = str(subject or '').strip()
    if not subj:
        return None
    _ensure_schema(store)
    with store._lock, store._conn() as conn:
        row = conn.execute(
            'SELECT subject, secret_enc, label, issuer, created_at, confirmed_at, updated_at '
            'FROM bio_totp_credentials WHERE subject=?', (subj,)
        ).fetchone()
    if not row or not row['secret_enc'] or not row['confirmed_at']:
        return None
    secret = _decrypt(store, row['secret_enc'])
    return {
        'subject': subj,
        'secret_b64': base64.b64encode(secret.encode('utf-8')).decode('ascii'),
        'label': str(row['label'] or ''),
        'issuer': str(row['issuer'] or ISSUER),
        'created_at': float(row['created_at'] or time.time()),
        'confirmed_at': float(row['confirmed_at'] or time.time()),
        'updated_at': float(row['updated_at'] or time.time()),
    }


def apply_sync_item_conn(store: Any, conn: Any, item: Dict[str, Any]) -> None:
    """在调用方事务连接内应用 outbox 的 ``totp`` 条目（set/delete）。"""
    conn.execute(_SCHEMA_SQL)
    p = item.get('payload') if isinstance(item.get('payload'), dict) else {}
    subj = str(p.get('subject') or item.get('subject') or '').strip()
    if not subj:
        raise ValueError('动态码同步项缺少 subject')
    if str(item.get('op') or '') in ('delete', 'revoke', 'clear'):
        conn.execute('DELETE FROM bio_totp_credentials WHERE subject=?', (subj,))
        return
    raw_b64 = str(p.get('secret_b64') or '').strip()
    if not raw_b64:
        raise ValueError('动态码同步项缺少密钥')
    try:
        secret = base64.b64decode(raw_b64.encode('ascii')).decode('utf-8')
        normalize_base32(secret)
    except Exception as exc:
        raise ValueError(f'动态码同步密钥无效: {exc}') from exc
    cipher = getattr(store, 'cipher', None)
    if cipher is None:
        raise RuntimeError('动态码密钥加密存储未就绪（缺少模板加密器）')
    enc = cipher.encrypt(secret.encode('utf-8'))
    old = conn.execute(
        'SELECT secret_enc, last_used_step, last_used_at, fail_count, locked_until '
        'FROM bio_totp_credentials WHERE subject=?', (subj,)
    ).fetchone()
    keep_runtime = False
    if old is not None and old['secret_enc']:
        try:
            keep_runtime = (cipher.decrypt(bytes(old['secret_enc'])).decode('utf-8') == secret)
        except Exception:
            keep_runtime = False
    now = time.time()
    lbl = str(p.get('label') or '').strip()[:64]
    iss = str(p.get('issuer') or ISSUER).strip()[:64] or ISSUER
    created = float(p.get('created_at') or now)
    confirmed = float(p.get('confirmed_at') or now)
    if keep_runtime and old is not None:
        last_step, last_at = old['last_used_step'], old['last_used_at']
        fail_cnt, locked_until = int(old['fail_count'] or 0), float(old['locked_until'] or 0)
    else:
        last_step, last_at, fail_cnt, locked_until = None, None, 0, 0.0
    conn.execute('''
        INSERT INTO bio_totp_credentials
            (subject, secret_enc, pending_secret_enc, label, issuer, created_at, updated_at,
             confirmed_at, pending_created_at, pending_fail_count,
             last_used_step, last_used_at, fail_count, locked_until)
        VALUES (?, ?, NULL, ?, ?, ?, ?, ?, NULL, 0, ?, ?, ?, ?)
        ON CONFLICT(subject) DO UPDATE SET
            secret_enc=excluded.secret_enc,
            pending_secret_enc=NULL, pending_created_at=NULL, pending_fail_count=0,
            label=CASE WHEN excluded.label != '' THEN excluded.label ELSE bio_totp_credentials.label END,
            issuer=excluded.issuer,
            created_at=COALESCE(bio_totp_credentials.created_at, excluded.created_at),
            updated_at=excluded.updated_at,
            confirmed_at=excluded.confirmed_at,
            last_used_step=excluded.last_used_step,
            last_used_at=excluded.last_used_at,
            fail_count=excluded.fail_count,
            locked_until=excluded.locked_until
    ''', (subj, enc, lbl, iss, created, float(p.get('updated_at') or now), confirmed,
          last_step, last_at, fail_cnt, locked_until))


__all__ = [
    'ISSUER', 'DIGITS', 'PERIOD', 'ALGORITHM',
    'generate_secret', 'normalize_base32', 'hotp', 'totp_at', 'verify_totp',
    'remaining_seconds', 'provisioning_uri', 'format_manual_key', 'qr_svg',
    'begin_enroll', 'confirm_enroll', 'status', 'is_bound', 'unbind', 'verify_for_subject',
    'export_sync_payload', 'apply_sync_item_conn',
]
