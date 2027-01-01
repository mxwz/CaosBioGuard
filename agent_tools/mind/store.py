"""认知运行时存储：事件、注意力账本、记忆、基线、复盘、租约与设置。

SQLite + WAL，单进程多线程安全（每次操作独立连接 + 进程内可重入锁）。
所有 JSON 字段统一以 ``ensure_ascii=False, sort_keys=True`` 落盘，便于按子串检索。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional

from .events import MindEvent

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS mind_events (
    event_id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    node TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    causality_id TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 1.0,
    snapshot TEXT NOT NULL DEFAULT '{}',
    dedupe_key TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL DEFAULT '',
    received_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mind_events_ts ON mind_events(ts);
CREATE INDEX IF NOT EXISTS idx_mind_events_type_node ON mind_events(type, node, ts);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mind_events_dedupe
    ON mind_events(dedupe_key) WHERE dedupe_key <> '';

CREATE TABLE IF NOT EXISTS mind_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    event_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL DEFAULT '',
    node TEXT NOT NULL DEFAULT '',
    lane TEXT NOT NULL DEFAULT 'archive',
    salience REAL NOT NULL DEFAULT 0,
    components TEXT NOT NULL DEFAULT '{}',
    thought TEXT NOT NULL DEFAULT '',
    hypotheses TEXT NOT NULL DEFAULT '[]',
    suggested_actions TEXT NOT NULL DEFAULT '[]',
    needs_human INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 0.5,
    engine TEXT NOT NULL DEFAULT 'rule',
    feedback TEXT NOT NULL DEFAULT '',
    feedback_note TEXT NOT NULL DEFAULT '',
    feedback_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mind_journal_ts ON mind_journal(ts);
CREATE INDEX IF NOT EXISTS idx_mind_journal_lane ON mind_journal(lane, ts);

CREATE TABLE IF NOT EXISTS mind_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.5,
    evidence TEXT NOT NULL DEFAULT '[]',
    meta TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    last_confirmed_at REAL NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0,
    UNIQUE(kind, key)
);
CREATE INDEX IF NOT EXISTS idx_mind_memories_kind ON mind_memories(kind, updated_at);

CREATE TABLE IF NOT EXISTS mind_baselines (
    key TEXT PRIMARY KEY,
    total INTEGER NOT NULL DEFAULT 0,
    hours TEXT NOT NULL DEFAULT '[0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0]',
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS mind_reflections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    stats TEXT NOT NULL DEFAULT '{}',
    memories_created INTEGER NOT NULL DEFAULT 0,
    engine TEXT NOT NULL DEFAULT 'rule'
);

CREATE TABLE IF NOT EXISTS mind_leases (
    id TEXT PRIMARY KEY,
    device TEXT NOT NULL,
    holder TEXT NOT NULL DEFAULT 'mind',
    purpose TEXT NOT NULL DEFAULT '',
    ttl_seconds REAL NOT NULL DEFAULT 30,
    snapshot TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0,
    released_at REAL NOT NULL DEFAULT 0,
    release_reason TEXT NOT NULL DEFAULT '',
    restore_result TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mind_leases_device ON mind_leases(device, state);

CREATE TABLE IF NOT EXISTS mind_actions (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    action TEXT NOT NULL,
    risk TEXT NOT NULL DEFAULT 'L1',
    node TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    text TEXT NOT NULL DEFAULT '',
    params TEXT NOT NULL DEFAULT '{}',
    result TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    lease_id TEXT NOT NULL DEFAULT '',
    snapshot TEXT NOT NULL DEFAULT '{}',
    restore TEXT NOT NULL DEFAULT '{}',
    requested_by TEXT NOT NULL DEFAULT '',
    approved_by TEXT NOT NULL DEFAULT '',
    approved_at REAL NOT NULL DEFAULT 0,
    approvals TEXT NOT NULL DEFAULT '[]',
    rule_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0,
    finished_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mind_actions_ts ON mind_actions(ts);
CREATE INDEX IF NOT EXISTS idx_mind_actions_action ON mind_actions(action, ts);

CREATE TABLE IF NOT EXISTS mind_rules (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    event_type TEXT NOT NULL,
    action TEXT NOT NULL,
    conditions TEXT NOT NULL DEFAULT '{}',
    action_params TEXT NOT NULL DEFAULT '{}',
    cooldown_seconds REAL NOT NULL DEFAULT 300,
    max_per_hour INTEGER NOT NULL DEFAULT 3,
    created_by TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mind_rules_enabled ON mind_rules(enabled, event_type);

CREATE TABLE IF NOT EXISTS mind_rule_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    rule_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    before TEXT NOT NULL DEFAULT '{}',
    after TEXT NOT NULL DEFAULT '{}',
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mind_rule_audit_ts ON mind_rule_audit(ts);
CREATE INDEX IF NOT EXISTS idx_mind_rule_audit_rule ON mind_rule_audit(rule_id, ts);

CREATE TABLE IF NOT EXISTS mind_proposals (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'shadow',
    title TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    shadow TEXT NOT NULL DEFAULT '{}',
    signature TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'mind',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at REAL NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_mind_proposals_status ON mind_proposals(status, kind, ts);

CREATE TABLE IF NOT EXISTS mind_evals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL DEFAULT 'replay',
    params TEXT NOT NULL DEFAULT '{}',
    metrics TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS mind_memory_conflicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    old_content TEXT NOT NULL DEFAULT '',
    old_confidence REAL NOT NULL DEFAULT 0,
    new_content TEXT NOT NULL DEFAULT '',
    new_confidence REAL NOT NULL DEFAULT 0,
    evidence TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    resolved_by TEXT NOT NULL DEFAULT '',
    resolved_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mind_conflicts_status ON mind_memory_conflicts(status, kind, key);

CREATE TABLE IF NOT EXISTS mind_notifications (
    id TEXT PRIMARY KEY,
    action_id TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL,
    updated_at REAL NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    level TEXT NOT NULL DEFAULT 'warning',
    event_type TEXT NOT NULL DEFAULT 'mind_alert',
    require_receipt INTEGER NOT NULL DEFAULT 1,
    receipt_timeout_seconds REAL NOT NULL DEFAULT 300,
    max_escalations INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL DEFAULT 'pending',
    deadline REAL NOT NULL DEFAULT 0,
    next_escalation_at REAL NOT NULL DEFAULT 0,
    escalated INTEGER NOT NULL DEFAULT 0,
    acked_by TEXT NOT NULL DEFAULT '',
    acked_at REAL NOT NULL DEFAULT 0,
    ack_note TEXT NOT NULL DEFAULT '',
    history TEXT NOT NULL DEFAULT '[]',
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_mind_notifications_due ON mind_notifications(status, next_escalation_at);

CREATE TABLE IF NOT EXISTS mind_live_sessions (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    updated_at REAL NOT NULL DEFAULT 0,
    ended_at REAL NOT NULL DEFAULT 0,
    node TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    action_id TEXT NOT NULL DEFAULT '',
    lease_id TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT 'warn',
    situation TEXT NOT NULL DEFAULT '',
    loud INTEGER NOT NULL DEFAULT 1,
    max_turns INTEGER NOT NULL DEFAULT 4,
    max_seconds REAL NOT NULL DEFAULT 120,
    turns_used INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0,
    end_reason TEXT NOT NULL DEFAULT '',
    handback INTEGER NOT NULL DEFAULT 0,
    handback_reason TEXT NOT NULL DEFAULT '',
    transcript TEXT NOT NULL DEFAULT '[]',
    restore TEXT NOT NULL DEFAULT '{}',
    remote TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mind_live_status ON mind_live_sessions(status, expires_at);

CREATE TABLE IF NOT EXISTS mind_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT 'null',
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS mind_thoughts (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    kind TEXT NOT NULL DEFAULT 'idle',
    content TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '[]',
    meta TEXT NOT NULL DEFAULT '{}',
    engine TEXT NOT NULL DEFAULT 'rule',
    created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mind_thoughts_ts ON mind_thoughts(ts);
CREATE INDEX IF NOT EXISTS idx_mind_thoughts_kind ON mind_thoughts(kind, ts);

CREATE TABLE IF NOT EXISTS mind_goals (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'rule',
    status TEXT NOT NULL DEFAULT 'proposed',
    priority REAL NOT NULL DEFAULT 0.5,
    keywords TEXT NOT NULL DEFAULT '[]',
    rationale TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '[]',
    origin TEXT NOT NULL DEFAULT '',
    signature TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mind_goals_status ON mind_goals(status, ts);
CREATE INDEX IF NOT EXISTS idx_mind_goals_signature ON mind_goals(signature);

CREATE TABLE IF NOT EXISTS mind_plans (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    goal_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    horizon_days INTEGER NOT NULL DEFAULT 7,
    status TEXT NOT NULL DEFAULT 'active',
    steps TEXT NOT NULL DEFAULT '[]',
    rationale TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT 'rule',
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mind_plans_goal ON mind_plans(goal_id, status);

CREATE TABLE IF NOT EXISTS mind_hypotheses (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    statement TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.5,
    status TEXT NOT NULL DEFAULT 'open',
    source TEXT NOT NULL DEFAULT 'rule',
    goal_id TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '[]',
    probes TEXT NOT NULL DEFAULT '[]',
    checks TEXT NOT NULL DEFAULT '[]',
    signature TEXT NOT NULL DEFAULT '',
    expires_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mind_hypotheses_status ON mind_hypotheses(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_mind_hypotheses_signature ON mind_hypotheses(signature);
'''

_EMPTY_HOURS = [0] * 24


def _dumps(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return json.dumps(str(value), ensure_ascii=False)


def _loads(value: Any, default: Any) -> Any:
    if value is None or value == '':
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _like_escape(text: str) -> str:
    return str(text).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _normalize_claim(text: Any) -> str:
    """用于判断同一记忆的新旧说法是否「实质不同」：去首尾、压缩空白。"""
    return ' '.join(str(text or '').split())


class MindStore:
    """SQLite 存储层；不包含业务判断，只做读写与结构校验。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(db_path)
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        with self._conn() as conn:
            conn.executescript(_SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """旧库补列（仅在列缺失时 ALTER，幂等）。"""
        lease_cols = {r['name'] for r in conn.execute('PRAGMA table_info(mind_leases)').fetchall()}
        if 'restore_result' not in lease_cols:
            conn.execute("ALTER TABLE mind_leases ADD COLUMN restore_result TEXT NOT NULL DEFAULT ''")
        action_cols = {r['name'] for r in conn.execute('PRAGMA table_info(mind_actions)').fetchall()}
        if 'rule_id' not in action_cols:
            conn.execute("ALTER TABLE mind_actions ADD COLUMN rule_id TEXT NOT NULL DEFAULT ''")
        if 'approvals' not in action_cols:
            conn.execute("ALTER TABLE mind_actions ADD COLUMN approvals TEXT NOT NULL DEFAULT '[]'")
        live_cols = {r['name'] for r in conn.execute('PRAGMA table_info(mind_live_sessions)').fetchall()}
        if 'remote' not in live_cols:
            conn.execute("ALTER TABLE mind_live_sessions ADD COLUMN remote TEXT NOT NULL DEFAULT '{}'")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            with conn:
                yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 设置
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT value FROM mind_settings WHERE key=?', (key,)).fetchone()
        if row is None:
            return default
        return _loads(row['value'], default)

    def set_setting(self, key: str, value: Any, now: Optional[float] = None) -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                'INSERT INTO mind_settings(key, value, updated_at) VALUES(?,?,?) '
                'ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at',
                (str(key), _dumps(value), float(now if now is not None else time.time())),
            )

    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------
    def add_event(self, event: MindEvent, now: Optional[float] = None) -> bool:
        """追加事件；event_id 或 dedupe_key 重复时返回 False（幂等）。"""
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                'INSERT OR IGNORE INTO mind_events'
                '(event_id, type, source, node, ts, payload, causality_id, confidence, '
                ' snapshot, dedupe_key, fingerprint, received_at)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    event.event_id, event.type, event.source, event.node, float(event.ts),
                    _dumps(event.payload), event.causality_id, float(event.confidence),
                    _dumps(event.snapshot), event.dedupe_key, event.fingerprint,
                    float(now if now is not None else time.time()),
                ),
            )
            return bool(cur.rowcount)

    @staticmethod
    def _event_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'event_id': row['event_id'],
            'type': row['type'],
            'source': row['source'],
            'node': row['node'],
            'ts': row['ts'],
            'payload': _loads(row['payload'], {}),
            'causality_id': row['causality_id'],
            'confidence': row['confidence'],
            'snapshot': _loads(row['snapshot'], {}),
            'dedupe_key': row['dedupe_key'],
            'fingerprint': row['fingerprint'],
            'received_at': row['received_at'],
        }

    def get_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_events WHERE event_id=?', (event_id,)).fetchone()
        return self._event_row(row) if row else None

    def list_events(self, limit: int = 50, offset: int = 0, event_type: str = '') -> List[Dict[str, Any]]:
        limit = max(1, min(500, int(limit or 50)))
        offset = max(0, int(offset or 0))
        sql = 'SELECT * FROM mind_events'
        params: List[Any] = []
        if event_type:
            sql += ' WHERE type=?'
            params.append(event_type)
        sql += ' ORDER BY ts DESC, received_at DESC LIMIT ? OFFSET ?'
        params.extend([limit, offset])
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._event_row(r) for r in rows]

    def events_between(self, start: float, end: float, limit: int = 5000) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                'SELECT * FROM mind_events WHERE ts >= ? AND ts <= ? ORDER BY ts ASC LIMIT ?',
                (float(start), float(end), max(1, int(limit))),
            ).fetchall()
        return [self._event_row(r) for r in rows]

    def count_events(self, since: Optional[float] = None, until: Optional[float] = None) -> int:
        sql = 'SELECT COUNT(*) AS n FROM mind_events WHERE 1=1'
        params: List[Any] = []
        if since is not None:
            sql += ' AND ts >= ?'
            params.append(float(since))
        if until is not None:
            sql += ' AND ts <= ?'
            params.append(float(until))
        with self._lock, self._conn() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row['n'] if row else 0)

    def count_recent_fingerprint(self, fingerprint: str, since: float,
                                 exclude_event_id: str = '') -> int:
        if not fingerprint:
            return 0
        with self._lock, self._conn() as conn:
            row = conn.execute(
                'SELECT COUNT(*) AS n FROM mind_events WHERE fingerprint=? AND ts >= ? AND event_id <> ?',
                (fingerprint, float(since), str(exclude_event_id or '')),
            ).fetchone()
        return int(row['n'] if row else 0)

    def recent_by_subject(self, subject: str, limit: int = 5,
                          exclude_event_id: str = '') -> List[Dict[str, Any]]:
        """按 subject 找最近的认证类事件（payload JSON 子串匹配，转义通配符）。"""
        text = str(subject or '').strip()
        if not text:
            return []
        chunk = f'"subject": {json.dumps(text, ensure_ascii=False)}'
        pattern = f'%{_like_escape(chunk)}%'
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM mind_events WHERE type LIKE 'auth.%' ESCAPE '\\' "
                "AND payload LIKE ? ESCAPE '\\' AND event_id <> ? "
                'ORDER BY ts DESC LIMIT ?',
                (pattern, str(exclude_event_id or ''), max(1, min(50, int(limit or 5)))),
            ).fetchall()
        return [self._event_row(r) for r in rows]

    # ------------------------------------------------------------------
    # 基线（24 小时直方图）
    # ------------------------------------------------------------------
    def get_baseline(self, key: str) -> Dict[str, Any]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT total, hours FROM mind_baselines WHERE key=?', (str(key),)).fetchone()
        if row is None:
            return {'total': 0, 'hours': list(_EMPTY_HOURS)}
        hours = _loads(row['hours'], list(_EMPTY_HOURS))
        if not isinstance(hours, list) or len(hours) != 24:
            hours = list(_EMPTY_HOURS)
        return {'total': int(row['total'] or 0), 'hours': [int(h or 0) for h in hours]}

    def bump_baseline(self, key: str, hour: int, now: Optional[float] = None) -> Dict[str, Any]:
        hour = int(hour) % 24
        with self._lock:
            data = self.get_baseline(key)
            data['total'] += 1
            data['hours'][hour] += 1
            with self._conn() as conn:
                conn.execute(
                    'INSERT INTO mind_baselines(key, total, hours, updated_at) VALUES(?,?,?,?) '
                    'ON CONFLICT(key) DO UPDATE SET total=excluded.total, hours=excluded.hours, '
                    'updated_at=excluded.updated_at',
                    (str(key), data['total'], _dumps(data['hours']),
                     float(now if now is not None else time.time())),
                )
        return data

    # ------------------------------------------------------------------
    # 注意力账本
    # ------------------------------------------------------------------
    @staticmethod
    def _journal_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'],
            'ts': row['ts'],
            'event_id': row['event_id'],
            'event_type': row['event_type'],
            'node': row['node'],
            'lane': row['lane'],
            'salience': row['salience'],
            'components': _loads(row['components'], {}),
            'thought': row['thought'],
            'hypotheses': _loads(row['hypotheses'], []),
            'suggested_actions': _loads(row['suggested_actions'], []),
            'needs_human': bool(row['needs_human']),
            'confidence': row['confidence'],
            'engine': row['engine'],
            'feedback': row['feedback'],
            'feedback_note': row['feedback_note'],
            'feedback_at': row['feedback_at'],
        }

    def add_journal(self, entry: Dict[str, Any]) -> int:
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                'INSERT INTO mind_journal'
                '(ts, event_id, event_type, node, lane, salience, components, thought, '
                ' hypotheses, suggested_actions, needs_human, confidence, engine)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    float(entry.get('ts') or time.time()),
                    str(entry.get('event_id') or ''),
                    str(entry.get('event_type') or ''),
                    str(entry.get('node') or ''),
                    str(entry.get('lane') or 'archive'),
                    float(entry.get('salience') or 0),
                    _dumps(entry.get('components') or {}),
                    str(entry.get('thought') or ''),
                    _dumps(entry.get('hypotheses') or []),
                    _dumps(entry.get('suggested_actions') or []),
                    1 if entry.get('needs_human') else 0,
                    float(entry.get('confidence') if entry.get('confidence') is not None else 0.5),
                    str(entry.get('engine') or 'rule'),
                ),
            )
            return int(cur.lastrowid)

    def get_journal(self, journal_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_journal WHERE id=?', (int(journal_id),)).fetchone()
        return self._journal_row(row) if row else None

    def list_journal(self, limit: int = 30, offset: int = 0, lane: str = '',
                     since: Optional[float] = None) -> List[Dict[str, Any]]:
        limit = max(1, min(200, int(limit or 30)))
        offset = max(0, int(offset or 0))
        sql = 'SELECT * FROM mind_journal WHERE 1=1'
        params: List[Any] = []
        if lane:
            sql += ' AND lane=?'
            params.append(lane)
        if since is not None:
            sql += ' AND ts >= ?'
            params.append(float(since))
        sql += ' ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?'
        params.extend([limit, offset])
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._journal_row(r) for r in rows]

    def count_journal(self, lane: Optional[str] = None, since: Optional[float] = None,
                      event_type: Optional[str] = None) -> int:
        sql = 'SELECT COUNT(*) AS n FROM mind_journal WHERE 1=1'
        params: List[Any] = []
        if lane:
            sql += ' AND lane=?'
            params.append(lane)
        if since is not None:
            sql += ' AND ts >= ?'
            params.append(float(since))
        if event_type:
            sql += ' AND event_type=?'
            params.append(event_type)
        with self._lock, self._conn() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row['n'] if row else 0)

    def update_feedback(self, journal_id: int, verdict: str, note: str = '',
                        now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                'UPDATE mind_journal SET feedback=?, feedback_note=?, feedback_at=? WHERE id=?',
                (str(verdict), str(note or '')[:300],
                 float(now if now is not None else time.time()), int(journal_id)),
            )
            if not cur.rowcount:
                return None
        return self.get_journal(journal_id)

    # ------------------------------------------------------------------
    # 长期记忆
    # ------------------------------------------------------------------
    @staticmethod
    def _memory_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'],
            'kind': row['kind'],
            'key': row['key'],
            'content': row['content'],
            'confidence': row['confidence'],
            'evidence': _loads(row['evidence'], []),
            'meta': _loads(row['meta'], {}),
            'status': row['status'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'last_confirmed_at': row['last_confirmed_at'],
            'expires_at': row['expires_at'],
        }

    def get_memory(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                'SELECT * FROM mind_memories WHERE kind=? AND key=?', (str(kind), str(key)),
            ).fetchone()
        return self._memory_row(row) if row else None

    def upsert_memory(self, kind: str, key: str, content: str, confidence: float = 0.5,
                      evidence: Optional[List[str]] = None, meta: Optional[Dict[str, Any]] = None,
                      now: Optional[float] = None, expires_at: float = 0,
                      conflict_guard: bool = False) -> Dict[str, Any]:
        """同一 (kind, key) 再写入视为「再次确认」：合并证据、取较高置信度。

        ``conflict_guard=True`` 时启用知识冲突处理：内容变化但新置信度低于旧值 →
        不悄悄覆盖，登记一条待裁决冲突并保留旧知识；新置信度不低于旧值 → 版本化覆盖，
        在 ``meta.supersedes`` 留存旧说法并在冲突表留审计记录。
        """
        now = float(now if now is not None else time.time())
        kind = str(kind or 'semantic')
        key = str(key or '')
        if not key:
            raise ValueError('记忆缺少 key')
        evidence = [str(x) for x in (evidence or []) if x]
        try:
            confidence = max(0.0, min(1.0, float(confidence)))
        except (TypeError, ValueError):
            confidence = 0.5
        new_content = str(content)
        with self._lock:
            existing = self.get_memory(kind, key)
            if existing:
                old_content = str(existing.get('content') or '')
                old_conf = float(existing.get('confidence') or 0)
                merged_meta = dict(existing.get('meta') or {})
                if isinstance(meta, dict):
                    merged_meta.update(meta)
                merged_meta['confirmations'] = int(merged_meta.get('confirmations') or 1) + 1
                content_changed = _normalize_claim(old_content) != _normalize_claim(new_content)
                if conflict_guard and content_changed and confidence < old_conf - 1e-9:
                    merged_meta['pending_conflict_at'] = now
                    merged_meta['pending_content'] = new_content[:300]
                    merged_meta['pending_confidence'] = confidence
                    with self._conn() as conn:
                        cur = conn.execute(
                            'INSERT INTO mind_memory_conflicts(ts, kind, key, old_content, old_confidence, '
                            'new_content, new_confidence, evidence, source, status) VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (now, kind, key, old_content[:1000], old_conf, new_content[:1000], confidence,
                             _dumps(evidence), 'upsert', 'pending'),
                        )
                        conflict_id = int(cur.lastrowid)
                        conn.execute(
                            'UPDATE mind_memories SET meta=?, updated_at=? WHERE id=?',
                            (_dumps(merged_meta), now, int(existing['id'])),
                        )
                    rec = self.get_memory(kind, key) or {}
                    rec['conflict_id'] = conflict_id
                    rec['conflict'] = 'pending'
                    return rec
                merged_evidence: List[str] = list(existing.get('evidence') or [])
                for item in evidence:
                    if item not in merged_evidence:
                        merged_evidence.append(item)
                merged_evidence = merged_evidence[-80:]
                if conflict_guard and content_changed:
                    history = list(merged_meta.get('supersedes') or [])
                    history.append({
                        'content': old_content[:200], 'confidence': round(old_conf, 3),
                        'updated_at': float(existing.get('updated_at') or 0), 'superseded_at': now,
                    })
                    merged_meta['supersedes'] = history[-5:]
                    merged_meta['conflicts_count'] = int(merged_meta.get('conflicts_count') or 0) + 1
                    for stale in ('pending_conflict_at', 'pending_content', 'pending_confidence'):
                        merged_meta.pop(stale, None)
                    with self._conn() as conn:
                        conn.execute(
                            'INSERT INTO mind_memory_conflicts(ts, kind, key, old_content, old_confidence, '
                            'new_content, new_confidence, evidence, source, status, resolved_by, resolved_at) '
                            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                            (now, kind, key, old_content[:1000], old_conf, new_content[:1000], confidence,
                             _dumps(evidence), 'upsert', 'superseded', 'auto', now),
                        )
                        conn.execute(
                            'UPDATE mind_memories SET content=?, confidence=?, evidence=?, meta=?, '
                            'updated_at=?, last_confirmed_at=?, expires_at=? WHERE id=?',
                            (new_content, confidence, _dumps(merged_evidence), _dumps(merged_meta),
                             now, now, float(expires_at or 0), int(existing['id'])),
                        )
                else:
                    new_confidence = max(old_conf, confidence)
                    with self._conn() as conn:
                        conn.execute(
                            'UPDATE mind_memories SET content=?, confidence=?, evidence=?, meta=?, '
                            'updated_at=?, last_confirmed_at=?, expires_at=? WHERE id=?',
                            (new_content, new_confidence, _dumps(merged_evidence), _dumps(merged_meta),
                             now, now, float(expires_at or 0), int(existing['id'])),
                        )
            else:
                merged_meta = dict(meta or {})
                merged_meta.setdefault('confirmations', 1)
                with self._conn() as conn:
                    conn.execute(
                        'INSERT INTO mind_memories(kind, key, content, confidence, evidence, meta, '
                        ' status, created_at, updated_at, last_confirmed_at, expires_at)'
                        ' VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                        (kind, key, new_content, confidence, _dumps(evidence), _dumps(merged_meta),
                         'active', now, now, now, float(expires_at or 0)),
                    )
        return self.get_memory(kind, key) or {}

    def list_memories(self, kind: str = '', limit: int = 50) -> List[Dict[str, Any]]:
        limit = max(1, min(200, int(limit or 50)))
        sql = "SELECT * FROM mind_memories WHERE status='active'"
        params: List[Any] = []
        if kind:
            sql += ' AND kind=?'
            params.append(kind)
        sql += ' ORDER BY updated_at DESC, id DESC LIMIT ?'
        params.append(limit)
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._memory_row(r) for r in rows]

    def search_memories(self, text: str, limit: int = 5) -> List[Dict[str, Any]]:
        query = str(text or '').strip()
        if not query:
            return []
        pattern = f'%{_like_escape(query)}%'
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM mind_memories WHERE status='active' "
                "AND (content LIKE ? ESCAPE '\\' OR key LIKE ? ESCAPE '\\') "
                'ORDER BY updated_at DESC LIMIT ?',
                (pattern, pattern, max(1, min(50, int(limit or 5)))),
            ).fetchall()
        return [self._memory_row(r) for r in rows]

    def count_memories(self) -> int:
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM mind_memories WHERE status='active'").fetchone()
        return int(row['n'] if row else 0)

    # ------------------------------------------------------------------
    # 复盘
    # ------------------------------------------------------------------
    def add_reflection(self, ts: float, content: str, stats: Dict[str, Any],
                       memories_created: int, engine: str = 'rule') -> int:
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                'INSERT INTO mind_reflections(ts, content, stats, memories_created, engine) '
                'VALUES(?,?,?,?,?)',
                (float(ts), str(content), _dumps(stats or {}), int(memories_created),
                 str(engine or 'rule')),
            )
            return int(cur.lastrowid)

    def list_reflections(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                'SELECT * FROM mind_reflections ORDER BY ts DESC, id DESC LIMIT ?',
                (max(1, min(100, int(limit or 10))),),
            ).fetchall()
        return [{
            'id': r['id'], 'ts': r['ts'], 'content': r['content'],
            'stats': _loads(r['stats'], {}), 'memories_created': r['memories_created'],
            'engine': r['engine'],
        } for r in rows]

    # ------------------------------------------------------------------
    # 动作租约（阶段 2 起使用）
    # ------------------------------------------------------------------
    @staticmethod
    def _lease_row(row: sqlite3.Row) -> Dict[str, Any]:
        keys = set(row.keys())
        return {
            'id': row['id'], 'device': row['device'], 'holder': row['holder'],
            'purpose': row['purpose'], 'ttl_seconds': row['ttl_seconds'],
            'snapshot': _loads(row['snapshot'], {}), 'state': row['state'],
            'created_at': row['created_at'], 'expires_at': row['expires_at'],
            'released_at': row['released_at'], 'release_reason': row['release_reason'],
            'restore_result': (_loads(row['restore_result'], {})
                               if 'restore_result' in keys else {}),
        }

    def expire_leases(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = float(now if now is not None else time.time())
        expired: List[Dict[str, Any]] = []
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM mind_leases WHERE state='active' AND expires_at <= ?", (now,),
            ).fetchall()
            if rows:
                expired = [self._lease_row(r) for r in rows]
                conn.execute(
                    "UPDATE mind_leases SET state='expired', released_at=?, release_reason='ttl' "
                    "WHERE state='active' AND expires_at <= ?", (now, now),
                )
        return expired

    def acquire_lease(self, lease_id: str, device: str, *, holder: str = 'mind',
                      purpose: str = '', ttl_seconds: float = 30.0,
                      snapshot: Optional[Dict[str, Any]] = None,
                      now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """取得设备租约；同一设备已有活跃租约时返回 None（调用方应等待/抢占）。"""
        now = float(now if now is not None else time.time())
        ttl = max(1.0, float(ttl_seconds or 30.0))
        # 跨进程互斥：BEGIN IMMEDIATE 先取得 SQLite 写锁，再检查活跃租约并插入；
        # 进程内 RLock 只保护线程，不能单独保证多进程（Web + 命令行/定时任务）不重复占设备。
        with self._lock, self._conn() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                "UPDATE mind_leases SET state='expired', released_at=?, release_reason='ttl' "
                "WHERE state='active' AND expires_at <= ?", (now, now),
            )
            row = conn.execute(
                "SELECT id FROM mind_leases WHERE device=? AND state='active' LIMIT 1", (str(device),),
            ).fetchone()
            if row is not None:
                return None
            conn.execute(
                'INSERT INTO mind_leases(id, device, holder, purpose, ttl_seconds, snapshot, '
                ' state, created_at, expires_at) VALUES(?,?,?,?,?,?,?,?,?)',
                (str(lease_id), str(device), str(holder), str(purpose), ttl,
                 _dumps(snapshot or {}), 'active', now, now + ttl),
            )
        return self.get_lease(lease_id)

    def get_lease(self, lease_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_leases WHERE id=?', (str(lease_id),)).fetchone()
        return self._lease_row(row) if row else None

    def release_lease(self, lease_id: str, reason: str = 'released',
                      now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        now = float(now if now is not None else time.time())
        with self._lock, self._conn() as conn:
            conn.execute(
                "UPDATE mind_leases SET state='released', released_at=?, release_reason=? "
                "WHERE id=? AND state='active'", (now, str(reason or 'released'), str(lease_id)),
            )
        return self.get_lease(lease_id)

    def set_lease_restore(self, lease_id: str, result: Dict[str, Any]) -> None:
        """记录租约释放后的现场恢复结果（音量快照是否还原成功）。"""
        with self._lock, self._conn() as conn:
            conn.execute(
                'UPDATE mind_leases SET restore_result=? WHERE id=?',
                (_dumps(result or {}), str(lease_id)),
            )

    def list_active_leases(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = float(now if now is not None else time.time())
        self.expire_leases(now)
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM mind_leases WHERE state='active' AND expires_at > ? ORDER BY created_at",
                (now,),
            ).fetchall()
        return [self._lease_row(r) for r in rows]

    # ------------------------------------------------------------------
    # 动作账本（阶段 2：可逆动作与表达）
    # ------------------------------------------------------------------
    _ACTION_JSON_FIELDS = ('params', 'result', 'snapshot', 'restore', 'approvals')
    _ACTION_PLAIN_FIELDS = ('status', 'text', 'error', 'lease_id', 'requested_by', 'rule_id',
                            'approved_by', 'approved_at', 'finished_at')

    @staticmethod
    def _action_row(row: sqlite3.Row) -> Dict[str, Any]:
        keys = set(row.keys())
        return {
            'id': row['id'], 'ts': row['ts'], 'action': row['action'], 'risk': row['risk'],
            'node': row['node'], 'status': row['status'], 'text': row['text'],
            'params': _loads(row['params'], {}), 'result': _loads(row['result'], {}),
            'error': row['error'], 'lease_id': row['lease_id'],
            'snapshot': _loads(row['snapshot'], {}), 'restore': _loads(row['restore'], {}),
            'requested_by': row['requested_by'], 'approved_by': row['approved_by'],
            'approved_at': row['approved_at'],
            'approvals': (_loads(row['approvals'], []) if 'approvals' in keys else []),
            'rule_id': (row['rule_id'] if 'rule_id' in keys else ''),
            'created_at': row['created_at'], 'finished_at': row['finished_at'],
        }

    def create_action(self, action_id: str, action: str, risk: str = 'L1', node: str = '', *,
                      status: str = 'pending', text: str = '',
                      params: Optional[Dict[str, Any]] = None,
                      result: Optional[Dict[str, Any]] = None,
                      snapshot: Optional[Dict[str, Any]] = None,
                      restore: Optional[Dict[str, Any]] = None,
                      approvals: Optional[List[Dict[str, Any]]] = None,
                      lease_id: str = '', requested_by: str = '', rule_id: str = '',
                      error: str = '', ts: Optional[float] = None) -> Dict[str, Any]:
        now = float(ts if ts is not None else time.time())
        with self._lock, self._conn() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO mind_actions'
                '(id, ts, action, risk, node, status, text, params, result, error, lease_id, '
                ' snapshot, restore, requested_by, approvals, rule_id, created_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    str(action_id), now, str(action), str(risk), str(node or ''),
                    str(status or 'pending'), str(text or '')[:2000], _dumps(params or {}),
                    _dumps(result or {}), str(error or '')[:500], str(lease_id or ''),
                    _dumps(snapshot or {}), _dumps(restore or {}), str(requested_by or ''),
                    _dumps(list(approvals or [])), str(rule_id or ''), now,
                ),
            )
        return self.get_action(action_id) or {}

    def update_action(self, action_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        sets: List[str] = []
        params: List[Any] = []
        for key, value in fields.items():
            if key in self._ACTION_JSON_FIELDS:
                sets.append(f'{key}=?')
                if key == 'approvals':
                    params.append(_dumps(list(value or [])))
                else:
                    params.append(_dumps(value or {}))
            elif key in self._ACTION_PLAIN_FIELDS:
                sets.append(f'{key}=?')
                params.append(value)
        if not sets:
            return self.get_action(action_id)
        params.append(str(action_id))
        with self._lock, self._conn() as conn:
            conn.execute(f"UPDATE mind_actions SET {', '.join(sets)} WHERE id=?", params)
        return self.get_action(action_id)

    def get_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_actions WHERE id=?', (str(action_id),)).fetchone()
        return self._action_row(row) if row else None

    def list_actions(self, limit: int = 30, status: str = '', action: str = '') -> List[Dict[str, Any]]:
        limit = max(1, min(200, int(limit or 30)))
        sql = 'SELECT * FROM mind_actions WHERE 1=1'
        params: List[Any] = []
        if status:
            sql += ' AND status=?'
            params.append(str(status))
        if action:
            sql += ' AND action=?'
            params.append(str(action))
        sql += ' ORDER BY ts DESC, rowid DESC LIMIT ?'
        params.append(limit)
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._action_row(r) for r in rows]

    def count_rule_actions(self, rule_id: str, since: Optional[float] = None) -> int:
        """统计某条常设规则已触发的动作次数（用于冷却时间与每小时上限）。"""
        sql = 'SELECT COUNT(*) AS n FROM mind_actions WHERE rule_id=?'
        params: List[Any] = [str(rule_id)]
        if since is not None:
            sql += ' AND ts >= ?'
            params.append(float(since))
        with self._lock, self._conn() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row['n'] if row else 0)

    # ------------------------------------------------------------------
    # 常设规则（阶段 3：用户事先建立的授权策略，可审计、可停用）
    # ------------------------------------------------------------------
    @staticmethod
    def _rule_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'], 'name': row['name'], 'enabled': bool(row['enabled']),
            'event_type': row['event_type'], 'action': row['action'],
            'conditions': _loads(row['conditions'], {}),
            'action_params': _loads(row['action_params'], {}),
            'cooldown_seconds': row['cooldown_seconds'],
            'max_per_hour': int(row['max_per_hour']),
            'created_by': row['created_by'],
            'created_at': row['created_at'], 'updated_at': row['updated_at'],
        }

    def create_rule(self, rule_id: str, name: str, event_type: str, action: str, *,
                    conditions: Optional[Dict[str, Any]] = None,
                    action_params: Optional[Dict[str, Any]] = None,
                    cooldown_seconds: float = 300, max_per_hour: int = 3,
                    enabled: bool = True, created_by: str = '',
                    now: Optional[float] = None) -> Dict[str, Any]:
        now = float(now if now is not None else time.time())
        with self._lock, self._conn() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO mind_rules'
                '(id, name, enabled, event_type, action, conditions, action_params, '
                ' cooldown_seconds, max_per_hour, created_by, created_at, updated_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    str(rule_id), str(name or ''), 1 if enabled else 0, str(event_type),
                    str(action), _dumps(conditions or {}), _dumps(action_params or {}),
                    float(cooldown_seconds), int(max_per_hour), str(created_by or ''),
                    now, now,
                ),
            )
        return self.get_rule(rule_id) or {}

    def get_rule(self, rule_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_rules WHERE id=?', (str(rule_id),)).fetchone()
        return self._rule_row(row) if row else None

    def list_rules(self, limit: int = 100, enabled_only: bool = False) -> List[Dict[str, Any]]:
        sql = 'SELECT * FROM mind_rules'
        if enabled_only:
            sql += ' WHERE enabled=1'
        sql += ' ORDER BY created_at DESC, rowid DESC LIMIT ?'
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, (max(1, min(500, int(limit or 100))),)).fetchall()
        return [self._rule_row(r) for r in rows]

    def set_rule_enabled(self, rule_id: str, enabled: bool,
                         now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        now = float(now if now is not None else time.time())
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                'UPDATE mind_rules SET enabled=?, updated_at=? WHERE id=?',
                (1 if enabled else 0, now, str(rule_id)),
            )
            if not cur.rowcount:
                return None
        return self.get_rule(rule_id)

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock, self._conn() as conn:
            cur = conn.execute('DELETE FROM mind_rules WHERE id=?', (str(rule_id),))
            return bool(cur.rowcount)

    # ------------------------------------------------------------------
    # 规则变更审计（新增 / 启停 / 删除 / 导入 / 晋升）
    # ------------------------------------------------------------------
    @staticmethod
    def _rule_audit_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'], 'ts': row['ts'], 'rule_id': row['rule_id'],
            'action': row['action'], 'actor': row['actor'],
            'before': _loads(row['before'], {}), 'after': _loads(row['after'], {}),
            'note': row['note'],
        }

    def add_rule_audit(self, rule_id: str, action: str, actor: str = 'admin', *,
                       before: Optional[Dict[str, Any]] = None,
                       after: Optional[Dict[str, Any]] = None,
                       note: str = '', ts: Optional[float] = None) -> Dict[str, Any]:
        now = float(ts if ts is not None else time.time())
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                'INSERT INTO mind_rule_audit(ts, rule_id, action, actor, before, after, note) '
                'VALUES(?,?,?,?,?,?,?)',
                (now, str(rule_id or ''), str(action or ''), str(actor or '')[:60],
                 _dumps(before or {}), _dumps(after or {}), str(note or '')[:300]),
            )
            audit_id = int(cur.lastrowid)
        return {'id': audit_id, 'ts': now, 'rule_id': str(rule_id or ''),
                'action': str(action or ''), 'actor': str(actor or '')[:60],
                'before': before or {}, 'after': after or {}, 'note': str(note or '')[:300]}

    def list_rule_audits(self, limit: int = 100, rule_id: str = '') -> List[Dict[str, Any]]:
        sql = 'SELECT * FROM mind_rule_audit'
        params: List[Any] = []
        if rule_id:
            sql += ' WHERE rule_id=?'
            params.append(str(rule_id))
        sql += ' ORDER BY ts DESC, id DESC LIMIT ?'
        params.append(max(1, min(500, int(limit or 100))))
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._rule_audit_row(r) for r in rows]

    def count_action_eval_metrics(self, now: Optional[float] = None) -> Dict[str, Any]:
        """运行指标聚合：回放评测 / 租约恢复 / 通知升级 / 现场对话 / 动作结果。"""
        now = float(now if now is not None else time.time())
        with self._lock, self._conn() as conn:
            lease_total = int(conn.execute('SELECT COUNT(*) AS n FROM mind_leases').fetchone()['n'])
            lease_active = int(conn.execute(
                "SELECT COUNT(*) AS n FROM mind_leases WHERE state='active'").fetchone()['n'])
            lease_rows = conn.execute(
                "SELECT state, release_reason, restore_result FROM mind_leases").fetchall()
            restore_ok = restore_failed = restore_skipped = recovered_ok = 0
            for row in lease_rows:
                rr = _loads(row['restore_result'], {})
                if not isinstance(rr, dict) or not rr:
                    continue
                if rr.get('skipped') or rr.get('ok') is None:
                    restore_skipped += 1
                elif rr.get('ok') is True:
                    restore_ok += 1
                    if row['release_reason'] == 'ttl' or row['state'] == 'expired':
                        recovered_ok += 1
                else:
                    restore_failed += 1
            notif_rows = conn.execute(
                'SELECT status, require_receipt, escalated FROM mind_notifications').fetchall()
            notif_total = len(notif_rows)
            notif_receipt = sum(1 for r in notif_rows if r['require_receipt'])
            notif_acked = sum(1 for r in notif_rows if r['status'] == 'acked')
            notif_deferred = sum(1 for r in notif_rows if r['status'] == 'deferred')
            notif_escalated = sum(1 for r in notif_rows if int(r['escalated'] or 0) > 0)
            live_rows = conn.execute(
                'SELECT status, handback, restore, remote FROM mind_live_sessions').fetchall()
            live_total = len(live_rows)
            live_active = sum(1 for r in live_rows if r['status'] == 'active')
            live_handback = sum(1 for r in live_rows if r['handback'])
            live_restore_failed = 0
            remote_sessions = 0
            for r in live_rows:
                rr = _loads(r['restore'], {})
                if isinstance(rr, dict) and rr.get('ok') is False:
                    live_restore_failed += 1
                rm = _loads(r['remote'], {})
                if isinstance(rm, dict) and rm.get('enabled'):
                    remote_sessions += 1
            action_rows = conn.execute('SELECT status, risk FROM mind_actions').fetchall()
            actions_total = len(action_rows)
            actions_failed = sum(1 for r in action_rows if r['status'] in ('failed', 'denied', 'blocked'))
            actions_by_status: Dict[str, int] = {}
            for r in action_rows:
                actions_by_status[r['status']] = actions_by_status.get(r['status'], 0) + 1
            journal_rows = conn.execute(
                'SELECT feedback, lane FROM mind_journal WHERE feedback IN (\'important\',\'not_important\')'
            ).fetchall()
            labeled = len(journal_rows)
            important = sum(1 for r in journal_rows if r['feedback'] == 'important')
            not_important = sum(1 for r in journal_rows if r['feedback'] == 'not_important')
            last_eval = conn.execute(
                'SELECT ts, kind, metrics FROM mind_evals ORDER BY ts DESC, id DESC LIMIT 1').fetchone()
            eval_count = int(conn.execute('SELECT COUNT(*) AS n FROM mind_evals').fetchone()['n'])
        return {
            'leases': {
                'total': lease_total, 'active': lease_active,
                'restore_ok': restore_ok, 'restore_failed': restore_failed,
                'restore_skipped': restore_skipped, 'recovered_ok': recovered_ok,
                'restore_success_rate': round(restore_ok / (restore_ok + restore_failed), 4)
                if (restore_ok + restore_failed) else None,
            },
            'notifications': {
                'total': notif_total, 'receipt_required': notif_receipt,
                'acked': notif_acked, 'deferred': notif_deferred,
                'escalated': notif_escalated,
                'ack_rate': round(notif_acked / notif_receipt, 4) if notif_receipt else None,
                'escalation_rate': round(notif_escalated / notif_total, 4) if notif_total else None,
            },
            'live_sessions': {
                'total': live_total, 'active': live_active,
                'handback': live_handback, 'restore_failed': live_restore_failed,
                'remote': remote_sessions,
                'handback_rate': round(live_handback / live_total, 4) if live_total else None,
            },
            'actions': {
                'total': actions_total, 'failed': actions_failed,
                'by_status': actions_by_status,
                'failure_rate': round(actions_failed / actions_total, 4) if actions_total else None,
            },
            'feedback': {
                'labeled': labeled, 'important': important, 'not_important': not_important,
            },
            'evals': {
                'count': eval_count,
                'last': ({'ts': last_eval['ts'], 'kind': last_eval['kind'],
                          'metrics': _loads(last_eval['metrics'], {})} if last_eval else None),
            },
        }

    # ------------------------------------------------------------------
    # 自学习：影子提案 / 回放评测 / 记忆冲突
    # ------------------------------------------------------------------
    @staticmethod
    def _proposal_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'],
            'ts': row['ts'],
            'kind': row['kind'],
            'status': row['status'],
            'title': row['title'],
            'payload': _loads(row['payload'], {}),
            'shadow': _loads(row['shadow'], {}),
            'signature': row['signature'],
            'created_by': row['created_by'],
            'decided_by': row['decided_by'],
            'decided_at': row['decided_at'],
            'note': row['note'],
            'result': _loads(row['result'], {}),
        }

    def create_proposal(self, proposal_id: str, kind: str, title: str,
                        payload: Optional[Dict[str, Any]] = None,
                        shadow: Optional[Dict[str, Any]] = None, *,
                        signature: str = '', created_by: str = 'mind',
                        status: str = 'shadow', ts: Optional[float] = None) -> Dict[str, Any]:
        now = float(ts if ts is not None else time.time())
        with self._lock, self._conn() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO mind_proposals(id, ts, kind, status, title, payload, shadow, '
                ' signature, created_by) VALUES(?,?,?,?,?,?,?,?,?)',
                (str(proposal_id), now, str(kind), str(status), str(title or '')[:160],
                 _dumps(payload or {}), _dumps(shadow or {}), str(signature or ''),
                 str(created_by or 'mind')),
            )
        return self.get_proposal(proposal_id) or {}

    def get_proposal(self, proposal_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_proposals WHERE id=?', (str(proposal_id),)).fetchone()
        return self._proposal_row(row) if row else None

    def list_proposals(self, kind: str = '', status: str = '', limit: int = 50) -> List[Dict[str, Any]]:
        sql = 'SELECT * FROM mind_proposals WHERE 1=1'
        params: List[Any] = []
        if kind:
            sql += ' AND kind=?'
            params.append(str(kind))
        if status:
            sql += ' AND status=?'
            params.append(str(status))
        sql += ' ORDER BY ts DESC, rowid DESC LIMIT ?'
        params.append(max(1, min(200, int(limit or 50))))
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._proposal_row(r) for r in rows]

    def find_shadow_proposal(self, signature: str, kind: str = '') -> Optional[Dict[str, Any]]:
        if not signature:
            return None
        sql = "SELECT * FROM mind_proposals WHERE status='shadow' AND signature=?"
        params: List[Any] = [str(signature)]
        if kind:
            sql += ' AND kind=?'
            params.append(str(kind))
        sql += ' ORDER BY ts DESC LIMIT 1'
        with self._lock, self._conn() as conn:
            row = conn.execute(sql, params).fetchone()
        return self._proposal_row(row) if row else None

    _PROPOSAL_FIELDS = ('status', 'title', 'payload', 'shadow', 'decided_by', 'decided_at',
                        'note', 'result')

    def update_proposal(self, proposal_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        sets: List[str] = []
        params: List[Any] = []
        for key, value in fields.items():
            if key not in self._PROPOSAL_FIELDS:
                continue
            if key in ('payload', 'shadow', 'result'):
                value = _dumps(value or {})
            sets.append(f'{key}=?')
            params.append(value)
        if not sets:
            return self.get_proposal(proposal_id)
        params.append(str(proposal_id))
        with self._lock, self._conn() as conn:
            cur = conn.execute(f'UPDATE mind_proposals SET {", ".join(sets)} WHERE id=?', params)
            if not cur.rowcount:
                return None
        return self.get_proposal(proposal_id)

    def add_eval(self, kind: str, params: Dict[str, Any], metrics: Dict[str, Any],
                 ts: Optional[float] = None) -> int:
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                'INSERT INTO mind_evals(ts, kind, params, metrics) VALUES(?,?,?,?)',
                (float(ts if ts is not None else time.time()), str(kind or 'replay'),
                 _dumps(params or {}), _dumps(metrics or {})),
            )
            return int(cur.lastrowid)

    def list_evals(self, limit: int = 10) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                'SELECT * FROM mind_evals ORDER BY ts DESC, id DESC LIMIT ?',
                (max(1, min(100, int(limit or 10))),),
            ).fetchall()
        return [{
            'id': r['id'], 'ts': r['ts'], 'kind': r['kind'],
            'params': _loads(r['params'], {}), 'metrics': _loads(r['metrics'], {}),
        } for r in rows]

    @staticmethod
    def _conflict_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'],
            'ts': row['ts'],
            'kind': row['kind'],
            'key': row['key'],
            'old_content': row['old_content'],
            'old_confidence': row['old_confidence'],
            'new_content': row['new_content'],
            'new_confidence': row['new_confidence'],
            'evidence': _loads(row['evidence'], []),
            'source': row['source'],
            'status': row['status'],
            'resolved_by': row['resolved_by'],
            'resolved_at': row['resolved_at'],
        }

    def get_memory_conflict(self, conflict_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_memory_conflicts WHERE id=?',
                               (int(conflict_id),)).fetchone()
        return self._conflict_row(row) if row else None

    def list_memory_conflicts(self, status: str = 'pending', kind: str = '', key: str = '',
                              limit: int = 50) -> List[Dict[str, Any]]:
        sql = 'SELECT * FROM mind_memory_conflicts WHERE 1=1'
        params: List[Any] = []
        if status:
            sql += ' AND status=?'
            params.append(str(status))
        if kind:
            sql += ' AND kind=?'
            params.append(str(kind))
        if key:
            sql += ' AND key=?'
            params.append(str(key))
        sql += ' ORDER BY ts DESC, id DESC LIMIT ?'
        params.append(max(1, min(200, int(limit or 50))))
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._conflict_row(r) for r in rows]

    def add_memory_conflict(self, kind: str, key: str, old_content: str, old_confidence: float,
                            new_content: str, new_confidence: float, *,
                            evidence: Optional[List[str]] = None, source: str = '',
                            status: str = 'pending', ts: Optional[float] = None) -> int:
        now = float(ts if ts is not None else time.time())
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                'INSERT INTO mind_memory_conflicts(ts, kind, key, old_content, old_confidence, '
                'new_content, new_confidence, evidence, source, status) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (now, str(kind), str(key), str(old_content)[:1000], float(old_confidence),
                 str(new_content)[:1000], float(new_confidence),
                 _dumps([str(x) for x in (evidence or []) if x]), str(source or ''), str(status)),
            )
            return int(cur.lastrowid)

    def resolve_memory_conflict(self, conflict_id: int, accept: bool,
                                resolved_by: str = 'admin', now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """裁决一条待处理的记忆冲突：accept=True 采纳新说法，否则保留旧知识。"""
        now = float(now if now is not None else time.time())
        conflict = self.get_memory_conflict(conflict_id)
        if conflict is None:
            return None
        if conflict.get('status') != 'pending':
            return {'ok': False, 'code': 'invalid', 'error': f"冲突状态为 {conflict.get('status')}，不可重复裁决",
                    'conflict': conflict}
        kind, key = str(conflict['kind']), str(conflict['key'])
        memory = self.get_memory(kind, key)
        if memory is None:
            memory = self.upsert_memory(kind, key, conflict['new_content'], conflict['new_confidence'],
                                        evidence=list(conflict.get('evidence') or []),
                                        now=now, conflict_guard=False)
        meta = dict(memory.get('meta') or {})
        meta.pop('pending_conflict_at', None)
        meta.pop('pending_content', None)
        meta.pop('pending_confidence', None)
        if accept:
            merged_evidence = list(memory.get('evidence') or [])
            for item in conflict.get('evidence') or []:
                if item and item not in merged_evidence:
                    merged_evidence.append(item)
            merged_evidence = merged_evidence[-80:]
            history = list(meta.get('supersedes') or [])
            history.append({
                'content': str(memory.get('content') or '')[:200],
                'confidence': round(float(memory.get('confidence') or 0), 3),
                'updated_at': float(memory.get('updated_at') or 0), 'superseded_at': now,
                'resolved_conflict': int(conflict_id),
            })
            meta['supersedes'] = history[-5:]
            meta['conflicts_count'] = int(meta.get('conflicts_count') or 0) + 1
            meta['resolved_conflict'] = {'id': int(conflict_id), 'accepted': True,
                                         'resolved_by': str(resolved_by or 'admin'), 'at': now}
            with self._lock, self._conn() as conn:
                conn.execute(
                    'UPDATE mind_memories SET content=?, confidence=?, evidence=?, meta=?, '
                    'updated_at=?, last_confirmed_at=? WHERE id=?',
                    (str(conflict['new_content']), float(conflict['new_confidence']),
                     _dumps(merged_evidence), _dumps(meta), now, now, int(memory['id'])),
                )
                conn.execute(
                    "UPDATE mind_memory_conflicts SET status='accepted', resolved_by=?, resolved_at=? WHERE id=?",
                    (str(resolved_by or 'admin'), now, int(conflict_id)),
                )
                conn.execute(
                    "UPDATE mind_memory_conflicts SET status='superseded', resolved_by=?, resolved_at=? "
                    "WHERE kind=? AND key=? AND status='pending' AND id<>?",
                    (str(resolved_by or 'admin'), now, kind, key, int(conflict_id)),
                )
        else:
            meta['resolved_conflict'] = {'id': int(conflict_id), 'accepted': False,
                                         'resolved_by': str(resolved_by or 'admin'), 'at': now}
            with self._lock, self._conn() as conn:
                conn.execute('UPDATE mind_memories SET meta=? WHERE id=?', (_dumps(meta), int(memory['id'])))
                conn.execute(
                    "UPDATE mind_memory_conflicts SET status='rejected', resolved_by=?, resolved_at=? WHERE id=?",
                    (str(resolved_by or 'admin'), now, int(conflict_id)),
                )
        return {'ok': True, 'conflict': self.get_memory_conflict(conflict_id),
                'memory': self.get_memory(kind, key)}

    # ------------------------------------------------------------------
    # 通知回执与逐级升级（阶段 5）
    # ------------------------------------------------------------------
    @staticmethod
    def _notification_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'],
            'action_id': row['action_id'],
            'ts': row['ts'],
            'updated_at': row['updated_at'],
            'title': row['title'],
            'content': row['content'],
            'level': row['level'],
            'event_type': row['event_type'],
            'require_receipt': bool(row['require_receipt']),
            'receipt_timeout_seconds': row['receipt_timeout_seconds'],
            'max_escalations': int(row['max_escalations']),
            'status': row['status'],
            'deadline': row['deadline'],
            'next_escalation_at': row['next_escalation_at'],
            'escalated': int(row['escalated']),
            'acked_by': row['acked_by'],
            'acked_at': row['acked_at'],
            'ack_note': row['ack_note'],
            'history': _loads(row['history'], []),
            'meta': _loads(row['meta'], {}),
        }

    def create_notification(self, notification_id: str, action_id: str, title: str,
                            content: str, *, level: str = 'warning',
                            event_type: str = 'mind_alert',
                            require_receipt: bool = True,
                            receipt_timeout_seconds: float = 300.0,
                            max_escalations: int = 2,
                            status: str = 'pending', deadline: float = 0,
                            next_escalation_at: float = 0,
                            history: Optional[List[Dict[str, Any]]] = None,
                            meta: Optional[Dict[str, Any]] = None,
                            ts: Optional[float] = None) -> Dict[str, Any]:
        now = float(ts if ts is not None else time.time())
        with self._lock, self._conn() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO mind_notifications'
                '(id, action_id, ts, updated_at, title, content, level, event_type, '
                ' require_receipt, receipt_timeout_seconds, max_escalations, status, deadline, '
                ' next_escalation_at, escalated, history, meta) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    str(notification_id), str(action_id or ''), now, now,
                    str(title or '')[:200], str(content or '')[:2000], str(level or 'warning'),
                    str(event_type or 'mind_alert'), 1 if require_receipt else 0,
                    float(receipt_timeout_seconds), int(max_escalations), str(status or 'pending'),
                    float(deadline or 0), float(next_escalation_at or 0), 0,
                    _dumps(list(history or [])), _dumps(meta or {}),
                ),
            )
        return self.get_notification(notification_id) or {}

    def get_notification(self, notification_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_notifications WHERE id=?',
                               (str(notification_id),)).fetchone()
        return self._notification_row(row) if row else None

    def list_notifications(self, limit: int = 50, status: str = '') -> List[Dict[str, Any]]:
        sql = 'SELECT * FROM mind_notifications WHERE 1=1'
        params: List[Any] = []
        if status:
            sql += ' AND status=?'
            params.append(str(status))
        sql += ' ORDER BY ts DESC, rowid DESC LIMIT ?'
        params.append(max(1, min(200, int(limit or 50))))
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._notification_row(r) for r in rows]

    def list_due_notifications(self, now: float, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM mind_notifications WHERE status='pending' "
                'AND next_escalation_at > 0 AND next_escalation_at <= ? '
                'ORDER BY next_escalation_at ASC LIMIT ?',
                (float(now), max(1, min(200, int(limit or 50)))),
            ).fetchall()
        return [self._notification_row(r) for r in rows]

    def list_due_deferred_notifications(self, now: float, limit: int = 50) -> List[Dict[str, Any]]:
        """静默时段延迟发送的通知：到达 deliver_at（存于 next_escalation_at）后由慢循环发出。"""
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM mind_notifications WHERE status='deferred' "
                'AND next_escalation_at > 0 AND next_escalation_at <= ? '
                'ORDER BY next_escalation_at ASC LIMIT ?',
                (float(now), max(1, min(200, int(limit or 50)))),
            ).fetchall()
        return [self._notification_row(r) for r in rows]

    _NOTIFICATION_PLAIN_FIELDS = ('status', 'deadline', 'next_escalation_at', 'escalated',
                                   'acked_by', 'acked_at', 'ack_note', 'updated_at')
    _NOTIFICATION_JSON_FIELDS = ('history', 'meta')

    def update_notification(self, notification_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        sets: List[str] = []
        params: List[Any] = []
        for key, value in fields.items():
            if key in self._NOTIFICATION_JSON_FIELDS:
                sets.append(f'{key}=?')
                params.append(_dumps(value or [] if key == 'history' else value or {}))
            elif key in self._NOTIFICATION_PLAIN_FIELDS:
                sets.append(f'{key}=?')
                params.append(value)
        if not sets:
            return self.get_notification(notification_id)
        params.append(str(notification_id))
        with self._lock, self._conn() as conn:
            cur = conn.execute(f'UPDATE mind_notifications SET {", ".join(sets)} WHERE id=?', params)
            if not cur.rowcount:
                return None
        return self.get_notification(notification_id)

    # ------------------------------------------------------------------
    # 现场对话会话 speak.live（阶段 5）
    # ------------------------------------------------------------------
    @staticmethod
    def _live_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'],
            'ts': row['ts'],
            'updated_at': row['updated_at'],
            'ended_at': row['ended_at'],
            'node': row['node'],
            'status': row['status'],
            'action_id': row['action_id'],
            'lease_id': row['lease_id'],
            'purpose': row['purpose'],
            'situation': row['situation'],
            'loud': bool(row['loud']),
            'max_turns': int(row['max_turns']),
            'max_seconds': float(row['max_seconds']),
            'turns_used': int(row['turns_used']),
            'expires_at': row['expires_at'],
            'end_reason': row['end_reason'],
            'handback': bool(row['handback']),
            'handback_reason': row['handback_reason'],
            'transcript': _loads(row['transcript'], []),
            'restore': _loads(row['restore'], {}),
            'remote': (_loads(row['remote'], {}) if 'remote' in row.keys() else {}),
            'error': row['error'],
        }

    def create_live_session(self, session_id: str, *, node: str = '', action_id: str = '',
                            lease_id: str = '', purpose: str = 'warn', situation: str = '',
                            loud: bool = True, max_turns: int = 4, max_seconds: float = 120.0,
                            expires_at: float = 0, transcript: Optional[List[Dict[str, Any]]] = None,
                            remote: Optional[Dict[str, Any]] = None,
                            status: str = 'active', ts: Optional[float] = None) -> Dict[str, Any]:
        now = float(ts if ts is not None else time.time())
        with self._lock, self._conn() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO mind_live_sessions'
                '(id, ts, updated_at, node, status, action_id, lease_id, purpose, situation, loud, '
                ' max_turns, max_seconds, turns_used, expires_at, transcript, remote) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    str(session_id), now, now, str(node or ''), str(status or 'active'),
                    str(action_id or ''), str(lease_id or ''), str(purpose or 'warn'),
                    str(situation or '')[:600], 1 if loud else 0, int(max_turns),
                    float(max_seconds), 0, float(expires_at or 0), _dumps(list(transcript or [])),
                    _dumps(remote or {}),
                ),
            )
        return self.get_live_session(session_id) or {}

    def get_live_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_live_sessions WHERE id=?',
                               (str(session_id),)).fetchone()
        return self._live_row(row) if row else None

    def list_live_sessions(self, limit: int = 20, status: str = '') -> List[Dict[str, Any]]:
        sql = 'SELECT * FROM mind_live_sessions WHERE 1=1'
        params: List[Any] = []
        if status:
            sql += ' AND status=?'
            params.append(str(status))
        sql += ' ORDER BY ts DESC, rowid DESC LIMIT ?'
        params.append(max(1, min(100, int(limit or 20))))
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._live_row(r) for r in rows]

    def list_expired_live_sessions(self, now: float) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM mind_live_sessions WHERE status='active' AND expires_at <= ? "
                'ORDER BY expires_at ASC', (float(now),),
            ).fetchall()
        return [self._live_row(r) for r in rows]

    _LIVE_PLAIN_FIELDS = ('status', 'updated_at', 'ended_at', 'turns_used', 'end_reason',
                          'handback', 'handback_reason', 'error')
    _LIVE_JSON_FIELDS = ('transcript', 'restore', 'remote')

    def update_live_session(self, session_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        sets: List[str] = []
        params: List[Any] = []
        for key, value in fields.items():
            if key in self._LIVE_JSON_FIELDS:
                sets.append(f'{key}=?')
                default_value = [] if key == 'transcript' else {}
                params.append(_dumps(value if value is not None else default_value))
            elif key in self._LIVE_PLAIN_FIELDS:
                sets.append(f'{key}=?')
                if key == 'handback':
                    params.append(1 if value else 0)
                else:
                    params.append(value)
        if not sets:
            return self.get_live_session(session_id)
        params.append(str(session_id))
        with self._lock, self._conn() as conn:
            cur = conn.execute(f'UPDATE mind_live_sessions SET {", ".join(sets)} WHERE id=?', params)
            if not cur.rowcount:
                return None
        return self.get_live_session(session_id)

    # ------------------------------------------------------------------
    # 自主审议 / 内驱目标 / 跨天计划 / 假设验证
    # ------------------------------------------------------------------
    @staticmethod
    def _thought_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'], 'ts': row['ts'], 'kind': row['kind'],
            'content': row['content'], 'evidence': _loads(row['evidence'], []),
            'meta': _loads(row['meta'], {}), 'engine': row['engine'],
            'created_at': row['created_at'],
        }

    def add_thought(self, thought_id: str, ts: float, kind: str, content: str,
                    *, evidence: Optional[List[Any]] = None, meta: Optional[Dict[str, Any]] = None,
                    engine: str = 'rule', created_at: float = 0) -> Dict[str, Any]:
        with self._lock, self._conn() as conn:
            conn.execute(
                'INSERT INTO mind_thoughts(id, ts, kind, content, evidence, meta, engine, created_at)'
                ' VALUES(?,?,?,?,?,?,?,?)',
                (str(thought_id), float(ts), str(kind)[:30], str(content)[:4000],
                 _dumps(evidence or []), _dumps(meta or {}), str(engine)[:20],
                 float(created_at or ts)),
            )
        return self.get_thought(str(thought_id)) or {}

    def get_thought(self, thought_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_thoughts WHERE id=?', (str(thought_id),)).fetchone()
        return self._thought_row(row) if row else None

    def list_thoughts(self, limit: int = 30, kind: str = '') -> List[Dict[str, Any]]:
        limit = max(1, min(200, int(limit or 30)))
        sql = 'SELECT * FROM mind_thoughts'
        params: List[Any] = []
        if kind:
            sql += ' WHERE kind=?'
            params.append(str(kind))
        sql += ' ORDER BY ts DESC, created_at DESC LIMIT ?'
        params.append(limit)
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._thought_row(r) for r in rows]

    @staticmethod
    def _goal_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'], 'ts': row['ts'], 'title': row['title'],
            'description': row['description'], 'source': row['source'],
            'status': row['status'], 'priority': row['priority'],
            'keywords': _loads(row['keywords'], []), 'rationale': row['rationale'],
            'evidence': _loads(row['evidence'], []), 'origin': row['origin'],
            'signature': row['signature'], 'decided_by': row['decided_by'],
            'decided_at': row['decided_at'], 'created_at': row['created_at'],
            'updated_at': row['updated_at'],
        }

    def create_goal(self, goal_id: str, title: str, *, description: str = '',
                    source: str = 'rule', status: str = 'proposed', priority: float = 0.5,
                    keywords: Optional[List[str]] = None, rationale: str = '',
                    evidence: Optional[List[Any]] = None, origin: str = '',
                    signature: str = '', now: Optional[float] = None) -> Dict[str, Any]:
        ts = float(now if now is not None else time.time())
        with self._lock, self._conn() as conn:
            conn.execute(
                'INSERT INTO mind_goals(id, ts, title, description, source, status, priority,'
                ' keywords, rationale, evidence, origin, signature, decided_by, decided_at,'
                ' created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (str(goal_id), ts, str(title)[:200], str(description)[:1000], str(source)[:20],
                 str(status)[:20], float(priority), _dumps(keywords or []),
                 str(rationale)[:1500], _dumps(evidence or []), str(origin)[:80],
                 str(signature)[:200], '', 0.0, ts, ts),
            )
        return self.get_goal(str(goal_id)) or {}

    def get_goal(self, goal_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_goals WHERE id=?', (str(goal_id),)).fetchone()
        return self._goal_row(row) if row else None

    def list_goals(self, status: str = '', limit: int = 50) -> List[Dict[str, Any]]:
        limit = max(1, min(200, int(limit or 50)))
        sql = 'SELECT * FROM mind_goals'
        params: List[Any] = []
        if status:
            sql += ' WHERE status=?'
            params.append(str(status))
        sql += ' ORDER BY ts DESC, created_at DESC LIMIT ?'
        params.append(limit)
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._goal_row(r) for r in rows]

    def find_goal_by_signature(self, signature: str) -> Optional[Dict[str, Any]]:
        if not signature:
            return None
        with self._lock, self._conn() as conn:
            row = conn.execute(
                'SELECT * FROM mind_goals WHERE signature=? ORDER BY ts DESC LIMIT 1',
                (str(signature),),
            ).fetchone()
        return self._goal_row(row) if row else None

    def update_goal(self, goal_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        allowed = {'title', 'description', 'status', 'priority', 'keywords', 'rationale',
                   'evidence', 'decided_by', 'decided_at', 'updated_at'}
        sets, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in ('keywords', 'evidence'):
                value = _dumps(value or [])
            sets.append(f'{key}=?')
            params.append(value)
        if not sets:
            return self.get_goal(goal_id)
        params.append(str(goal_id))
        with self._lock, self._conn() as conn:
            cur = conn.execute(f'UPDATE mind_goals SET {", ".join(sets)} WHERE id=?', params)
            if not cur.rowcount:
                return None
        return self.get_goal(goal_id)

    @staticmethod
    def _plan_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'], 'ts': row['ts'], 'goal_id': row['goal_id'],
            'title': row['title'], 'horizon_days': row['horizon_days'],
            'status': row['status'], 'steps': _loads(row['steps'], []),
            'rationale': row['rationale'], 'engine': row['engine'],
            'created_at': row['created_at'], 'updated_at': row['updated_at'],
        }

    def create_plan(self, plan_id: str, goal_id: str, title: str, *,
                    horizon_days: int = 7, status: str = 'active',
                    steps: Optional[List[Dict[str, Any]]] = None, rationale: str = '',
                    engine: str = 'rule', now: Optional[float] = None) -> Dict[str, Any]:
        ts = float(now if now is not None else time.time())
        with self._lock, self._conn() as conn:
            conn.execute(
                'INSERT INTO mind_plans(id, ts, goal_id, title, horizon_days, status, steps,'
                ' rationale, engine, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (str(plan_id), ts, str(goal_id)[:60], str(title)[:200], int(horizon_days),
                 str(status)[:20], _dumps(steps or []), str(rationale)[:1500],
                 str(engine)[:20], ts, ts),
            )
        return self.get_plan(str(plan_id)) or {}

    def get_plan(self, plan_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_plans WHERE id=?', (str(plan_id),)).fetchone()
        return self._plan_row(row) if row else None

    def list_plans(self, goal_id: str = '', status: str = '', limit: int = 50) -> List[Dict[str, Any]]:
        limit = max(1, min(200, int(limit or 50)))
        sql = 'SELECT * FROM mind_plans WHERE 1=1'
        params: List[Any] = []
        if goal_id:
            sql += ' AND goal_id=?'
            params.append(str(goal_id))
        if status:
            sql += ' AND status=?'
            params.append(str(status))
        sql += ' ORDER BY ts DESC, created_at DESC LIMIT ?'
        params.append(limit)
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._plan_row(r) for r in rows]

    def update_plan(self, plan_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        allowed = {'title', 'horizon_days', 'status', 'steps', 'rationale', 'updated_at'}
        sets, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == 'steps':
                value = _dumps(value or [])
            sets.append(f'{key}=?')
            params.append(value)
        if not sets:
            return self.get_plan(plan_id)
        params.append(str(plan_id))
        with self._lock, self._conn() as conn:
            cur = conn.execute(f'UPDATE mind_plans SET {", ".join(sets)} WHERE id=?', params)
            if not cur.rowcount:
                return None
        return self.get_plan(plan_id)

    @staticmethod
    def _hypothesis_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'id': row['id'], 'ts': row['ts'], 'statement': row['statement'],
            'confidence': row['confidence'], 'status': row['status'],
            'source': row['source'], 'goal_id': row['goal_id'],
            'evidence': _loads(row['evidence'], []), 'probes': _loads(row['probes'], []),
            'checks': _loads(row['checks'], []), 'signature': row['signature'],
            'expires_at': row['expires_at'], 'created_at': row['created_at'],
            'updated_at': row['updated_at'],
        }

    def create_hypothesis(self, hypothesis_id: str, statement: str, *,
                          confidence: float = 0.5, source: str = 'rule', goal_id: str = '',
                          evidence: Optional[List[Any]] = None,
                          probes: Optional[List[Dict[str, Any]]] = None,
                          signature: str = '', expires_at: float = 0,
                          now: Optional[float] = None) -> Dict[str, Any]:
        ts = float(now if now is not None else time.time())
        with self._lock, self._conn() as conn:
            conn.execute(
                'INSERT INTO mind_hypotheses(id, ts, statement, confidence, status, source,'
                ' goal_id, evidence, probes, checks, signature, expires_at, created_at, updated_at)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (str(hypothesis_id), ts, str(statement)[:400], float(confidence), 'open',
                 str(source)[:20], str(goal_id)[:60], _dumps(evidence or []),
                 _dumps(probes or []), '[]', str(signature)[:200], float(expires_at or 0),
                 ts, ts),
            )
        return self.get_hypothesis(str(hypothesis_id)) or {}

    def get_hypothesis(self, hypothesis_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute('SELECT * FROM mind_hypotheses WHERE id=?', (str(hypothesis_id),)).fetchone()
        return self._hypothesis_row(row) if row else None

    def list_hypotheses(self, status: str = '', limit: int = 50) -> List[Dict[str, Any]]:
        limit = max(1, min(200, int(limit or 50)))
        sql = 'SELECT * FROM mind_hypotheses'
        params: List[Any] = []
        if status:
            sql += ' WHERE status=?'
            params.append(str(status))
        sql += ' ORDER BY ts DESC, created_at DESC LIMIT ?'
        params.append(limit)
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._hypothesis_row(r) for r in rows]

    def find_hypothesis_by_signature(self, signature: str, since: float = 0) -> Optional[Dict[str, Any]]:
        if not signature:
            return None
        with self._lock, self._conn() as conn:
            row = conn.execute(
                'SELECT * FROM mind_hypotheses WHERE signature=? AND ts>=? ORDER BY ts DESC LIMIT 1',
                (str(signature), float(since)),
            ).fetchone()
        return self._hypothesis_row(row) if row else None

    def update_hypothesis(self, hypothesis_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        allowed = {'statement', 'confidence', 'status', 'goal_id', 'evidence', 'probes',
                   'checks', 'expires_at', 'updated_at'}
        sets, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in ('evidence', 'probes', 'checks'):
                value = _dumps(value or [])
            sets.append(f'{key}=?')
            params.append(value)
        if not sets:
            return self.get_hypothesis(hypothesis_id)
        params.append(str(hypothesis_id))
        with self._lock, self._conn() as conn:
            cur = conn.execute(f'UPDATE mind_hypotheses SET {", ".join(sets)} WHERE id=?', params)
            if not cur.rowcount:
                return None
        return self.get_hypothesis(hypothesis_id)

    def autonomy_stats(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = float(now if now is not None else time.time())
        with self._lock, self._conn() as conn:
            thoughts = conn.execute('SELECT COUNT(*) AS n FROM mind_thoughts').fetchone()['n']
            thoughts_24h = conn.execute(
                'SELECT COUNT(*) AS n FROM mind_thoughts WHERE ts>=?', (now - 86400,),
            ).fetchone()['n']
            goals_active = conn.execute(
                "SELECT COUNT(*) AS n FROM mind_goals WHERE status='active'",
            ).fetchone()['n']
            goals_proposed = conn.execute(
                "SELECT COUNT(*) AS n FROM mind_goals WHERE status='proposed'",
            ).fetchone()['n']
            plans_active = conn.execute(
                "SELECT COUNT(*) AS n FROM mind_plans WHERE status='active'",
            ).fetchone()['n']
            hyp_open = conn.execute(
                "SELECT COUNT(*) AS n FROM mind_hypotheses WHERE status='open'",
            ).fetchone()['n']
        return {
            'thoughts_total': int(thoughts), 'thoughts_24h': int(thoughts_24h),
            'goals_active': int(goals_active), 'goals_proposed': int(goals_proposed),
            'plans_active': int(plans_active), 'hypotheses_open': int(hyp_open),
        }

    # ------------------------------------------------------------------
    # 汇总
    # ------------------------------------------------------------------
    def stats(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = float(now if now is not None else time.time())
        with self._lock, self._conn() as conn:
            events_total = conn.execute('SELECT COUNT(*) AS n FROM mind_events').fetchone()['n']
            events_24h = conn.execute(
                'SELECT COUNT(*) AS n FROM mind_events WHERE ts >= ?', (now - 86400,),
            ).fetchone()['n']
            journal_total = conn.execute('SELECT COUNT(*) AS n FROM mind_journal').fetchone()['n']
            journal_24h = conn.execute(
                'SELECT COUNT(*) AS n FROM mind_journal WHERE ts >= ?', (now - 86400,),
            ).fetchone()['n']
            deliberate_24h = conn.execute(
                "SELECT COUNT(*) AS n FROM mind_journal WHERE lane='deliberate' AND ts >= ?",
                (now - 86400,),
            ).fetchone()['n']
            deliberate_hour = conn.execute(
                "SELECT COUNT(*) AS n FROM mind_journal WHERE lane='deliberate' AND ts >= ?",
                (now - 3600,),
            ).fetchone()['n']
            memories_total = conn.execute(
                "SELECT COUNT(*) AS n FROM mind_memories WHERE status='active'",
            ).fetchone()['n']
            by_kind = conn.execute(
                "SELECT kind, COUNT(*) AS n FROM mind_memories WHERE status='active' GROUP BY kind",
            ).fetchall()
            last_reflection = conn.execute(
                'SELECT ts, content, engine FROM mind_reflections ORDER BY ts DESC, id DESC LIMIT 1',
            ).fetchone()
            actions_total = conn.execute('SELECT COUNT(*) AS n FROM mind_actions').fetchone()['n']
            actions_24h = conn.execute(
                'SELECT COUNT(*) AS n FROM mind_actions WHERE ts >= ?', (now - 86400,),
            ).fetchone()['n']
            notif_pending = conn.execute(
                "SELECT COUNT(*) AS n FROM mind_notifications WHERE status='pending'",
            ).fetchone()['n']
            live_active = conn.execute(
                "SELECT COUNT(*) AS n FROM mind_live_sessions WHERE status='active'",
            ).fetchone()['n']
        return {
            'notifications_pending': int(notif_pending),
            'live_sessions_active': int(live_active),
            'events_total': int(events_total),
            'events_24h': int(events_24h),
            'journal_total': int(journal_total),
            'journal_24h': int(journal_24h),
            'deliberate_24h': int(deliberate_24h),
            'deliberate_hour': int(deliberate_hour),
            'memories_total': int(memories_total),
            'memories_by_kind': {r['kind']: int(r['n']) for r in by_kind},
            'actions_total': int(actions_total),
            'actions_24h': int(actions_24h),
            'last_reflection': (
                {'ts': last_reflection['ts'], 'content': last_reflection['content'],
                 'engine': last_reflection['engine']}
                if last_reflection else None
            ),
        }


def format_ts(ts: Any) -> str:
    """把 unix 时间戳格式化为本地可读时间（供消息与页面使用）。"""
    try:
        return datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError, OSError):
        return '—'
