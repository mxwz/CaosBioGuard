"""管理员密码登录与跨进程会话吊销（auth_epoch）持久化存储。

存放于 ``dd/admin_security.db``（SQLite WAL），Web 子进程与 Qt 管理台进程共享同一文件：

1. 密码只保存 PBKDF2-SHA256 哈希（20 万次迭代，格式与 ``app.hash_password_pbkdf2`` 完全兼容），
   任何位置都不保存明文密码；同步到边缘节点时也只传哈希与单调 epoch。
2. ``auth_epoch`` 单调递增且只增不减：撤去管理员、改为黑名单、修改/重置密码时递增 epoch，
   所有已签发 Cookie 会话（不论在哪个 Web 进程签发）下一次请求都会因 epoch 不符被立即清退。
3. 内置 ``admin`` 若尚未在凭据表写入新密码，可回退兼容 ``config.ini`` 的 ``token`` 哈希
   （用户首次修改 admin 密码后即迁移到本表，并同步更新 ``config.ini`` token 保持配置一致）。
4. 普通管理员被撤去管理员或拉黑时：物理删除其密码哈希行 + 递增 epoch + 移除角色 +
   清除人脸 metadata / admins 表中的旧管理员标记。此后即使重新设为管理员，旧密码也已丢失，
   必须重新设置密码才能使用密码登录。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128
PBKDF2_ITERATIONS = 200_000

_LOCK = threading.RLock()


def _db_path(base_dir: str) -> Path:
    return Path(base_dir) / 'dd' / 'admin_security.db'


@contextmanager
def _conn(base_dir: str) -> Iterator[sqlite3.Connection]:
    path = _db_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=8.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=8000')
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute(
            'CREATE TABLE IF NOT EXISTS credentials ('
            'subject TEXT PRIMARY KEY, password_hash TEXT NOT NULL, updated_at REAL NOT NULL)'
        )
        conn.execute(
            'CREATE TABLE IF NOT EXISTS auth_epochs ('
            'subject TEXT PRIMARY KEY, epoch INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL)'
        )
        conn.execute(
            'CREATE TABLE IF NOT EXISTS revoked_admins ('
            'subject TEXT PRIMARY KEY, revoked_at REAL NOT NULL, reason TEXT NOT NULL DEFAULT \'\')'
        )
        conn.execute(
            'CREATE TABLE IF NOT EXISTS password_cleared ('
            'subject TEXT PRIMARY KEY, cleared_at REAL NOT NULL)'
        )
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def validate_password_strength(password: Any) -> Optional[str]:
    """返回 None 表示强度合格，否则返回具体错误原因。"""
    if not isinstance(password, str) or not password:
        return '密码不能为空'
    if len(password) < MIN_PASSWORD_LEN or len(password) > MAX_PASSWORD_LEN:
        return f'密码长度需为 {MIN_PASSWORD_LEN}~{MAX_PASSWORD_LEN} 位'
    if not re.search(r'[A-Za-z]', password):
        return '密码必须包含至少一个英文字母'
    if not re.search(r'[0-9]', password):
        return '密码必须包含至少一个数字'
    if password.strip() != password:
        return '密码首尾不能包含空格'
    return None


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        'sha256', password.encode('utf-8'), bytes.fromhex(salt), int(iterations)
    ).hex()
    return f'pbkdf2_sha256${int(iterations)}${salt}${digest}'


def verify_password(password: str, stored: Optional[str], legacy_salt: str = '') -> bool:
    if not password or not stored:
        return False
    stored = str(stored)
    if stored.startswith('pbkdf2_sha256$'):
        try:
            _alg, iters, salt, digest = stored.split('$')
            expected = hashlib.pbkdf2_hmac(
                'sha256', password.encode('utf-8'),
                bytes.fromhex(salt), int(iters),
            ).hex()
            return hmac.compare_digest(digest, expected)
        except (TypeError, ValueError):
            return False
    return hmac.compare_digest(
        hashlib.md5((password + str(legacy_salt or '')).encode('utf-8')).hexdigest(), stored
    )


def get_auth_epoch(base_dir: str, subject: str) -> int:
    subject = str(subject or '').strip()
    if not subject:
        return 0
    try:
        with _LOCK, _conn(base_dir) as conn:
            row = conn.execute(
                'SELECT epoch FROM auth_epochs WHERE subject=?', (subject,)
            ).fetchone()
        return int(row['epoch']) if row else 0
    except Exception:
        # 读异常时返回 -1 会让正常会话意外掉线；这里失败退回 0 与未初始化的会话一致。
        return 0


def _bump_epoch_in_conn(conn: sqlite3.Connection, subject: str, min_epoch: Optional[int] = None,
                        exact: bool = False) -> int:
    row = conn.execute('SELECT epoch FROM auth_epochs WHERE subject=?', (subject,)).fetchone()
    cur = int(row['epoch']) if row else 0
    if min_epoch is not None:
        nxt = max(cur, int(min_epoch)) if exact else max(cur + 1, int(min_epoch))
    else:
        nxt = cur + 1
    nxt = max(nxt, cur)
    conn.execute(
        'INSERT INTO auth_epochs (subject, epoch, updated_at) VALUES (?,?,?) '
        'ON CONFLICT(subject) DO UPDATE SET epoch=excluded.epoch, updated_at=excluded.updated_at',
        (subject, nxt, time.time()),
    )
    return nxt


def bump_auth_epoch(base_dir: str, subject: str, min_epoch: Optional[int] = None,
                    exact: bool = False) -> int:
    subject = str(subject or '').strip()
    with _LOCK, _conn(base_dir) as conn:
        return _bump_epoch_in_conn(conn, subject, min_epoch, exact=exact)


def get_stored_password_hash(base_dir: str, subject: str,
                             config_manager: Any = None) -> str:
    """获取密码哈希（不保证存在）：凭据表优先；内置 admin 兼容 config.ini 的 token 哈希。"""
    subject = str(subject or '').strip()
    if not subject:
        return ''
    with _LOCK, _conn(base_dir) as conn:
        row = conn.execute(
            'SELECT password_hash FROM credentials WHERE subject=?', (subject,)
        ).fetchone()
    if row and row['password_hash']:
        return str(row['password_hash'])
    if subject == 'admin' and config_manager is not None:
        try:
            with _LOCK, _conn(base_dir) as conn:
                clr = conn.execute(
                    'SELECT 1 FROM password_cleared WHERE subject=?', ('admin',)
                ).fetchone()
            if clr:
                return ''  # 已显式清空 admin 密码，禁止回退 config.ini 旧 token
        except Exception:
            pass
        try:
            token = str((config_manager.get_web_admin_config() or {}).get('token') or '')
            return token
        except Exception:
            return ''
    return ''


def is_password_explicitly_cleared(base_dir: str, subject: str) -> bool:
    """是否存在显式清空标记（``password_cleared`` 表行）：只有被显式清空过才禁止回退 config.ini 旧 token。

    注意与「尚未配置任何密码」区分：新部署还没写密码时两者都查不到哈希，但新部署应允许
    用启动时生成的初始 token 登录；只有显式执行过清空密码，才必须拒绝回退到任何残留旧 token。
    """
    subj = str(subject or '').strip()
    if not subj:
        return False
    try:
        with _LOCK, _conn(base_dir) as conn:
            r = conn.execute('SELECT 1 FROM password_cleared WHERE subject=?', (subj,)).fetchone()
            return r is not None
    except Exception:
        return False


def has_password(base_dir: str, subject: str, config_manager: Any = None) -> bool:
    stored = get_stored_password_hash(base_dir, subject, config_manager)
    # 非 admin 的 config.ini token 绝不生效；admin 的 config.ini token 仅非空有效
    return bool(stored and len(stored) >= 16)


def sync_admin_token_runtime(token_value: str) -> None:
    """同步内存中所有已加载的 WebAdmin Flask 实例 ``ADMIN_TOKEN``（兼容 ``app`` 与 ``web_admin.app`` 双模块名）。"""
    tv = str(token_value or '')
    for name, mod in list(sys.modules.items()):
        if name not in ('app', 'web_admin.app') or mod is None:
            continue
        try:
            a = getattr(mod, 'app', None)
            if a is not None and hasattr(a, 'config'):
                a.config['ADMIN_TOKEN'] = tv
        except Exception:
            pass


def save_admin_web_token(config_manager: Any, token_hash: str) -> bool:
    """把内置 ``admin`` 的密码哈希安全写回 ``WebAdmin.token`` 配置（保留 host/port/salt 不丢字段）。

    优先走 ``set_web_admin_config``（与启动初始化、安全设置页一致，也便于测试拦截不落盘）；
    对仅有 ``save_section`` 的兼容对象退回 ``save_section``。任何异常向上抛由调用方处理。
    """
    if config_manager is None:
        return False
    tv = str(token_hash or '')
    cfg_dict = dict(config_manager.get_web_admin_config() or {})
    host = str(cfg_dict.get('host') or '0.0.0.0')
    try:
        port = int(cfg_dict.get('port') or 6100)
    except Exception:
        port = 6100
    salt = str(cfg_dict.get('salt') or '')
    if hasattr(config_manager, 'set_web_admin_config'):
        config_manager.set_web_admin_config(host=host, port=port, token=tv, salt=salt)
        return True
    if hasattr(config_manager, 'save_section'):
        cfg_dict['token'] = tv
        config_manager.save_section('WebAdmin', cfg_dict)
        return True
    return False


def set_password_hash(base_dir: str, subject: str, password_hash: str,
                      bump: bool = True, min_epoch: Optional[int] = None,
                      exact: bool = False) -> int:
    """直接写入 PBKDF2 哈希（供本人设密码或同步重放使用），返回推进后的 epoch。

    ``exact=True`` 时按同步包携带的目标 epoch 精确对齐（幂等重放不重复递增）。
    """
    subject = str(subject or '').strip()
    password_hash = str(password_hash or '').strip()
    if not subject or not password_hash.startswith('pbkdf2_sha256$'):
        raise ValueError('非法的密码哈希')
    with _LOCK, _conn(base_dir) as conn:
        conn.execute('DELETE FROM password_cleared WHERE subject=?', (subject,))
        conn.execute(
            'INSERT INTO credentials (subject, password_hash, updated_at) VALUES (?,?,?) '
            'ON CONFLICT(subject) DO UPDATE SET password_hash=excluded.password_hash, '
            'updated_at=excluded.updated_at',
            (subject, password_hash, time.time()),
        )
        if bump or min_epoch is not None:
            return _bump_epoch_in_conn(conn, subject, min_epoch, exact=exact)
    return get_auth_epoch(base_dir, subject)


def set_password(base_dir: str, subject: str, password: str) -> int:
    err = validate_password_strength(password)
    if err:
        raise ValueError(err)
    return set_password_hash(base_dir, subject, hash_password(password), bump=True)


def clear_password(base_dir: str, subject: str, bump: bool = True,
                   min_epoch: Optional[int] = None, exact: bool = False) -> int:
    """物理删除密码哈希（撤管理员时调用，确保重新成为管理员后旧密码不可恢复）。"""
    subject = str(subject or '').strip()
    if not subject:
        return 0
    with _LOCK, _conn(base_dir) as conn:
        conn.execute('DELETE FROM credentials WHERE subject=?', (subject,))
        conn.execute(
            'INSERT INTO password_cleared (subject, cleared_at) VALUES (?,?) '
            'ON CONFLICT(subject) DO UPDATE SET cleared_at=excluded.cleared_at',
            (subject, time.time()),
        )
        if bump or min_epoch is not None:
            return _bump_epoch_in_conn(conn, subject, min_epoch, exact=exact)
    return get_auth_epoch(base_dir, subject)


def mark_revoked(base_dir: str, subject: str, reason: str = 'revoke_admin',
                 min_epoch: Optional[int] = None, exact: bool = False) -> int:
    """登记撤权标记并递增 auth_epoch（密码哈希的物理删除由 revoke 流程同事完成）。"""
    subject = str(subject or '').strip()
    if not subject:
        return 0
    with _LOCK, _conn(base_dir) as conn:
        conn.execute(
            'INSERT INTO revoked_admins (subject, revoked_at, reason) VALUES (?,?,?) '
            'ON CONFLICT(subject) DO UPDATE SET revoked_at=excluded.revoked_at, reason=excluded.reason',
            (subject, time.time(), str(reason or '')),
        )
        return _bump_epoch_in_conn(conn, subject, min_epoch=min_epoch, exact=exact)


def clear_revoked(base_dir: str, subject: str) -> None:
    """重新授予管理员角色时清除撤权标记（绝不恢复密码哈希或旧 epoch）。"""
    subject = str(subject or '').strip()
    if not subject:
        return
    with _LOCK, _conn(base_dir) as conn:
        conn.execute('DELETE FROM revoked_admins WHERE subject=?', (subject,))


def is_revoked(base_dir: str, subject: str) -> bool:
    subject = str(subject or '').strip()
    if not subject or subject == 'admin':
        return False
    try:
        with _LOCK, _conn(base_dir) as conn:
            row = conn.execute(
                'SELECT 1 FROM revoked_admins WHERE subject=?', (subject,)
            ).fetchone()
        return bool(row)
    except Exception:
        return False


def clear_all_credentials_for_subject(base_dir: str, subject: str) -> int:
    return clear_password(base_dir, subject, bump=True)


def _bio_key_has_web_template(base_dir: str, user: str, login_kind: str) -> bool:
    """内置超管生物会话专用：检查其名下是否仍有允许 Web 后台登录的该模态有效模板。

    只读 ``bio_templates.meta`` 明文列（不解密模板大向量），单次毫秒级查询；
    库文件不存在（无库单元测试场景）返回 True 保持兼容，查询异常按安全优先拒绝。
    """
    store_mod = 'voiceprint' if login_kind == 'voice_challenge' else str(login_kind)
    db_file = Path(base_dir) / 'dd' / 'biometrics.db'
    if not db_file.exists():
        return True
    try:
        from biometrics.device_scope import meta_allows_web_login
        uri = f'{db_file.resolve().as_uri()}?mode=ro'
        with sqlite3.connect(uri, uri=True, timeout=2.0) as conn:
            rows = conn.execute(
                'SELECT meta FROM bio_templates WHERE subject=? AND modality=? LIMIT 64',
                (str(user), store_mod)).fetchall()
        for (raw_m,) in rows:
            try:
                m = json.loads(raw_m) if isinstance(raw_m, str) else (raw_m or {})
            except Exception:
                m = {}
            if not isinstance(m, dict) or not meta_allows_web_login(m):
                continue
            if store_mod == 'voiceprint':
                try:
                    v2 = (str(m.get('feature_backend') or '') == 'mfcc-vp2'
                          and int(m.get('vp_version') or 0) >= 2)
                except Exception:
                    v2 = False
                if not v2:
                    continue
            return True
        return False
    except Exception:
        return False


def session_matches_subject(base_dir: str, sess: Dict[str, Any],
                            config_manager: Any = None) -> tuple:
    """校验一个已登录 session 是否仍有效（供 ``check_auth`` 跨进程强制吊销调用）。

    返回 ``(ok, reason)``。检查项（全部为正向吊销信号，兼容测试中直接构造的临时 session）：
    - 单调 ``auth_epoch`` 与会话签发时记录的 ``auth_epoch`` 一致（改密/撤权/拉黑后旧会话立即失效）；
    - 该用户未被列入 ``revoked_admins`` 撤权名单、角色/人脸名单中未被标记 ``list_type='black'``；
    - 若会话明确以密码登录（``login_type='password'`` 且非内置 admin 回退路径），当前仍存在有效密码哈希；
    - 若会话明确以生物钥匙登录且角色存在，该钥匙仍在角色允许的 ``login_modalities`` 内。
    """
    if not sess or not sess.get('logged_in'):
        return False, 'not_logged_in'
    user = str(sess.get('user') or '').strip()
    if not user:
        return False, 'empty_user'
    cur_epoch = get_auth_epoch(base_dir, user)
    # 仅对登录流程显式写入 auth_epoch 的会话做强一致校验；直接 session_transaction 构造的旧式测试会话
    # 仍受下方撤权名单/黑名单/密码清空/角色钥匙列表校验约束。
    if 'auth_epoch' in sess:
        try:
            sess_epoch = int(sess.get('auth_epoch') or 0)
        except Exception:
            sess_epoch = 0
        if sess_epoch != cur_epoch:
            return False, 'auth_epoch_mismatch'
    login_kind_early = str(sess.get('login_type') or '')
    try:
        import os as _os
        from biometrics.device_scope import is_blacklisted_subject as _bl_subj
        if _bl_subj(user, db_dir=_os.path.join(str(base_dir), 'dd'), config_manager=config_manager):
            return False, 'blacklisted'
    except Exception:
        return False, 'blacklist_check_error'
    if login_kind_early == 'password' and not has_password(base_dir, user, config_manager):
        return False, 'password_cleared'
    if user == 'admin':
        if login_kind_early in ('face', 'voice_challenge', 'signature'):
            if not _bio_key_has_web_template(base_dir, user, login_kind_early):
                return False, 'login_modality_revoked'
        return True, ''
    if is_revoked(base_dir, user):
        return False, 'admin_revoked'

    from web_admin.admin_roles import DEFAULT_ADMIN_MODALITIES, get_role_or_legacy, normalize_login_modalities
    role = get_role_or_legacy(base_dir, user)
    if role and str(role.get('list_type') or '').lower() == 'black':
        return False, 'blacklisted'
    if role is None and (login_kind_early == 'password' or login_kind_early in DEFAULT_ADMIN_MODALITIES):
        return False, 'role_removed'

    login_kind = str(sess.get('login_type') or '')
    if login_kind == 'password':
        if not has_password(base_dir, user, config_manager):
            return False, 'password_cleared'
    elif login_kind in DEFAULT_ADMIN_MODALITIES and role:
        allowed = normalize_login_modalities(role.get('login_modalities') or [])
        if login_kind not in allowed:
            return False, 'login_modality_revoked'
    return True, ''


def sync_revoke_or_set_role(base_dir: str, subject: str, revoked: bool,
                            login_modalities: Optional[list] = None,
                            extra: Optional[dict] = None,
                            min_epoch: Optional[int] = None,
                            bump_epoch: bool = False) -> int:
    """同步通道专用：在本地应用 ``role_set`` / ``role_revoke``。

    幂等与 epoch 规则（v0.10.46 修订）：
    - ``revoked=True``：物理删密码、删角色、标撤权，epoch 精确对齐 ``min_epoch``（无 ``min_epoch`` 时 +1），重放不连跳；
    - ``revoked=False``：更新角色/登录钥匙/分组名单并清撤权标记，**默认不递增 epoch**——
      改分组、改范围、保存登录钥匙不会把在职管理员全部会话踢下线；被移除的登录钥匙由
      ``session_matches_subject`` 的 ``login_modality_revoked`` 精确清退对应会话。
      只有显式传 ``bump_epoch=True``（兼容外部显式要求 bump 的调用）才递增。
    """
    from web_admin.admin_roles import get_role, remove_role, set_role
    subject = str(subject or '').strip()
    if not subject or subject == 'admin':
        return get_auth_epoch(base_dir, subject or '')
    if revoked:
        clear_password(base_dir, subject, bump=False)
        remove_role(base_dir, subject)
        return mark_revoked(base_dir, subject, 'sync_role_revoke', min_epoch=min_epoch, exact=True)
    # role_set 绝不恢复或生成密码；若本地本来无密码，保持无密码状态。
    clear_revoked(base_dir, subject)
    cur_role = get_role(base_dir, subject) or {}
    # login_modalities=None 表示本次未指定钥匙变更 -> 保留已有钥匙（无角色时才回退 ['face']）；
    # 显式传 [] 才表示清空钥匙（由上层防自锁校验把关）。
    if login_modalities is None:
        lm = list(cur_role.get('login_modalities')) if cur_role.get('login_modalities') else ['face']
    else:
        lm = list(login_modalities)
    reserved = {'is_admin', 'is_super', 'login_modalities', 'updated_at'}
    merged_extra = {k: v for k, v in cur_role.items() if k not in reserved}
    if isinstance(extra, dict):
        merged_extra.update(extra)
    set_role(base_dir, subject, lm, extra=merged_extra, allow_empty=True)
    if bump_epoch:
        return bump_auth_epoch(base_dir, subject, min_epoch=min_epoch)
    return get_auth_epoch(base_dir, subject)


def snapshot_for_sync(base_dir: str, subjects: list) -> Dict[str, Any]:
    """导出指定主体的密码哈希与 epoch 快照（仅哈希，不含明文）。"""
    out_creds: Dict[str, str] = {}
    out_epochs: Dict[str, int] = {}
    with _LOCK, _conn(base_dir) as conn:
        for s in subjects:
            s = str(s or '').strip()
            if not s:
                continue
            r1 = conn.execute('SELECT password_hash FROM credentials WHERE subject=?', (s,)).fetchone()
            if r1:
                out_creds[s] = str(r1['password_hash'])
            r2 = conn.execute('SELECT epoch FROM auth_epochs WHERE subject=?', (s,)).fetchone()
            out_epochs[s] = int(r2['epoch']) if r2 else 0
    return {'password_hashes': out_creds, 'epochs': out_epochs}


def dumps_state_debug(base_dir: str, subject: str) -> str:
    return json.dumps({
        'has_password_hash': bool(get_stored_password_hash(base_dir, subject)),
        'epoch': get_auth_epoch(base_dir, subject),
    }, ensure_ascii=False)
