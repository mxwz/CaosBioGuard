"""人员唯一身份注册表：不可变注册编号 + 可改随机登录账号 + 全局登录模式。

数据落库在 ``biometrics.db`` 的 ``bio_subject_meta`` 扩展列，沿用既有
``subject_meta`` 云边同步实体，不新增数据库文件。内部特征/角色/密码/NFC
仍以 ``subject`` 为键：历史人员保持原姓名键不变（零迁移风险），新重名
人员直接以系统生成的注册编号作为内部 subject，因此同名可完全独立。
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Optional


class SqliteIdentityStore:
    """不依赖 Fernet 密钥/生物模型的最小 SQLite 适配器，供密码登录早期阶段使用。"""

    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        self._lock = threading.RLock()

    @contextmanager
    def _conn(self):
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA busy_timeout=10000')
            yield conn
            conn.commit()
        finally:
            conn.close()

MODE_ACCOUNT = 'account'
MODE_REG_NO = 'reg_no'
VALID_MODES = (MODE_REG_NO, MODE_ACCOUNT)
MODE_SUBJECT = '__identity_login_mode__'
_ALPHABET = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'
_ACCOUNT_RE = re.compile(r'^[A-Za-z0-9]{4,32}$')


class IdentityError(ValueError):
    pass


class AmbiguousIdentityError(IdentityError):
    def __init__(self, name: str, candidates: List[dict]):
        super().__init__(f'姓名“{name}”对应多名人员，请使用注册编号或登录账号区分')
        self.name = name
        self.candidates = candidates


def _row_get(r: Any, key: str, idx: int = 0) -> Any:
    if isinstance(r, sqlite3.Row):
        return r[key]
    try:
        return r[key]
    except Exception:
        return r[idx]


def _ensure_schema_conn(conn: sqlite3.Connection) -> None:
    conn.execute(
        'CREATE TABLE IF NOT EXISTS bio_subject_meta ('
        'subject TEXT PRIMARY KEY, groups TEXT NOT NULL DEFAULT \'all\', '
        'list_type TEXT NOT NULL DEFAULT \'white\', updated_at REAL NOT NULL, '
        'reg_no TEXT NOT NULL DEFAULT \'\', display_name TEXT NOT NULL DEFAULT \'\', '
        'login_account TEXT NOT NULL DEFAULT \'\', login_mode TEXT NOT NULL DEFAULT \'\')'
    )
    cols = {str(_row_get(r, 'name', 1)) for r in conn.execute('PRAGMA table_info(bio_subject_meta)').fetchall()}
    for col, ddl in (
        ('reg_no', "ALTER TABLE bio_subject_meta ADD COLUMN reg_no TEXT NOT NULL DEFAULT ''"),
        ('display_name', "ALTER TABLE bio_subject_meta ADD COLUMN display_name TEXT NOT NULL DEFAULT ''"),
        ('login_account', "ALTER TABLE bio_subject_meta ADD COLUMN login_account TEXT NOT NULL DEFAULT ''"),
        ('login_mode', "ALTER TABLE bio_subject_meta ADD COLUMN login_mode TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in cols:
            conn.execute(ddl)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_bio_subject_reg_no "
        "ON bio_subject_meta(reg_no) WHERE reg_no <> ''"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_bio_subject_login_account "
        "ON bio_subject_meta(login_account) WHERE login_account <> ''"
    )


def ensure_identity_schema(store: Any) -> None:
    with store._lock, store._conn() as conn:
        _ensure_schema_conn(conn)


def _derive_chars(seed: str, n: int) -> str:
    h = hashlib.sha256(seed.encode('utf-8')).digest()
    out = []
    i = 0
    while len(out) < n:
        if i >= len(h):
            h = hashlib.sha256(h).digest()
            i = 0
        v = h[i]
        i += 1
        if v < 248:
            out.append(_ALPHABET[v % len(_ALPHABET)])
    s = ''.join(out)
    # 同时包含字母和数字，满足“字母+数字混合”
    if not any(c.isdigit() for c in s):
        s = s[:-1] + '7'
    if not any(c.isalpha() for c in s):
        s = s[:-1] + 'X'
    return s


def _derive_reg_no(seed: str, salt: int = 0) -> str:
    c = _derive_chars(f'caos-reg:{seed}:{salt}', 8)
    return f'REG-{c[:4]}-{c[4:]}'


def _derive_account(seed: str, salt: int = 0) -> str:
    return 'U' + _derive_chars(f'caos-account:{seed}:{salt}', 8)


def _random_reg_no() -> str:
    c = _derive_chars('rnd:' + secrets.token_hex(16), 8)
    return f'REG-{c[:4]}-{c[4:]}'


def _random_account() -> str:
    return 'U' + _derive_chars('rnd:' + secrets.token_hex(16), 8)


def _id_taken(conn: sqlite3.Connection, reg_no: str = '', login_account: str = '') -> bool:
    if reg_no:
        r = conn.execute('SELECT 1 FROM bio_subject_meta WHERE reg_no=? COLLATE NOCASE LIMIT 1', (reg_no,)).fetchone()
        if r:
            return True
    if login_account:
        r = conn.execute(
            'SELECT 1 FROM bio_subject_meta WHERE login_account=? COLLATE NOCASE OR reg_no=? COLLATE NOCASE LIMIT 1',
            (login_account, login_account)).fetchone()
        if r:
            return True
    return False


def _ensure_person_conn(conn: sqlite3.Connection, subject: str,
                        display_name: Optional[str] = None) -> Dict[str, str]:
    subject = str(subject or '').strip()
    if not subject or subject == 'admin' or subject == MODE_SUBJECT:
        raise IdentityError('无效人员标识')
    r = conn.execute(
        'SELECT subject, display_name, reg_no, login_account FROM bio_subject_meta WHERE subject=?',
        (subject,)).fetchone()
    now = time.time()
    if r is None:
        disp = str(display_name or subject).strip() or subject
        reg, acc = '', ''
        for salt in range(1000):
            cand_reg = _derive_reg_no(subject, salt)
            cand_acc = _derive_account(subject, salt)
            if not _id_taken(conn, cand_reg, cand_acc):
                reg, acc = cand_reg, cand_acc
                break
        if not reg:
            reg, acc = _unique_random_ids(conn)
        conn.execute(
            'INSERT INTO bio_subject_meta '
            '(subject, groups, list_type, updated_at, reg_no, display_name, login_account, login_mode) '
            "VALUES (?, 'all', 'white', ?, ?, ?, ?, '')",
            (subject, now, reg, disp, acc))
        return {'subject': subject, 'display_name': disp, 'reg_no': reg, 'login_account': acc}
    disp = str(_row_get(r, 'display_name', 1) or '').strip() or str(display_name or subject).strip() or subject
    reg = str(_row_get(r, 'reg_no', 2) or '').strip()
    acc = str(_row_get(r, 'login_account', 3) or '').strip()
    if not reg or not acc:
        for salt in range(1000):
            cand_reg = reg or _derive_reg_no(subject, salt)
            cand_acc = acc or _derive_account(subject, salt)
            # 排除自己当前值后检查是否被占用
            conflict = conn.execute(
                'SELECT 1 FROM bio_subject_meta WHERE subject<>? AND '
                '(reg_no=? COLLATE NOCASE OR reg_no=? COLLATE NOCASE OR login_account=? COLLATE NOCASE OR login_account=? COLLATE NOCASE) LIMIT 1',
                (subject, cand_reg, cand_acc, cand_acc, cand_reg)).fetchone()
            if not conflict:
                reg, acc = cand_reg, cand_acc
                break
        if not reg or not acc:
            reg2, acc2 = _unique_random_ids(conn)
            reg = reg or reg2
            acc = acc or acc2
    if disp != (str(_row_get(r, 'display_name', 1) or '').strip()) or reg != (str(_row_get(r, 'reg_no', 2) or '').strip()) or acc != (str(_row_get(r, 'login_account', 3) or '').strip()):
        conn.execute(
            'UPDATE bio_subject_meta SET display_name=?, reg_no=?, login_account=? WHERE subject=?',
            (disp, reg, acc, subject))
    return {'subject': subject, 'display_name': disp, 'reg_no': reg, 'login_account': acc}


def _unique_random_ids(conn: sqlite3.Connection) -> tuple:
    for _ in range(10000):
        reg, acc = _random_reg_no(), _random_account()
        if not _id_taken(conn, reg, acc):
            return reg, acc
    raise IdentityError('无法生成唯一编号')


def ensure_mode_conn(conn: sqlite3.Connection, default: str = MODE_REG_NO) -> str:
    r = conn.execute('SELECT login_mode FROM bio_subject_meta WHERE subject=?', (MODE_SUBJECT,)).fetchone()
    if r is None:
        conn.execute(
            'INSERT INTO bio_subject_meta '
            '(subject, groups, list_type, updated_at, reg_no, display_name, login_account, login_mode) '
            "VALUES (?, 'all', 'white', ?, '', '', '', ?)",
            (MODE_SUBJECT, time.time(), default if default in VALID_MODES else MODE_REG_NO))
        return default if default in VALID_MODES else MODE_REG_NO
    mode = str(_row_get(r, 'login_mode', 0) or '').strip().lower()
    if mode not in VALID_MODES:
        mode = MODE_REG_NO
        conn.execute('UPDATE bio_subject_meta SET login_mode=?, updated_at=? WHERE subject=?',
                     (mode, time.time(), MODE_SUBJECT))
    return mode


def migrate_identity(store: Any, extra_subjects: Iterable[str] = ()) -> Dict[str, Any]:
    """确保所有在册人员有唯一注册编号与随机登录账号，并建立全局模式行。

    返回本次真正新增/补齐身份字段的人员与模式行变更标记，供调用方按需补偿同步到云端；
    已完备时返回空集合，不会产生重复同步。
    """
    ensure_identity_schema(store)
    changed_subjects: List[str] = []
    mode_changed = False
    with store._lock, store._conn() as conn:
        subjects = set(str(s or '').strip() for s in extra_subjects if str(s or '').strip())
        for sql in (
            'SELECT DISTINCT subject FROM bio_templates',
            'SELECT DISTINCT subject FROM bio_enroll_log',
            'SELECT subject FROM bio_subject_meta',
        ):
            try:
                for r in conn.execute(sql).fetchall():
                    s = str(_row_get(r, 0) or '').strip()
                    if s:
                        subjects.add(s)
            except Exception:
                continue
        subjects.discard('')
        subjects.discard('admin')
        subjects.discard(MODE_SUBJECT)

        def _snap(s: str):
            r = conn.execute(
                'SELECT display_name, reg_no, login_account FROM bio_subject_meta WHERE subject=?',
                (s,)).fetchone()
            if r is None:
                return None
            return (str(_row_get(r, 0) or ''), str(_row_get(r, 1) or ''), str(_row_get(r, 2) or ''))

        before = {s: _snap(s) for s in subjects}
        mr0 = conn.execute(
            'SELECT login_mode FROM bio_subject_meta WHERE subject=?', (MODE_SUBJECT,)).fetchone()
        mode_before = str(_row_get(mr0, 0) or '') if mr0 else ''
        for s in sorted(subjects):
            _ensure_person_conn(conn, s)
        ensure_mode_conn(conn)
        for s in sorted(subjects):
            if _snap(s) != before[s]:
                changed_subjects.append(s)
        mr1 = conn.execute(
            'SELECT login_mode FROM bio_subject_meta WHERE subject=?', (MODE_SUBJECT,)).fetchone()
        mode_after = str(_row_get(mr1, 0) or '') if mr1 else ''
        if mr0 is None or mode_after != mode_before or not mode_after:
            mode_changed = True
    return {'subjects': changed_subjects, 'mode': mode_changed}


def get_login_mode(store: Any) -> str:
    ensure_identity_schema(store)
    with store._lock, store._conn() as conn:
        return ensure_mode_conn(conn)


def set_login_mode(store: Any, mode: str) -> str:
    m = str(mode or '').strip().lower()
    if m not in VALID_MODES:
        raise IdentityError('登录模式只能是 reg_no（注册编号）或 account（随机登录账号）')
    ensure_identity_schema(store)
    with store._lock, store._conn() as conn:
        ensure_mode_conn(conn)
        conn.execute('UPDATE bio_subject_meta SET login_mode=?, updated_at=? WHERE subject=?',
                     (m, time.time(), MODE_SUBJECT))
    return m


def get_person(store: Any, subject: str) -> Dict[str, str]:
    ensure_identity_schema(store)
    with store._lock, store._conn() as conn:
        return _ensure_person_conn(conn, subject)


def list_people(store: Any) -> List[Dict[str, str]]:
    ensure_identity_schema(store)
    with store._lock, store._conn() as conn:
        rows = conn.execute(
            "SELECT subject, display_name, reg_no, login_account FROM bio_subject_meta "
            "WHERE subject NOT IN ('admin', ?) ORDER BY display_name COLLATE NOCASE, reg_no",
            (MODE_SUBJECT,)).fetchall()
        return [{'subject': str(_row_get(r, 'subject', 0)), 'display_name': str(_row_get(r, 'display_name', 1)),
                 'reg_no': str(_row_get(r, 'reg_no', 2)), 'login_account': str(_row_get(r, 'login_account', 3))}
                for r in rows if str(_row_get(r, 'reg_no', 2) or '').strip()]


def find_by_display_name(store: Any, name: str) -> List[Dict[str, str]]:
    n = str(name or '').strip()
    if not n:
        return []
    return [p for p in list_people(store) if p['display_name'] == n]


def resolve_ref(store: Any, identifier: str, allow_name: bool = True) -> str:
    """把注册编号/登录账号/唯一姓名解析为内部 subject；歧义姓名抛异常。"""
    ident = str(identifier or '').strip()
    if not ident:
        return ''
    if ident == 'admin':
        return 'admin'
    ensure_identity_schema(store)
    with store._lock, store._conn() as conn:
        r = conn.execute(
            'SELECT subject FROM bio_subject_meta WHERE subject=?', (ident,)).fetchone()
        if r and str(_row_get(r, 0)) == ident:
            return ident
        r = conn.execute(
            'SELECT subject FROM bio_subject_meta WHERE (reg_no=? COLLATE NOCASE OR login_account=? COLLATE NOCASE) '
            'AND subject NOT IN (?, ?) LIMIT 1',
            (ident, ident, MODE_SUBJECT, 'admin')).fetchone()
        if r:
            return str(_row_get(r, 0))
        if allow_name:
            rows = conn.execute(
                'SELECT subject, display_name, reg_no, login_account FROM bio_subject_meta '
                'WHERE display_name=? AND subject NOT IN (?, ?)',
                (ident, MODE_SUBJECT, 'admin')).fetchall()
            if len(rows) == 1:
                return str(_row_get(rows[0], 0))
            if len(rows) > 1:
                raise AmbiguousIdentityError(ident, [
                    {'subject': str(_row_get(x, 0)), 'display_name': str(_row_get(x, 1)),
                     'reg_no': str(_row_get(x, 2)), 'login_account': str(_row_get(x, 3))}
                    for x in rows])
    return ''


def resolve_login_identifier(store: Any, identifier: str) -> str:
    """按当前全局模式只认一种登录标识；内置 admin 由调用方另行处理。"""
    ident = str(identifier or '').strip()
    if not ident:
        return ''
    mode = get_login_mode(store)
    col = 'login_account' if mode == MODE_ACCOUNT else 'reg_no'
    ensure_identity_schema(store)
    with store._lock, store._conn() as conn:
        r = conn.execute(
            f'SELECT subject FROM bio_subject_meta WHERE {col}=? COLLATE NOCASE '
            'AND subject NOT IN (?, ?) LIMIT 1',
            (ident, MODE_SUBJECT, 'admin')).fetchone()
        return str(_row_get(r, 0)) if r else ''


def create_person(store: Any, display_name: str, subject_ref: Optional[str] = None) -> Dict[str, str]:
    disp = str(display_name or '').strip()
    if not disp:
        raise IdentityError('姓名不能为空')
    ensure_identity_schema(store)
    with store._lock, store._conn() as conn:
        ensure_mode_conn(conn)
        reg, acc = _unique_random_ids(conn)
        subject = str(subject_ref or reg).strip()
        if not subject or subject in ('admin', MODE_SUBJECT):
            raise IdentityError('无效人员标识')
        if conn.execute('SELECT 1 FROM bio_subject_meta WHERE subject=?', (subject,)).fetchone():
            raise IdentityError('该人员标识已存在')
        conn.execute(
            'INSERT INTO bio_subject_meta '
            '(subject, groups, list_type, updated_at, reg_no, display_name, login_account, login_mode) '
            "VALUES (?, 'all', 'white', ?, ?, ?, ?, '')",
            (subject, time.time(), reg, disp, acc))
        return {'subject': subject, 'display_name': disp, 'reg_no': reg, 'login_account': acc}


def update_login_account(store: Any, subject: str, new_account: str) -> Dict[str, str]:
    subj = str(subject or '').strip()
    acc = str(new_account or '').strip().upper()
    if subj in ('', 'admin', MODE_SUBJECT):
        raise IdentityError('内置超级管理员或无效人员不能修改登录账号')
    if not _ACCOUNT_RE.match(acc):
        raise IdentityError('登录账号只能为 4-32 位字母或数字')
    if not any(c.isdigit() for c in acc) or not any(c.isalpha() for c in acc):
        raise IdentityError('登录账号必须同时包含字母和数字')
    if acc.lower() == 'admin':
        raise IdentityError('登录账号不能与内置管理员 admin 冲突')
    ensure_identity_schema(store)
    with store._lock, store._conn() as conn:
        person = _ensure_person_conn(conn, subj)
        conflict = conn.execute(
            'SELECT 1 FROM bio_subject_meta WHERE subject<>? AND '
            '(login_account=? COLLATE NOCASE OR reg_no=? COLLATE NOCASE) AND subject<>? LIMIT 1',
            (subj, acc, acc, MODE_SUBJECT)).fetchone()
        if conflict:
            raise IdentityError('该登录账号已被占用')
        conn.execute('UPDATE bio_subject_meta SET login_account=?, updated_at=? WHERE subject=?',
                     (acc, time.time(), subj))
        person['login_account'] = acc
        return person


def subject_meta_fields_conn(conn: sqlite3.Connection, subject: str) -> Dict[str, str]:
    """在调用方已有事务连接内解析身份字段，避免嵌套连接造成 SQLite 锁等待。"""
    subj = str(subject or '').strip()
    if not subj or subj in ('admin', MODE_SUBJECT):
        return {}
    _ensure_schema_conn(conn)
    p = _ensure_person_conn(conn, subj)
    return {'reg_no': p['reg_no'], 'display_name': p['display_name'], 'login_account': p['login_account']}


def subject_meta_fields(store: Any, subject: str) -> Dict[str, str]:
    """返回 subject_meta 同步项所需身份字段（兼容缺失）。"""
    subj = str(subject or '').strip()
    if not subj or subj in ('admin', MODE_SUBJECT):
        return {}
    p = get_person(store, subj)
    return {'reg_no': p['reg_no'], 'display_name': p['display_name'], 'login_account': p['login_account']}


def mode_meta_fields(store: Any) -> Dict[str, str]:
    return {'subject': MODE_SUBJECT, 'login_mode': get_login_mode(store), 'groups': 'all', 'list_type': 'white'}
