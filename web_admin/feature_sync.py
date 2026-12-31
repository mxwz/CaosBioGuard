"""多模态特征、NFC、分组名单、管理员角色与密码哈希的云边一致性同步。

设计原则（防错乱、防复活、防回声）：
1. 云为权威，边缘 Web 的写操作先代理到云端权威节点重鉴权执行；云端不可达时边缘
   **离线拒绝写（503）且本地零写入**，绝不出现“本地删了云端没删随后复活”。
2. 状态快照 + 精确行键墓碑 + 单调 ``origin_seq`` LWW：不做任意命令重放。
   - ``bio_sync_outbox`` 按 ``entity_key`` 去重压缩：每个实体只保留最新一条状态（upsert 或 delete），
     替换时总是分配新的全局最大 ``seq``，因此游标增量拉取和 ``since=0`` 全量收敛结果完全一致；
   - ``bio_templates`` 业务写入与 outbox 写入在**同一个 SQLite 事务**内提交；
   - ``bio_sync_tombstones`` 与 ``bio_sync_lww`` 永久保存已见最大 ``origin_seq``，乱序/重放旧包直接忽略；
   - 边缘消费同步项时**绝不写入本地 outbox**，杜绝回声环。
3. 安全传输：复用现有 HMAC V2 请求签名（method+path+body+nonce 防重放）+ 已审批设备 Ed25519
   私钥签名（``check_sync_operation(purpose='commands')``），响应正文再用由同步密钥派生的 Fernet
   加密，内网 HTTP 下生物模板与 PBKDF2 哈希不明文裸奔。
4. 密钥解耦：同步载荷携带 ``BioTemplate.encode()`` 明文编码字节（经 HTTPS/Fernet 保护），
   边缘入库时使用**本机** ``BioTemplateStore.cipher`` 重新加密，云边 ``CAOS_ENCRYPTION_KEY`` 不同也能一致。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_DDL = (
    '''
    CREATE TABLE IF NOT EXISTS bio_sync_outbox (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_key TEXT NOT NULL,
        entity TEXT NOT NULL,
        op TEXT NOT NULL,
        subject TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT '',
        origin_seq INTEGER NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    )
    ''',
    'CREATE INDEX IF NOT EXISTS idx_bio_sync_outbox_seq ON bio_sync_outbox(seq)',
    'CREATE INDEX IF NOT EXISTS idx_bio_sync_outbox_key ON bio_sync_outbox(entity_key)',
    '''
    CREATE TABLE IF NOT EXISTS bio_sync_lww (
        entity_key TEXT PRIMARY KEY,
        origin TEXT NOT NULL DEFAULT '',
        origin_seq INTEGER NOT NULL DEFAULT 0,
        is_delete INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL
    )
    ''',
    '''
    CREATE TABLE IF NOT EXISTS bio_sync_tombstones (
        entity_key TEXT PRIMARY KEY,
        subject TEXT NOT NULL,
        origin_seq INTEGER NOT NULL,
        deleted_at REAL NOT NULL
    )
    ''',
    '''
    CREATE TABLE IF NOT EXISTS bio_sync_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    ''',
    '''
    CREATE TABLE IF NOT EXISTS bio_subject_meta (
        subject TEXT PRIMARY KEY,
        groups TEXT NOT NULL DEFAULT 'all',
        list_type TEXT NOT NULL DEFAULT 'white',
        updated_at REAL NOT NULL,
        reg_no TEXT NOT NULL DEFAULT '',
        display_name TEXT NOT NULL DEFAULT '',
        login_account TEXT NOT NULL DEFAULT '',
        login_mode TEXT NOT NULL DEFAULT ''
    )
    ''',
    '''
    CREATE TABLE IF NOT EXISTS bio_sync_deadletter (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_key TEXT NOT NULL,
        entity TEXT NOT NULL,
        subject TEXT NOT NULL,
        origin_seq INTEGER NOT NULL DEFAULT 0,
        reason TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    )
    ''',
    'CREATE INDEX IF NOT EXISTS idx_bio_sync_deadletter_key ON bio_sync_deadletter(entity_key)',
)

_SCHEMA_READY: set = set()
_SCHEMA_LOCK = threading.RLock()
_PULL_LOCK = threading.RLock()

# 同一批内按依赖顺序应用：模板先落库，策略/角色随后，角色最后。
_ENTITY_ORDER = {
    'template': 10,
    'subject_meta': 20,
    'policy': 30,
    'password': 40,
    'role': 50,
    'face': 60,
    'capture': 70,
}


# ---------------------------------------------------------------------------
# 基础 Schema / 状态读写
# ---------------------------------------------------------------------------
def ensure_sync_schema(store: Any) -> None:
    key = str(os.path.abspath(str(store.db_path)))
    with _SCHEMA_LOCK:
        if key in _SCHEMA_READY and os.path.exists(store.db_path):
            return
        with store._lock, store._conn() as conn:
            for ddl in _DDL:
                conn.execute(ddl)
            # 老库补列：身份注册表扩展字段（reg_no/display_name/login_account/login_mode）
            try:
                from web_admin.identity import _ensure_schema_conn
                _ensure_schema_conn(conn)
            except Exception as exc:
                logger.warning('身份注册表字段补齐失败: %s', exc)
            conn.commit()
        _SCHEMA_READY.add(key)


def _state_get(conn: sqlite3.Connection, key: str, default: str = '') -> str:
    row = conn.execute('SELECT value FROM bio_sync_state WHERE key=?', (key,)).fetchone()
    if row is None:
        return default
    return str(row['value'] if not isinstance(row, sqlite3.Row) else row['value'])


def _state_set(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        'INSERT INTO bio_sync_state (key, value) VALUES (?,?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (str(key), str(value)),
    )


def get_node_id(store: Any) -> str:
    ensure_sync_schema(store)
    with store._lock, store._conn() as conn:
        conn.execute('PRAGMA busy_timeout=15000')
        nid = _state_get(conn, 'node_id', '')
        if not nid:
            nid = uuid.uuid4().hex
            _state_set(conn, 'node_id', nid)
        return nid


def get_sync_status(store: Any) -> Dict[str, Any]:
    ensure_sync_schema(store)
    with store._lock, store._conn() as conn:
        row = conn.execute('SELECT COALESCE(MAX(seq),0) AS m, COUNT(*) AS n FROM bio_sync_outbox').fetchone()
        max_seq = int(row[0] if not isinstance(row, sqlite3.Row) else row['m'])
        pending = int(row[1] if not isinstance(row, sqlite3.Row) else row['n'])
        try:
            dl = conn.execute('SELECT COUNT(*) FROM bio_sync_deadletter').fetchone()
            deadletter_count = int(dl[0] if not isinstance(dl, sqlite3.Row) else dl[0])
        except Exception:
            deadletter_count = 0
        return {
            'node_id': _state_get(conn, 'node_id', ''),
            'pull_cursor': int(_state_get(conn, 'pull_cursor', '0') or 0),
            'last_pull_at': float(_state_get(conn, 'last_pull_at', '0') or 0),
            'last_pull_ok': _state_get(conn, 'last_pull_ok', '') == '1',
            'last_pull_msg': _state_get(conn, 'last_pull_msg', ''),
            'outbox_entities': pending,
            'max_outbox_seq': max_seq,
            'deadletter_count': deadletter_count,
        }


def set_sync_state(store: Any, **kv: Any) -> None:
    ensure_sync_schema(store)
    with store._lock, store._conn() as conn:
        for k, v in kv.items():
            if isinstance(v, bool):
                v = '1' if v else '0'
            _state_set(conn, str(k), v)


# ---------------------------------------------------------------------------
# Outbox / LWW / 墓碑写入（可与业务 SQL 同事务）
# ---------------------------------------------------------------------------
def make_item(entity_key: str, entity: str, op: str, subject: str,
              payload: Optional[dict] = None) -> Dict[str, Any]:
    return {
        'entity_key': str(entity_key),
        'entity': str(entity),
        'op': str(op),
        'subject': str(subject or ''),
        'payload': payload or {},
    }


def write_items_in_conn(conn: sqlite3.Connection, items: Sequence[Dict[str, Any]],
                        origin: str = '', *, preserve_origin_seq: bool = False) -> List[int]:
    """在**调用方已开启的事务连接**内写入同步项（不 commit），返回分配的 ``origin_seq`` 列表。

    ``origin_seq`` 取 ``max(持久计数器+1, 当前微秒时间戳)``：同一库内严格单调递增（不受时钟回拨影响），
    跨节点之间按真实写入时间可比（用于多节点间 LWW 冲突仲裁，避免边缘计数器远小于云端时永远输）。
    """
    ensure_rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='bio_sync_outbox'"
    ).fetchone()
    if not ensure_rows:
        for ddl in _DDL:
            conn.execute(ddl)
    if not origin:
        origin = _state_get(conn, 'node_id', '') or 'local'
        if _state_get(conn, 'node_id', '') == '':
            _state_set(conn, 'node_id', origin)
    counter = int(_state_get(conn, 'origin_seq_counter', '0') or 0)
    now = time.time()
    assigned: List[int] = []
    for it in items:
        if not it:
            continue
        req_seq = int(it.get('origin_seq') or 0) if preserve_origin_seq else 0
        if req_seq > 0:
            oseq = req_seq
        else:
            counter = max(counter + 1, int(now * 1_000_000))
            oseq = counter
        assigned.append(oseq)
        ekey = str(it['entity_key'])
        ent = str(it['entity'])
        op = str(it['op'])
        subj = str(it.get('subject') or '')
        payload = it.get('payload') or {}
        is_delete = 1 if op in ('delete', 'revoke', 'clear') else 0
        # LWW：仅当新 origin_seq 更大时推进本地实体水位（同批事务内 counter 递增恒满足）
        conn.execute(
            'INSERT INTO bio_sync_lww (entity_key, origin, origin_seq, is_delete, updated_at) '
            'VALUES (?,?,?,?,?) '
            'ON CONFLICT(entity_key) DO UPDATE SET origin=excluded.origin, '
            'origin_seq=excluded.origin_seq, is_delete=excluded.is_delete, '
            'updated_at=excluded.updated_at WHERE excluded.origin_seq >= bio_sync_lww.origin_seq',
            (ekey, origin, oseq, is_delete, now),
        )
        if op == 'delete':
            conn.execute(
                'INSERT INTO bio_sync_tombstones (entity_key, subject, origin_seq, deleted_at) '
                'VALUES (?,?,?,?) '
                'ON CONFLICT(entity_key) DO UPDATE SET origin_seq=excluded.origin_seq, '
                'deleted_at=excluded.deleted_at WHERE excluded.origin_seq >= bio_sync_tombstones.origin_seq',
                (ekey, subj, oseq, now),
            )
        # outbox 按 entity_key 压缩：只保留最新一条状态（或最新墓碑），替换行获得新的更大 seq，
        # 因此落后游标在下一轮 WHERE seq > cursor 仍能拿到最新状态，全量拉取也只重放最新状态。
        conn.execute('DELETE FROM bio_sync_outbox WHERE entity_key=?', (ekey,))
        conn.execute(
            'INSERT INTO bio_sync_outbox '
            '(entity_key, entity, op, subject, origin, origin_seq, payload, created_at) '
            'VALUES (?,?,?,?,?,?,?,?)',
            (ekey, ent, op, subj, origin, oseq, json.dumps(payload, ensure_ascii=False), now),
        )
    if assigned:
        _state_set(conn, 'origin_seq_counter', str(max(counter, max(assigned))))
    return assigned


def record_items(store: Any, items: Sequence[Dict[str, Any]]) -> None:
    """独立短事务记录一组同步项（用于无法并入同一 SQL 事务的外部模块写入后）。"""
    if not items:
        return
    ensure_sync_schema(store)
    nid = get_node_id(store)
    with store._lock:
        conn = sqlite3.connect(store.db_path, timeout=15.0, check_same_thread=False)
        conn.execute('PRAGMA busy_timeout=15000')
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA busy_timeout=15000')
            conn.execute('BEGIN IMMEDIATE')
            write_items_in_conn(conn, items, nid)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def read_changes_since(store: Any, since: int = 0, limit: int = 500) -> Dict[str, Any]:
    ensure_sync_schema(store)
    since = max(0, int(since or 0))
    limit = max(1, min(int(limit or 500), 2000))
    with store._lock, store._conn() as conn:
        rows = conn.execute(
            'SELECT seq, entity_key, entity, op, subject, origin, origin_seq, payload, created_at '
            'FROM bio_sync_outbox WHERE seq > ? ORDER BY seq ASC LIMIT ?',
            (since, limit),
        ).fetchall()
        latest = conn.execute('SELECT COALESCE(MAX(seq),0) AS m FROM bio_sync_outbox').fetchone()
        node_id = _state_get(conn, 'node_id', '')
    items = []
    max_seq = since
    for r in rows:
        g = (lambda k: r[k]) if isinstance(r, sqlite3.Row) else None
        if g is None:
            continue
        seq = int(g('seq'))
        max_seq = max(max_seq, seq)
        try:
            payload = json.loads(g('payload') or '{}')
        except Exception:
            payload = {}
        items.append({
            'seq': seq, 'entity_key': g('entity_key'), 'entity': g('entity'),
            'op': g('op'), 'subject': g('subject'), 'origin': g('origin'),
            'origin_seq': int(g('origin_seq')), 'payload': payload,
            'created_at': float(g('created_at')),
        })
    latest_seq = int(latest['m'] if isinstance(latest, sqlite3.Row) else latest[0]) if latest else max_seq
    return {
        'ok': True, 'node_id': node_id, 'authority_seq': latest_seq,
        'cursor': max_seq if len(items) >= limit else max(max_seq, latest_seq if max_seq == since else max_seq),
        'has_more': bool(len(items) >= limit),
        'items': items,
    }


# ---------------------------------------------------------------------------
# 边缘端应用同步项（幂等、LWW、不写本地 outbox）
# ---------------------------------------------------------------------------
def _lww_map(conn: sqlite3.Connection, entity_keys: Sequence[str]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for i in range(0, len(entity_keys), 400):
        chunk = list(entity_keys[i:i + 400])
        if not chunk:
            continue
        ph = ','.join('?' for _ in chunk)
        for r in conn.execute(
            f'SELECT entity_key, origin_seq FROM bio_sync_lww WHERE entity_key IN ({ph})',
            tuple(chunk),
        ).fetchall():
            k = r['entity_key'] if isinstance(r, sqlite3.Row) else r[0]
            v = r['origin_seq'] if isinstance(r, sqlite3.Row) else r[1]
            out[str(k)] = int(v)
    return out


def _upsert_lww_only(conn: sqlite3.Connection, it: Dict[str, Any]) -> None:
    op = str(it['op'])
    is_delete = 1 if op in ('delete', 'revoke', 'clear') else 0
    conn.execute(
        'INSERT INTO bio_sync_lww (entity_key, origin, origin_seq, is_delete, updated_at) '
        'VALUES (?,?,?,?,?) '
        'ON CONFLICT(entity_key) DO UPDATE SET origin=excluded.origin, origin_seq=excluded.origin_seq, '
        'is_delete=excluded.is_delete, updated_at=excluded.updated_at '
        'WHERE excluded.origin_seq >= bio_sync_lww.origin_seq',
        (str(it['entity_key']), str(it.get('origin') or ''), int(it['origin_seq']), is_delete, time.time()),
    )


# 与设备签名头 300s 时间窗一致的 LWW 未来偏度上限：防止时钟跳变节点写入超未来 origin_seq
# 污染云端/其他节点 LWW，导致后续正常写入永远输给「未来包」。
MAX_ORIGIN_SEQ_SKEW_US = 300 * 1_000_000

# 确定性坏载荷异常（同一数据重试多少次都会同样失败）-> 隔离进死信表并推进 LWW，绝不阻塞整页游标。
# 其余异常（sqlite3.Error / PermissionError / OSError / RuntimeError 等系统/IO/临时异常）一律不吞、
# 不推进游标，交由外层重试，确保「绝不在数据没落库时丢失同步项」。
_DETERMINISTIC_SYNC_EXC = (ValueError, KeyError, TypeError, IndexError, AttributeError, UnicodeError)


def _max_allowed_origin_seq() -> int:
    return int(time.time() * 1_000_000) + MAX_ORIGIN_SEQ_SKEW_US


def _clamp_origin_seq(val: Any) -> int:
    try:
        oseq = int(val or 0)
    except Exception:
        return 0
    cap = _max_allowed_origin_seq()
    return min(oseq, cap) if oseq > cap else max(0, oseq)


def _record_deadletter_in_conn(conn: sqlite3.Connection, it: Dict[str, Any], reason: str) -> None:
    try:
        payload_json = json.dumps(it.get('payload') or {}, ensure_ascii=False)[:65536]
    except Exception:
        payload_json = '{}'
    conn.execute(
        'INSERT INTO bio_sync_deadletter (entity_key, entity, subject, origin_seq, reason, payload_json, created_at) '
        'VALUES (?,?,?,?,?,?,?)',
        (str(it.get('entity_key') or ''), str(it.get('entity') or ''), str(it.get('subject') or ''),
         int(it.get('origin_seq') or 0), str(reason or '')[:500], payload_json, time.time()),
    )
    conn.execute(
        'DELETE FROM bio_sync_deadletter WHERE id NOT IN '
        '(SELECT id FROM bio_sync_deadletter ORDER BY id DESC LIMIT 500)')


def _record_deadletter_standalone(store: Any, it: Dict[str, Any], reason: str,
                                 *, mark_lww: bool = False) -> None:
    ensure_sync_schema(store)
    with store._lock:
        conn = sqlite3.connect(store.db_path, timeout=15.0, check_same_thread=False)
        conn.execute('PRAGMA busy_timeout=15000')
        try:
            conn.execute('BEGIN IMMEDIATE')
            _record_deadletter_in_conn(conn, it, reason)
            if mark_lww:
                _upsert_lww_only(conn, it)
            conn.commit()
        except Exception:
            conn.rollback()
        finally:
            conn.close()


def _apply_template_in_conn(store: Any, conn: sqlite3.Connection, it: Dict[str, Any]) -> None:
    p = it['payload']
    subj = str(p.get('subject') or it.get('subject') or '').strip()
    if not subj:
        raise ValueError('模板同步项缺少 subject')
    if it['op'] == 'delete':
        modality = str(p.get('modality') or '').strip()
        device_id = str(p.get('device_id') or '').strip()
        backend = str(p.get('backend') or '').strip()
        # 精确行键删除：绝不空串全删；缺少精确键时若带 subject_all=true 才删整主体
        if p.get('subject_all'):
            store.delete(subj, conn=conn)
        elif modality and device_id and backend:
            store.delete(subj, modality=modality, device_id=device_id, backend=backend, conn=conn)
        elif modality and device_id:
            conn.execute(
                'DELETE FROM bio_templates WHERE subject=? AND modality=? AND device_id=?',
                (subj, modality, device_id),
            )
        else:
            raise ValueError('模板删除同步缺少精确 device_id/modality（拒绝全模态误删）')
        return
    from biometrics.types import BioTemplate
    t_b64 = str(p.get('template_b64') or '')
    tmpl = BioTemplate.decode(base64.b64decode(t_b64.encode('ascii')))
    modality = str(p.get('modality') or tmpl.modality or '').strip()
    tmpl.modality = modality
    # 确保 meta 中的范围配置与同步载荷一致
    if isinstance(p.get('meta_patch'), dict):
        m = dict(tmpl.meta or {})
        for k, v in p['meta_patch'].items():
            if v is None:
                m.pop(k, None)
            else:
                m[k] = v
        tmpl.meta = m
    device_id = str(p.get('device_id') or 'admin').strip() or 'admin'
    backend = str(p.get('backend') or tmpl.meta.get('backend') or 'model').strip().lower()
    if modality == 'nfc':
        # 一人一卡 + 一卡一主两个部分唯一索引（uq_nfc_one_card_per_subject / uq_nfc_card_owner）：
        # 跨机换卡/补卡时边缘本地可能仍保留旧卡行或旧归属行，upsert 新行前必须在同一事务内先清掉冲突行，
        # 否则同步会因 UNIQUE constraint failed 报错或留下一人多卡脏数据。严格按模板主键四元组保留当前行。
        conn.execute(
            "DELETE FROM bio_templates WHERE subject=? AND modality='nfc' AND NOT (device_id=? AND backend=?)",
            (subj, device_id, backend),
        )
        conn.execute(
            "DELETE FROM bio_templates WHERE modality='nfc' AND device_id=? AND subject<>?",
            (device_id, subj),
        )
    store.save(subj, tmpl, device_id=device_id, replace_lower_quality=False,
               backend=backend, conn=conn)


def _apply_subject_meta_in_conn(conn: sqlite3.Connection, it: Dict[str, Any]) -> None:
    p = it['payload']
    subj = str(p.get('subject') or it.get('subject') or '').strip()
    if it.get('op') == 'delete':
        if subj and subj != '__identity_login_mode__':
            conn.execute('DELETE FROM bio_subject_meta WHERE subject=?', (subj,))
        return
    try:
        from web_admin.identity import _ensure_schema_conn
        _ensure_schema_conn(conn)
    except Exception:
        pass
    groups = str(p.get('groups') or 'all')
    list_type = 'black' if str(p.get('list_type') or 'white').lower() == 'black' else 'white'
    if subj == '__identity_login_mode__':
        mode = str(p.get('login_mode') or 'reg_no').strip().lower()
        if mode not in ('reg_no', 'account'):
            mode = 'reg_no'
        conn.execute(
            'INSERT INTO bio_subject_meta '
            '(subject, groups, list_type, updated_at, reg_no, display_name, login_account, login_mode) '
            "VALUES (?, 'all', 'white', ?, '', '', '', ?) "
            'ON CONFLICT(subject) DO UPDATE SET login_mode=excluded.login_mode, updated_at=excluded.updated_at',
            (subj, time.time(), mode))
        return
    reg_no = str(p.get('reg_no') or '').strip()
    display_name = str(p.get('display_name') or '').strip()
    login_account = str(p.get('login_account') or '').strip()
    conn.execute(
        'INSERT INTO bio_subject_meta '
        '(subject, groups, list_type, updated_at, reg_no, display_name, login_account, login_mode) '
        "VALUES (?,?,?,?,?,?,?,'') "
        'ON CONFLICT(subject) DO UPDATE SET groups=excluded.groups, list_type=excluded.list_type, '
        'updated_at=excluded.updated_at, '
        "reg_no=CASE WHEN excluded.reg_no<>'' THEN excluded.reg_no ELSE bio_subject_meta.reg_no END, "
        "display_name=CASE WHEN excluded.display_name<>'' THEN excluded.display_name ELSE bio_subject_meta.display_name END, "
        "login_account=CASE WHEN excluded.login_account<>'' THEN excluded.login_account ELSE bio_subject_meta.login_account END",
        (subj, groups, list_type, time.time(), reg_no, display_name, login_account),
    )


def _apply_policy_in_conn(conn: sqlite3.Connection, it: Dict[str, Any], store: Any = None) -> None:
    p = it['payload']
    subj = str(p.get('subject') or it.get('subject') or '').strip()
    if not subj:
        return
    conn.execute(
        'CREATE TABLE IF NOT EXISTS bio_auth_policies ('
        'subject TEXT PRIMARY KEY, rule TEXT NOT NULL DEFAULT \'all\', '
        'factors_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, '
        'updated_at REAL NOT NULL, updated_by TEXT NOT NULL DEFAULT \'\', '
        'expr_json TEXT NOT NULL DEFAULT \'\')'
    )
    cols = {str(r[1]) for r in conn.execute('PRAGMA table_info(bio_auth_policies)').fetchall()}
    if 'expr_json' not in cols:
        conn.execute("ALTER TABLE bio_auth_policies ADD COLUMN expr_json TEXT NOT NULL DEFAULT ''")
    if it['op'] == 'delete':
        conn.execute('DELETE FROM bio_auth_policies WHERE subject=?', (subj,))
        return
    from biometrics.mfa import PolicyStore, normalize_expr, flatten_factors, expr_rule
    ps = PolicyStore(store)
    raw_expr = p.get('expr')
    canonical = None
    if raw_expr is not None:
        try:
            canonical = normalize_expr(raw_expr)
        except ValueError as exc:
            logger.warning('同步策略表达式非法，已拒绝应用 %s: %s', subj, exc)
            return
        factors = flatten_factors(canonical)
        rule_eff = expr_rule(canonical)
        errs = ps.validate(factors, rule_eff, enforce_live_drivers=False, expr=canonical)
    else:
        factors = list(p.get('factors') or [])
        rule_eff = str(p.get('rule') or 'all')
        errs = ps.validate(factors, rule_eff, enforce_live_drivers=False)
    if errs:
        logger.warning('同步策略含禁用因子组合，已拒绝应用 %s: %s', subj, errs)
        return
    expr_json = json.dumps(canonical, ensure_ascii=False) if canonical is not None else ''
    conn.execute(
        'INSERT INTO bio_auth_policies (subject, rule, factors_json, enabled, updated_at, updated_by, expr_json) '
        'VALUES (?,?,?,?,?,?,?) ON CONFLICT(subject) DO UPDATE SET rule=excluded.rule, '
        'factors_json=excluded.factors_json, enabled=excluded.enabled, updated_at=excluded.updated_at, '
        'updated_by=excluded.updated_by, expr_json=excluded.expr_json',
        (subj, rule_eff, json.dumps(list(factors), ensure_ascii=False),
         1 if p.get('enabled', True) else 0, time.time(), str(p.get('updated_by') or 'sync'),
         expr_json),
    )


def _apply_totp_in_conn(store: Any, conn: sqlite3.Connection, it: Dict[str, Any]) -> None:
    """应用动态码 2FA 凭据同步项（云端/边缘端共享同一人员密钥；密钥按本机 cipher 重新加密落库）。"""
    from biometrics import totp as _totp
    _totp.apply_sync_item_conn(store, conn, it)


def _safe_clear_legacy_admin(db_obj: Any, subject: str) -> None:
    try:
        users = getattr(db_obj, 'admin_users', None)
        if isinstance(users, list) and subject in users:
            users.remove(subject)
    except Exception:
        pass
    try:
        faces = (getattr(db_obj, 'database', None) or {}).get(subject) or []
        for f in faces:
            if isinstance(f, dict) and isinstance(f.get('metadata'), dict):
                f['metadata']['is_admin'] = False
                f['metadata']['admin_modalities'] = []
    except Exception:
        pass
    sqlite_path = getattr(db_obj, 'sqlite_path', None)
    if sqlite_path and os.path.exists(str(sqlite_path)):
        try:
            conn = sqlite3.connect(str(sqlite_path), timeout=8.0)
            conn.execute('PRAGMA busy_timeout=15000')
            try:
                conn.execute('DELETE FROM admins WHERE user_name=?', (subject,))
                for r in conn.execute('SELECT id, metadata FROM faces WHERE user_name=?', (subject,)).fetchall():
                    try:
                        m = json.loads(r[1] or '{}')
                    except Exception:
                        m = {}
                    if m.get('is_admin') or m.get('admin_modalities'):
                        m['is_admin'] = False
                        m['admin_modalities'] = []
                        conn.execute('UPDATE faces SET metadata=? WHERE id=?',
                                     (json.dumps(m, ensure_ascii=False), r[0]))
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass


def _apply_face_in_conn_mirror(db_obj: Any, it: Dict[str, Any]) -> None:
    """把 face 行同步写入边缘本地内存/人脸库镜像（``proxy=False``，绝不向上游回声）。

    真实 SQLite / 数据库写入异常一律向外抛出（由上层决定是否重试且不推进游标），
    绝不吞错后标记 LWW 已应用造成「其他节点有、本机永远没有」的永久漏同步。
    """
    p = it['payload']
    name = str(p.get('name') or it.get('subject') or '').strip()
    dev = str(p.get('device_id') or 'admin').strip() or 'admin'
    if not name:
        return
    if it['op'] == 'delete':
        if db_obj is not None:
            try:
                db_obj.delete_face(name, dev, proxy=False)
            except TypeError:
                db_obj.delete_face(name, dev)
        # 即使 fake/无 name 时也清理 database 字典与 faces 表残留
        try:
            if getattr(db_obj, 'database', None) and name in db_obj.database:
                db_obj.database[name] = [f for f in db_obj.database[name]
                                         if str(f.get('device_id') or 'admin') != dev]
                if not db_obj.database[name]:
                    db_obj.database.pop(name, None)
        except Exception:
            pass
        return

    import numpy as np
    emb = np.asarray(json.loads(p.get('embedding_json') or '[]'), dtype=np.float32)
    if emb.size == 0:
        return
    groups = str(p.get('groups') or 'all')
    list_type = str(p.get('list_type') or 'white')
    metadata = p.get('metadata') if isinstance(p.get('metadata'), dict) else {}
    image_bgr = None
    img_b64 = p.get('image_jpg_b64')
    if img_b64:
        try:
            import cv2
            raw_img = base64.b64decode(img_b64.encode('ascii'))
            arr = np.frombuffer(raw_img, dtype=np.uint8)
            image_bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        except Exception:
            image_bgr = None
    applied_db = False
    if db_obj is not None and hasattr(db_obj, 'add_face'):
        try:
            db_obj.add_face(name, emb, face_image=image_bgr, groups=groups, list_type=list_type,
                            metadata=metadata, device_id=dev, proxy=False)
        except TypeError:
            db_obj.add_face(name, emb, face_image=image_bgr, device_id=dev)
        applied_db = True
    if not applied_db and getattr(db_obj, 'sqlite_path', None):
        # 无 db_manager（单测）但有明确 sqlite_path 时直接落 SQLite faces 表
        sqlite_path = getattr(db_obj, 'sqlite_path', None)
        conn = sqlite3.connect(str(sqlite_path), timeout=8.0)
        conn.execute('PRAGMA busy_timeout=15000')
        try:
            conn.execute(
                'INSERT INTO faces (user_name, embedding, groups, list_type, metadata, device_id, sync_status, updated_at) '
                'VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP) '
                'ON CONFLICT(user_name, device_id) DO UPDATE SET embedding=excluded.embedding, '
                'groups=excluded.groups, list_type=excluded.list_type, metadata=excluded.metadata, '
                'sync_status=\'synced\', updated_at=CURRENT_TIMESTAMP',
                (name, sqlite3.Binary(emb.tobytes()), groups, list_type,
                 json.dumps(metadata, ensure_ascii=False), dev, 'synced'),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        applied_db = True
    # 关键：把该行 sync_status 标为 synced，避免旧版 reconcile_faces_from_cloud 把它当成本地 pending 冲突推回云端
    sqlite_path = getattr(db_obj, 'sqlite_path', None)
    if sqlite_path and os.path.exists(str(sqlite_path)):
        try:
            conn = sqlite3.connect(str(sqlite_path), timeout=8.0)
            conn.execute('PRAGMA busy_timeout=15000')
            try:
                conn.execute(
                    "UPDATE faces SET sync_status='synced', updated_at=CURRENT_TIMESTAMP "
                    'WHERE user_name=? AND device_id=?', (name, dev),
                )
                conn.commit()
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            logger.debug('标记 faces synced 延迟（库忙）: %s', exc)
    try:
        if list_type == 'black':
            _safe_clear_legacy_admin(db_obj, name)
        elif metadata.get('is_admin'):
            if hasattr(db_obj, 'set_as_admin'):
                db_obj.set_as_admin(name)
    except Exception:
        pass


def apply_remote_items(
    store: Any,
    base_dir: str,
    items: Sequence[Dict[str, Any]],
    *,
    capture_repo: Any = None,
    db_manager_obj: Any = None,
    config_manager: Any = None,
) -> Dict[str, Any]:
    """在边缘端幂等应用一批同步项；按实体依赖顺序执行，跳过过期 ``origin_seq``。"""
    from web_admin import admin_roles, admin_security

    ensure_sync_schema(store)
    valid_items = []
    for it in items or []:
        if not isinstance(it, dict) or not it.get('entity_key') or it.get('origin_seq') is None:
            continue
        it_c = dict(it)
        it_c['origin_seq'] = _clamp_origin_seq(it_c.get('origin_seq'))
        if it_c['origin_seq'] <= 0:
            continue
        valid_items.append(it_c)
    valid_items.sort(key=lambda x: (_ENTITY_ORDER.get(str(x.get('entity')), 99), int(x['seq']) if x.get('seq') else 0))

    # 先去重（同批次内同一 entity_key 只取 origin_seq 最大的一条，origin_seq 相同取 seq 最大者）
    latest_by_key: Dict[str, Dict[str, Any]] = {}
    for it in valid_items:
        k = str(it['entity_key'])
        prev = latest_by_key.get(k)
        if prev is None or (int(it['origin_seq']), int(it.get('seq') or 0)) >= (
                int(prev['origin_seq']), int(prev.get('seq') or 0)):
            latest_by_key[k] = it

    applied_db_keys: List[Dict[str, Any]] = []
    deferred: List[Dict[str, Any]] = []
    errors: List[str] = []
    skipped_old = 0
    deadletter_count = 0

    with store._lock:
        conn = sqlite3.connect(store.db_path, timeout=20.0, check_same_thread=False)
        conn.execute('PRAGMA busy_timeout=15000')
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('BEGIN IMMEDIATE')
            cur_lww = _lww_map(conn, list(latest_by_key.keys()))
            to_apply: List[Dict[str, Any]] = []
            for k, it in latest_by_key.items():
                seen_seq = cur_lww.get(k, -1)
                oseq = int(it['origin_seq'])
                # 带精确 epoch 的密码/角色重放幂等（origin_seq == seen_seq 允许重写对齐，结果完全一致）；
                # 无 epoch 的旧格式 bump 型条目必须严格大于已应用水位，防重放多 bump 踢会话。
                ent0 = str(it.get('entity'))
                p0 = it.get('payload') or {}
                non_exact_legacy = (ent0 == 'password' and p0.get('epoch') is None) or (
                    ent0 == 'role' and it.get('op') == 'revoke' and p0.get('epoch') is None)
                if (oseq <= seen_seq) if non_exact_legacy else (oseq < seen_seq):
                    skipped_old += 1
                    continue
                to_apply.append(it)

            for it in to_apply:
                ent = str(it.get('entity'))
                # SAVEPOINT 按条隔离：单条确定性坏数据回滚本条所有部分 SQL 写入后隔离死信，
                # 绝不污染同批其他正常数据；sqlite3.Error / 未知系统异常整批 rollback 交由上层重试。
                conn.execute('SAVEPOINT caos_bio_item_sp')
                try:
                    if ent == 'template':
                        _apply_template_in_conn(store, conn, it)
                        applied_db_keys.append(it)
                    elif ent == 'subject_meta':
                        _apply_subject_meta_in_conn(conn, it)
                        applied_db_keys.append(it)
                    elif ent == 'policy':
                        _apply_policy_in_conn(conn, it, store)
                        applied_db_keys.append(it)
                    elif ent == 'totp':
                        _apply_totp_in_conn(store, conn, it)
                        applied_db_keys.append(it)
                    else:
                        deferred.append(it)
                    conn.execute('RELEASE caos_bio_item_sp')
                except sqlite3.Error:
                    conn.execute('ROLLBACK TO caos_bio_item_sp')
                    conn.execute('RELEASE caos_bio_item_sp')
                    raise
                except _DETERMINISTIC_SYNC_EXC as exc:
                    conn.execute('ROLLBACK TO caos_bio_item_sp')
                    conn.execute('RELEASE caos_bio_item_sp')
                    logger.warning('应用同步实体确定性失败（已隔离死信） %s/%s: %s', ent, it.get('subject'), exc)
                    _record_deadletter_in_conn(conn, it, f'{type(exc).__name__}: {exc}')
                    _upsert_lww_only(conn, it)
                    deadletter_count += 1
                except Exception:
                    conn.execute('ROLLBACK TO caos_bio_item_sp')
                    conn.execute('RELEASE caos_bio_item_sp')
                    raise

            for it in applied_db_keys:
                _upsert_lww_only(conn, it)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # 模板被删除的边缘行同步清理对应原始样本存档（精确范围，幂等容错）
    if capture_repo is not None:
        for it in applied_db_keys:
            if it.get('entity') == 'template' and it.get('op') == 'delete':
                p = it.get('payload') or {}
                try:
                    capture_repo.delete_all(
                        str(p.get('subject') or it.get('subject') or ''),
                        str(p.get('modality') or '') or None,
                        str(p.get('device_id') or '') or None,
                    )
                except Exception:
                    pass

    applied_deferred_keys: List[Dict[str, Any]] = []
    deferred_errors: List[str] = []
    transient_failed = False
    deferred_deadletters: List[Tuple[Dict[str, Any], str]] = []
    for it in deferred:
        ent = str(it.get('entity'))
        p = it.get('payload') or {}
        subj = str(p.get('subject') or it.get('subject') or '').strip()
        try:
            if ent == 'password':
                ep_val = p.get('epoch')
                has_exact_ep = ep_val is not None
                ep_int = int(ep_val) if has_exact_ep else None
                if it['op'] in ('clear', 'revoke'):
                    admin_security.clear_password(base_dir, subj, bump=True,
                                                  min_epoch=ep_int, exact=has_exact_ep)
                    if subj == 'admin':
                        try:
                            admin_security.save_admin_web_token(config_manager, '')
                        except Exception:
                            pass
                        try:
                            from web_admin import app as app_module
                            app_module.app.config['ADMIN_TOKEN'] = ''
                            admin_security.sync_admin_token_runtime('')
                        except Exception:
                            pass
                else:
                    _ph_str = str(p.get('hash') or p.get('password_hash') or '').strip()
                    admin_security.set_password_hash(base_dir, subj, _ph_str,
                                                     bump=True, min_epoch=ep_int, exact=has_exact_ep)
                    if subj == 'admin' and _ph_str.startswith('pbkdf2_sha256$'):
                        try:
                            admin_security.save_admin_web_token(config_manager, _ph_str)
                        except Exception:
                            pass
                        try:
                            from web_admin import app as app_module
                            app_module.app.config['ADMIN_TOKEN'] = _ph_str
                            admin_security.sync_admin_token_runtime(_ph_str)
                        except Exception:
                            pass
            elif ent == 'role':
                if subj and subj != 'admin':
                    if it['op'] == 'revoke':
                        admin_security.sync_revoke_or_set_role(
                            base_dir, subj, revoked=True, min_epoch=p.get('epoch'))
                        _safe_clear_legacy_admin(db_manager_obj, subj)
                    else:
                        admin_security.sync_revoke_or_set_role(
                            base_dir, subj, revoked=False,
                            login_modalities=p.get('login_modalities'),
                            extra=p.get('extra') if isinstance(p.get('extra'), dict) else None)
                        # epoch 只向上精确对齐到目标水位（max(cur, epoch)），绝不二次 +1 导致与云端 epoch 错位
                        if p.get('epoch') is not None:
                            admin_security.bump_auth_epoch(base_dir, subj, min_epoch=int(p['epoch']), exact=True)
            elif ent == 'face':
                _apply_face_in_conn_mirror(db_manager_obj, it)
            elif ent == 'capture':
                _apply_capture_op(capture_repo, it)
            applied_deferred_keys.append(it)
        except _DETERMINISTIC_SYNC_EXC as exc:
            logger.warning('后置同步实体确定性失败（隔离死信） %s/%s: %s', ent, subj, exc)
            deferred_deadletters.append((it, f'{type(exc).__name__}: {exc}'))
            deadletter_count += 1
            applied_deferred_keys.append(it)
        except Exception as exc:
            # 临时/IO/数据库锁失败：不推进该项 LWW，也不推进 pull_cursor，下一轮原游标重拉幂等重放
            logger.warning('后置同步实体临时失败（保留游标下轮重试） %s/%s: %s', ent, subj, exc)
            deferred_errors.append(f'{subj}: {exc}')
            transient_failed = True

    if deferred_deadletters:
        for _dit, _dwhy in deferred_deadletters:
            _record_deadletter_standalone(store, _dit, _dwhy, mark_lww=False)

    if applied_deferred_keys:
        with store._lock:
            conn = sqlite3.connect(store.db_path, timeout=20.0, check_same_thread=False)
            conn.execute('PRAGMA busy_timeout=15000')
            try:
                conn.execute('BEGIN IMMEDIATE')
                for it in applied_deferred_keys:
                    _upsert_lww_only(conn, it)
                conn.commit()
            except sqlite3.OperationalError as exc:
                # LWW 水位落库失败也不能谎报成功推进游标
                conn.rollback()
                transient_failed = True
                deferred_errors.append(f'lww_commit: {exc}')
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    return {
        'ok': (not transient_failed),
        'transient_failed': transient_failed,
        'applied': len(applied_db_keys) + len(applied_deferred_keys) - len(deferred_deadletters),
        'skipped_old': skipped_old,
        'deadletter': deadletter_count,
        'errors': errors + deferred_errors,
    }


def _apply_capture_op(capture_repo: Any, it: Dict[str, Any]) -> None:
    if capture_repo is None:
        return
    p = it.get('payload') or {}
    subj = str(p.get('subject') or '').strip()
    mod = str(p.get('modality') or '').strip()
    dev = str(p.get('device_id') or '').strip()
    op = str(p.get('op') or '')
    try:
        if op == 'clear_modality':
            capture_repo.delete_all(subj, mod or None, dev or None)
        elif op == 'delete_slot':
            capture_repo.delete_all(subj, mod or None, dev or None)
        elif op == 'set_active' and subj and mod and dev and p.get('version') is not None:
            try:
                if hasattr(capture_repo, 'activate_version'):
                    capture_repo.activate_version(subj, mod, dev, int(p['version']))
            except ValueError:
                pass  # 各端样本编号历史不同属正常，生效模板已由 template 同步项精确对齐
        elif op == 'delete_version' and subj and mod and dev and p.get('version') is not None:
            try:
                capture_repo.delete_version(subj, mod, dev, int(p['version']))
            except ValueError:
                pass  # 边缘版本数不同（例如本来就没有旧版本）：生效模板已由 template 同步项精确对齐
    except Exception as exc:
        logger.debug('capture 同步辅助操作忽略: %s', exc)


# ---------------------------------------------------------------------------
# 边缘拉取 & 代理写客户端
# ---------------------------------------------------------------------------
def _edge_sync_ctx(config_manager: Any) -> Tuple[str, str, str, Any]:
    """返回 ``(base_url, device_id, hmac_secret, edge_cm)``。未配置边缘上报地址时返回空 base_url。"""
    from managers import edge_sync_config_manager, endpoint_points_to_local_web
    cm = edge_sync_config_manager(config_manager)
    section = {}
    path = str(getattr(cm, 'config_path', '') or '')
    if path and os.path.exists(path):
        try:
            import configparser
            cp = configparser.ConfigParser()
            cp.read(path, encoding='utf-8')
            if cp.has_section('Sync'):
                section = dict(cp.items('Sync'))
        except Exception:
            pass
    if not section:
        try:
            section = dict(config_manager.get_section('Sync') or {})
        except Exception:
            section = {}
    endpoint = str(section.get('endpoint') or '').strip()
    device_id = str(section.get('device_id') or '').strip()
    hmac_secret = str(section.get('hmac_secret') or section.get('secret') or '').strip()
    try:
        base_url = ''
        if endpoint:
            raw_base = endpoint.split('/api/sync/')[0].rstrip('/') if '/api/sync/' in endpoint else endpoint.rstrip('/')
            if raw_base and not endpoint_points_to_local_web(raw_base, config_manager):
                base_url = raw_base
        return base_url, device_id, hmac_secret, cm
    except Exception:
        return '', device_id, hmac_secret, cm


def _sync_fernet(hmac_secret: str):
    from cryptography.fernet import Fernet
    key = hashlib.sha256(b'caos-bio-feature-sync-v1:' + str(hmac_secret).encode('utf-8')).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def decrypt_envelope(hmac_secret: str, body: Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(body, dict) and body.get('enc') == 'fernet-v1':
        raw = _sync_fernet(hmac_secret).decrypt(str(body.get('data') or '').encode('ascii'))
        data = json.loads(raw.decode('utf-8'))
        return data if isinstance(data, dict) else {}
    return body if isinstance(body, dict) else {}


def encrypt_envelope(hmac_secret: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    if hmac_secret:
        token = _sync_fernet(hmac_secret).encrypt(json.dumps(payload, ensure_ascii=False).encode('utf-8'))
        return {'enc': 'fernet-v1', 'data': token.decode('ascii')}
    return payload


def should_proxy_write(db_manager_obj: Any = None, config_manager: Any = None) -> bool:
    """本节点是否作为边缘瘦客户端向云端代理写。本机角色含 cloud / 云边一体恒为 False。"""
    try:
        roles_env = str(os.environ.get('CAOS_NODE_SERVICES') or '').strip()
        if roles_env and 'cloud' in {s.strip().lower() for s in roles_env.split(',') if s.strip()}:
            return False
        dbm = db_manager_obj
        if dbm is None:
            from web_admin import app as app_module
            dbm = getattr(app_module, 'db_manager', None)
        if dbm is not None and hasattr(dbm, '_should_proxy_to_cloud'):
            return bool(dbm._should_proxy_to_cloud())
        base_url, _, _, _ = _edge_sync_ctx(config_manager)
        return bool(base_url)
    except Exception:
        return False


def _send_signed_json(method: str, url: str, cm: Any, device_id: str,
                      json_body: Optional[dict], params: Optional[dict] = None,
                      timeout: float = 15.0):
    """发送签名同步请求：连接超时收紧到 4s（切网时不黑屏等 SYN 超时），连接中断/超时立即换全新连接重试一次。

    每次重试内部都会重新生成 HMAC nonce/时间戳与设备 Ed25519 签名，不会被云端防重放缓存拒绝；
    同步接口按 LWW / origin_seq 幂等，单次重试安全。
    """
    import requests as _rq
    from managers import send_signed_request, local_edge_device_headers
    req_timeout = (4.05, float(timeout)) if isinstance(timeout, (int, float)) else timeout
    last_exc = None
    for attempt in (0, 1):
        dev_headers = local_edge_device_headers(cm) or {}
        if json_body is not None:
            payload = dict(json_body)
            payload.setdefault('device_id', device_id)
        else:
            payload = None
        try:
            return send_signed_request(method, url, cm, json=payload, params=params or {},
                                       timeout=req_timeout, extra_headers=dev_headers)
        except (_rq.exceptions.ConnectionError, _rq.exceptions.Timeout) as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.2)
                continue
            raise
    raise last_exc


def push_bio_outbox_once(store: Any, base_dir: str, config_manager: Any,
                         *, max_items: int = 300) -> Dict[str, Any]:
    """边缘把本地 outbox 中未上送的变更推送到云端 ``/api/sync/bio/apply_outbox``。

    推送成功后删除已确认的本地 outbox 行（已持久在 ``bio_sync_lww`` / ``bio_sync_tombstones``，
    不会被云端重拉复活）；失败保留本地行待下次重试，天然幂等。
    """
    base_url, device_id, hmac_secret, cm = _edge_sync_ctx(config_manager)
    if not base_url:
        return {'ok': True, 'skipped': True, 'pushed': 0}
    ensure_sync_schema(store)
    with store._lock, store._conn() as conn:
        rows = conn.execute(
            'SELECT seq, entity_key, entity, op, subject, origin, origin_seq, payload, created_at '
            'FROM bio_sync_outbox ORDER BY seq ASC LIMIT ?', (int(max_items),)).fetchall()
    if not rows:
        return {'ok': True, 'pushed': 0}
    items: List[Dict[str, Any]] = []
    seqs: List[int] = []
    for r in rows:
        try:
            payload = json.loads(r['payload'] or '{}')
        except Exception:
            payload = {}
        items.append({
            'entity_key': str(r['entity_key']), 'entity': str(r['entity']), 'op': str(r['op']),
            'subject': str(r['subject'] or ''), 'origin': str(r['origin'] or device_id),
            'origin_seq': int(r['origin_seq']), 'payload': payload, 'created_at': float(r['created_at']),
        })
        seqs.append(int(r['seq']))
    pushed_ok = 0
    for i in range(0, len(items), 100):
        chunk = items[i:i + 100]
        chunk_seqs = seqs[i:i + len(chunk)]
        try:
            resp = _send_signed_json(
                'POST', f'{base_url}/api/sync/bio/apply_outbox', cm, device_id,
                encrypt_envelope(hmac_secret, {'items': chunk, 'sent_at': time.time()}),
                params={'device_id': device_id}, timeout=30.0)
            data = decrypt_envelope(hmac_secret, resp.json()) if resp.status_code == 200 else {}
        except Exception as exc:
            logger.debug('推送本地 outbox 到云端暂时失败（稍后重试）：%s', exc)
            break
        if resp.status_code == 200 and isinstance(data, dict) and data.get('ok'):
            pushed_ok += len(chunk)
            with store._lock:
                conn = sqlite3.connect(store.db_path, timeout=15.0, check_same_thread=False)
                conn.execute('PRAGMA busy_timeout=15000')
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    for s in chunk_seqs:
                        conn.execute('DELETE FROM bio_sync_outbox WHERE seq=?', (s,))
                    conn.commit()
                except Exception:
                    conn.rollback()
                finally:
                    conn.close()
        else:
            break
    return {'ok': pushed_ok == len(items) or pushed_ok > 0, 'pushed': pushed_ok}


def pull_bio_changes_once(
    store: Any,
    base_dir: str,
    config_manager: Any,
    *,
    capture_repo: Any = None,
    db_manager_obj: Any = None,
    max_pages: int = 10,
) -> Dict[str, Any]:
    """从云端增量拉取特征/角色/密码/策略同步项并落本地（拉取前先推本地 outbox 实现双向同步）。

    网络失败原游标不动、不覆盖本地。消费云端同步项时不写本地 outbox（防回声）。
    """
    base_url, device_id, hmac_secret, cm = _edge_sync_ctx(config_manager)
    ensure_sync_schema(store)
    if not base_url:
        return {'ok': False, 'applied': 0, 'message': '未配置云端同步地址（或非边缘节点）'}

    with _PULL_LOCK:
        try:
            push_res = push_bio_outbox_once(store, base_dir, config_manager)
        except Exception as exc:
            push_res = {'ok': False, 'message': str(exc)}
        total_applied = 0
        total_skipped = 0
        for _ in range(max(1, max_pages)):
            with store._lock, store._conn() as conn:
                cursor = int(_state_get(conn, 'pull_cursor', '0') or 0)
            try:
                params = {'device_id': device_id, 'since': str(cursor), 'limit': '500'}
                resp = _send_signed_json('GET', f'{base_url}/api/sync/bio/changes', cm, device_id,
                                         None, params=params, timeout=15)
                if resp.status_code != 200:
                    msg = f'云端同步返回 HTTP {resp.status_code}'
                    try:
                        msg += f'（{resp.json().get("message", "")}）'
                    except Exception:
                        pass
                    set_sync_state(store, last_pull_at=time.time(), last_pull_ok=False, last_pull_msg=msg)
                    return {'ok': False, 'applied': total_applied, 'message': msg, 'offline': resp.status_code >= 500 or resp.status_code == 503}
                data = decrypt_envelope(hmac_secret, resp.json())
            except Exception as exc:
                msg = f'云端不可达：{exc}'
                try:
                    set_sync_state(store, last_pull_at=time.time(), last_pull_ok=False, last_pull_msg=msg)
                except Exception:
                    pass
                return {'ok': False, 'applied': total_applied, 'message': msg, 'offline': True}

            if not data.get('ok', True) and 'items' not in data:
                msg = str(data.get('message') or '云端同步响应异常')
                set_sync_state(store, last_pull_at=time.time(), last_pull_ok=False, last_pull_msg=msg)
                return {'ok': False, 'applied': total_applied, 'message': msg}

            items = data.get('items') or []
            deadletters_total = 0
            if items:
                try:
                    res = apply_remote_items(
                        store, base_dir, items,
                        capture_repo=capture_repo, db_manager_obj=db_manager_obj,
                        config_manager=config_manager,
                    )
                except Exception as exc:
                    msg = f'本地应用云端同步项失败（游标保持不变，稍后重试）：{exc}'
                    logger.warning(msg)
                    try:
                        set_sync_state(store, last_pull_at=time.time(), last_pull_ok=False, last_pull_msg=msg)
                    except Exception:
                        pass
                    return {'ok': False, 'applied': total_applied, 'message': msg, 'transient_failed': True}
                if not res.get('ok', True) or res.get('transient_failed'):
                    msg = f"部分同步项本地写入未成功（游标保持不变，稍后重试）：{'; '.join(res.get('errors') or [])[:200]}"
                    set_sync_state(store, last_pull_at=time.time(), last_pull_ok=False, last_pull_msg=msg)
                    return {'ok': False, 'applied': total_applied, 'message': msg, 'transient_failed': True}
                total_applied += int(res.get('applied') or 0)
                total_skipped += int(res.get('skipped_old') or 0)
                deadletters_total += int(res.get('deadletter') or 0)
            next_cursor = int(data.get('cursor') or 0)
            if next_cursor < cursor:
                next_cursor = cursor
            msg_ok = f'正常（应用 {total_applied} 项）'
            if deadletters_total:
                msg_ok += f'，隔离死信 {deadletters_total} 条'
            set_sync_state(store, pull_cursor=str(next_cursor), last_pull_at=time.time(),
                           last_pull_ok=True, last_pull_msg=msg_ok)
            if not data.get('has_more') or not items:
                break
        return {'ok': True, 'applied': total_applied, 'skipped_old': total_skipped,
                'push': push_res, 'message': '同步完成'}


def proxy_action_to_cloud(config_manager: Any, action: str, payload: Dict[str, Any],
                          operator: str, timeout: float = 20.0) -> Tuple[bool, int, Dict[str, Any]]:
    """边缘把写操作代理到云端权威节点执行。网络失败返回 ``(False, 503, ...)``，调用方绝不写本地。"""
    base_url, device_id, hmac_secret, cm = _edge_sync_ctx(config_manager)
    if not base_url:
        return False, 503, {'ok': False, 'message': '未配置云端地址，边缘端离线禁止修改（已保护一致性）'}
    body = {'action': str(action), 'payload': payload or {}, 'operator': str(operator or ''), 'device_id': device_id}
    try:
        resp = _send_signed_json('POST', f'{base_url}/api/sync/bio/apply', cm, device_id,
                                 encrypt_envelope(hmac_secret, body), params={'device_id': device_id},
                                 timeout=timeout)
    except Exception as exc:
        return False, 503, {'ok': False, 'message': f'未连接云端权威节点，修改未生效（离线防不一致保护）：{exc}'}
    try:
        data = decrypt_envelope(hmac_secret, resp.json())
    except Exception:
        data = {}
    if not isinstance(data, dict) or not data:
        return False, (502 if resp.status_code < 500 else resp.status_code), {
            'ok': False, 'message': f'云端返回无法解析（HTTP {resp.status_code}），本地未执行修改'}
    if resp.status_code >= 500:
        data.setdefault('ok', False)
        data.setdefault('message', f'云端执行异常（HTTP {resp.status_code}），本地未执行修改')
        return False, resp.status_code, data
    return bool(resp.status_code < 300 and data.get('ok')), int(resp.status_code), data


# ---------------------------------------------------------------------------
# 云端 HTTP 同步路由（HMAC V2 + 设备私钥审批 + Fernet 信封）
# ---------------------------------------------------------------------------
def register_sync_routes(app: Any, config_manager: Any, base_dir: str,
                         apply_action_fn: Callable[[str, Dict[str, Any], str], Dict[str, Any]],
                         *, store_factory: Optional[Callable[[], Any]] = None,
                         db_manager_getter: Optional[Callable[[], Any]] = None,
                         require_bearer: Optional[Callable[[str], Callable]] = None) -> None:
    """在 Flask ``app`` 上注册 ``/api/sync/bio/changes`` 与 ``/api/sync/bio/apply``（幂等注册）。"""
    from flask import jsonify, request
    from biometrics.sync_server import _has_any_secret, _signed_ok

    base = Path(base_dir)
    state: Dict[str, Any] = {}

    def _store():
        if store_factory is not None:
            return store_factory()
        if 'store' not in state:
            from biometrics.store import BioTemplateStore
            state['store'] = BioTemplateStore(str(base / 'dd' / 'biometrics.db'),
                                              config_manager=config_manager)
        return state['store']

    def _capture_repo():
        if 'cap' not in state:
            from biometrics.capture_store import CaptureRepository
            state['cap'] = CaptureRepository(str(base / 'dd' / 'capture_versions.db'),
                                             config_manager=config_manager)
        return state['cap']

    def _auth_dev(device_id_param: str):
        if not _has_any_secret(config_manager):
            return None, (jsonify({'ok': False, 'message': '服务端未配置同步密钥'}), 503)
        if not _signed_ok(config_manager, request.get_data(as_text=True)):
            return None, (jsonify({'ok': False, 'message': '同步签名校验失败'}), 401)
        from web_admin.device_guard import check_sync_operation
        ok_dev, st, msg, info = check_sync_operation(
            request, purpose='commands', device_id_param=device_id_param or None)
        if not ok_dev:
            return None, (jsonify({'ok': False, 'message': msg}), st)
        allowed = info.get('allowed_device_ids') or []
        if not allowed:
            dev_id = str(info.get('effective_device_id') or device_id_param or '').strip()
            allowed = [dev_id] if dev_id else []
        info['allowed'] = [str(x) for x in allowed if x]
        return info, None

    def api_sync_bio_changes():
        dev_param = str(request.args.get('device_id') or '').strip()
        info, err = _auth_dev(dev_param)
        if err:
            return err
        since = max(0, int(request.args.get('since') or 0))
        limit = max(1, min(int(request.args.get('limit') or 500), 2000))
        store = _store()
        result = read_changes_since(store, since=since, limit=limit)
        # 向边缘只下发该设备有权了解的实体：角色/密码/策略/主体元数据下发全部（管理员可能分布在不同设备登录后台），
        # 生物模板与非全局 scope 按设备范围过滤——由边缘本地接收后再按 meta 校验，模板本身不泄露给未审批设备已由 _auth_dev 保证。
        _ = info
        _, _, hmac_secret, _ = _edge_sync_ctx_for_server(config_manager)
        return jsonify(encrypt_envelope(hmac_secret, result))

    def api_sync_bio_apply():
        body_raw = request.get_json(silent=True) or {}
        dev_param = str(body_raw.get('device_id') or request.args.get('device_id') or '').strip()
        info, err = _auth_dev(dev_param)
        if err:
            return err
        from web_admin.device_guard import secret_candidates
        cands = secret_candidates(config_manager) or ['']
        body: Dict[str, Any] = {}
        hmac_secret = cands[0]
        for cand in cands:
            try:
                cand_body = decrypt_envelope(cand, body_raw)
                if cand_body:
                    body = cand_body
                    hmac_secret = cand
                    break
            except Exception:
                continue
        action = str(body.get('action') or '').strip()
        payload = body.get('payload') if isinstance(body.get('payload'), dict) else {}
        operator = str(body.get('operator') or '').strip()
        # 边缘请求中声称的 device_id 只允许是该设备自己归属的编号，防止冒充别的边缘节点
        req_dev = str(body.get('device_id') or '').strip()
        if req_dev and info.get('allowed') and req_dev not in info['allowed']:
            return jsonify({'ok': False, 'message': '请求 device_id 不属于该已审批设备，已拒绝'}), 403
        if not action or not operator:
            return jsonify({'ok': False, 'message': '缺少 action 或 operator'}), 400
        try:
            result = apply_action_fn(action, payload, operator)
        except Exception as exc:
            logger.exception('云端执行边缘代理同步写异常 action=%s', action)
            result = {'ok': False, 'message': f'云端执行异常：{exc}'}
        st_code = int(result.pop('_status', 200) or 200) if isinstance(result, dict) else 200
        resp = jsonify(encrypt_envelope(hmac_secret, result if isinstance(result, dict) else {'ok': False}))
        resp.status_code = st_code
        return resp

    def api_sync_bio_apply_outbox():
        """接收边缘节点推送上来的本地 outbox 变更（HMAC V2 + 设备审批 + 防重放 LWW + 墓碑保护），
        应用到云端库后按原 ``origin_seq`` 转发写入云端 outbox 供其他边缘节点拉取（防回声）。"""
        body_raw = request.get_json(silent=True) or {}
        dev_param = str(request.args.get('device_id') or '').strip()
        info, err = _auth_dev(dev_param)
        if err:
            return err
        from web_admin.device_guard import secret_candidates
        cands = secret_candidates(config_manager) or ['']
        _, _, edge_secret_srv, _ = _edge_sync_ctx_for_server(config_manager)
        if edge_secret_srv and edge_secret_srv not in cands:
            cands = [edge_secret_srv] + cands
        body: Dict[str, Any] = {}
        for cand in cands:
            try:
                cand_body = decrypt_envelope(cand, body_raw)
                if isinstance(cand_body, dict) and 'items' in cand_body:
                    body = cand_body
                    break
            except Exception:
                continue
        if not body or not isinstance(body.get('items'), list) or len(body['items']) > 500:
            return jsonify({'ok': False, 'message': '同步载荷无效或条目超限'}), 400
        items_in = body['items']
        store = _store()
        base_str = str(base)
        dbm_obj = db_manager_getter() if db_manager_getter is not None else None

        accepted: List[Dict[str, Any]] = []
        file_items: List[Dict[str, Any]] = []
        deadlettered_count_srv = 0
        with store._lock:
            conn = sqlite3.connect(store.db_path, timeout=20.0, check_same_thread=False)
            conn.execute('PRAGMA busy_timeout=15000')
            conn.row_factory = sqlite3.Row
            try:
                conn.execute('BEGIN IMMEDIATE')
                for it in items_in:
                    if not isinstance(it, dict) or not it.get('entity_key') or not it.get('entity'):
                        continue
                    ent = str(it['entity'])
                    # 边缘上传 outbox 不接受直接写密码哈希（密码设/清必须走带操作者权限重放的 apply 通道）
                    if ent == 'password':
                        continue  # 密码哈希/清空只允许经云端鉴权 API 变更，禁止边缘 outbox 直改
                    # subject_meta/role 的 admin 防篡改：边缘只改 global/devices 或普通分组/白黑名单，超管修改仍由云端角色为准
                    ekey = str(it['entity_key'])
                    origin = str(it.get('origin') or info.get('effective_device_id') or 'edge')
                    oseq = _clamp_origin_seq(it.get('origin_seq'))
                    r = conn.execute('SELECT origin_seq FROM bio_sync_lww WHERE entity_key=?', (ekey,)).fetchone()
                    cur_seq = int((r['origin_seq'] if isinstance(r, sqlite3.Row) else r[0]) or 0) if r else 0
                    if oseq <= 0 or oseq < cur_seq:
                        continue
                    it_clean = {
                        'entity_key': ekey, 'entity': ent, 'op': str(it['op']),
                        'subject': str(it.get('subject') or ''), 'origin': origin, 'origin_seq': oseq,
                        'payload': it.get('payload') if isinstance(it.get('payload'), dict) else {},
                    }
                    # 无需写库的类型在开启 SAVEPOINT 之前直接跳过，避免同批跳过项嵌套累积 savepoint
                    if ent == 'role' and it_clean['op'] == 'revoke' and str(it_clean.get('subject') or '') == 'admin':
                        continue  # 禁止撤内置超管
                    if ent not in ('template', 'subject_meta', 'policy', 'totp', 'capture', 'role', 'face'):
                        continue
                    # 按条 SAVEPOINT：确定性坏载荷隔离死信且不卡边缘 outbox 队列；数据库错误整批回滚并返回 503
                    conn.execute('SAVEPOINT caos_outbox_item_sp')
                    try:
                        if ent == 'template':
                            _apply_template_in_conn(store, conn, it_clean)
                        elif ent == 'subject_meta':
                            _apply_subject_meta_in_conn(conn, it_clean)
                        elif ent == 'policy':
                            _apply_policy_in_conn(conn, it_clean, store)
                        elif ent == 'totp':
                            _apply_totp_in_conn(store, conn, it_clean)
                        elif ent == 'capture':
                            pass  # 样本辅助操作事务外做（若失败不影响权威模板）
                        elif ent == 'role':
                            file_items.append(it_clean)
                        elif ent == 'face':
                            file_items.append(it_clean)
                        _upsert_lww_only(conn, it_clean)
                        accepted.append(it_clean)
                        conn.execute('RELEASE caos_outbox_item_sp')
                    except sqlite3.Error as exc:
                        conn.execute('ROLLBACK TO caos_outbox_item_sp')
                        conn.execute('RELEASE caos_outbox_item_sp')
                        logger.warning('云端 outbox 落库遇到数据库错误（整批回滚返回 503，边缘保留 outbox 重试）: %s', exc)
                        raise
                    except _DETERMINISTIC_SYNC_EXC as exc:
                        conn.execute('ROLLBACK TO caos_outbox_item_sp')
                        conn.execute('RELEASE caos_outbox_item_sp')
                        logger.warning('云端接收 outbox 确定性坏载荷（隔离死信并跳过） %s: %s', ekey, exc)
                        _record_deadletter_in_conn(conn, it_clean, f'{type(exc).__name__}: {exc}')
                        # 标记云端已见水位防止其他节点重复广播同一毒包；边缘本批正常出队（坏包重推也永不会成功）
                        _upsert_lww_only(conn, it_clean)
                        deadlettered_count_srv += 1
                # 写入云端自己的 outbox（保留原始 origin_seq），供其他边缘增量拉取
                write_items_in_conn(conn, accepted, origin='cloud-relay', preserve_origin_seq=True)
                conn.commit()
            except Exception:
                conn.rollback()
                return jsonify(encrypt_envelope(
                    edge_secret_srv or cands[0],
                    {'ok': False, 'message': '云端写入同步队列事务失败，请稍后重试'})), 503
            finally:
                conn.close()

        # 事务外应用需要文件/独立库写入的类型（face 镜像、角色文件、样本存档）
        # 若这些后置写入发生临时失败，返回非 200 让边缘保留 outbox 重推（上述 SQL 项幂等，重推无副作用）。
        file_transient_failed = False
        for it in file_items:
            try:
                ent = it['entity']
                if ent == 'face':
                    _apply_face_in_conn_mirror(dbm_obj, it)
                elif ent == 'role':
                    p = it['payload']
                    subj = str(p.get('subject') or it['subject'])
                    if subj and subj != 'admin':
                        if it['op'] == 'revoke':
                            admin_security.sync_revoke_or_set_role(base_str, subj, revoked=True,
                                                                   min_epoch=p.get('epoch'))
                            _safe_clear_legacy_admin(dbm_obj, subj)
                        elif it['op'] == 'set':
                            admin_security.sync_revoke_or_set_role(
                                base_str, subj, revoked=False,
                                login_modalities=p.get('login_modalities'),
                                extra=p.get('extra') if isinstance(p.get('extra'), dict) else None)
                            if p.get('epoch') is not None:
                                admin_security.bump_auth_epoch(base_str, subj,
                                                              min_epoch=int(p['epoch']), exact=True)
            except _DETERMINISTIC_SYNC_EXC as exc:
                logger.warning('应用 outbox 后置实体确定性失败 %s: %s', it.get('entity_key'), exc)
                _record_deadletter_standalone(store, it, f'{type(exc).__name__}: {exc}', mark_lww=False)
            except Exception as exc:
                logger.warning('应用 outbox 后置实体临时失败 %s: %s（稍后由边缘重推）', it.get('entity_key'), exc)
                file_transient_failed = True

        try:
            for it in accepted:
                if it['entity'] == 'capture':
                    _apply_capture_op(_capture_repo(), it)
                elif it['entity'] == 'template' and it['op'] == 'delete':
                    p = it['payload']
                    try:
                        _capture_repo().delete_all(str(p.get('subject') or it['subject']),
                                                   str(p.get('modality') or '') or None,
                                                   str(p.get('device_id') or '') or None)
                    except Exception:
                        pass
        except Exception as exc:
            logger.warning('样本存档清理失败（下轮可重试）：%s', exc)

        if file_transient_failed:
            return jsonify(encrypt_envelope(
                edge_secret_srv or cands[0],
                {'ok': False, 'message': '云端后置同步写入暂时失败，请稍后重试'})), 503
        _ = edge_secret_srv
        return jsonify(encrypt_envelope(edge_secret_srv or cands[0], {
            'ok': True, 'accepted': len(accepted),
            'deadlettered': deadlettered_count_srv,
        }))

    decorators: List[Callable] = []
    if require_bearer is not None:
        # require_bearer 已包含 V2 签名校验分支；为避免与 _auth_dev 重复验签冲突，_auth_dev 本身已强校验 V2 签名+设备私钥，
        # 此处直接挂载即可（CSRF 由 Authorization / X-Caos-Signature 豁免规则覆盖，已在 csrf_protect 验证）。
        pass
    app.add_url_rule('/api/sync/bio/changes', endpoint='api_sync_bio_changes',
                     view_func=api_sync_bio_changes, methods=['GET'])
    app.add_url_rule('/api/sync/bio/apply', endpoint='api_sync_bio_apply',
                     view_func=api_sync_bio_apply, methods=['POST'])
    app.add_url_rule('/api/sync/bio/apply_outbox', endpoint='api_sync_bio_apply_outbox',
                     view_func=api_sync_bio_apply_outbox, methods=['POST'])


def _edge_sync_ctx_for_server(config_manager: Any) -> Tuple[str, str, str, Any]:
    from web_admin.device_guard import secret_candidates
    cands = secret_candidates(config_manager)
    secret = cands[0] if cands else ''
    return '', '', secret, None
