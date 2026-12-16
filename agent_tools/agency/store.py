"""Agent 注册表与运行记录存储。

只存「配置与历史」，不存任何模型密钥：模型通过 ``model_provider_id`` 引用
AI 助手里的提供商，密钥仍由助手的加密存储管理。

表结构：
- ``agent_definitions``：主/子 Agent 的名册、人格、能力边界、模型、定时与开关；
- ``agent_runs``：每次运行的触发方式、状态、输入输出、耗时；
- ``agent_schedule_fires``：按 Agent + 日期去重，保证定时任务重启后不重复执行。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_definitions (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'sub',
    description TEXT DEFAULT '',
    persona TEXT DEFAULT '',
    intents TEXT DEFAULT '[]',
    capabilities TEXT DEFAULT '[]',
    model_provider_id TEXT DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    builtin INTEGER NOT NULL DEFAULT 0,
    schedule TEXT DEFAULT '{}',
    settings TEXT DEFAULT '{}',
    sort_order INTEGER NOT NULL DEFAULT 100,
    created_at TEXT DEFAULT '',
    updated_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS agent_runs (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    agent_name TEXT DEFAULT '',
    trigger TEXT DEFAULT 'manual',
    status TEXT DEFAULT 'running',
    goal TEXT DEFAULT '',
    intent TEXT DEFAULT '',
    input TEXT DEFAULT '{}',
    output TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    error TEXT DEFAULT '',
    duration_ms INTEGER DEFAULT 0,
    created_at TEXT DEFAULT '',
    finished_at TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_agent_runs_agent ON agent_runs(agent_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_runs_created ON agent_runs(created_at DESC);

CREATE TABLE IF NOT EXISTS agent_schedule_fires (
    agent_id TEXT NOT NULL,
    run_date TEXT NOT NULL,
    fired_at TEXT DEFAULT '',
    PRIMARY KEY (agent_id, run_date)
);

CREATE TABLE IF NOT EXISTS agency_settings (
    key TEXT PRIMARY KEY,
    value TEXT DEFAULT '{}',
    updated_at TEXT DEFAULT ''
);
"""


def _now() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _loads(value: Any, default: Any) -> Any:
    if value in (None, ''):
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _dumps(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _slug(text: str) -> str:
    value = re.sub(r'[^0-9A-Za-z_-]+', '_', str(text or '')).strip('_').lower()
    return value[:32] or 'agent'


class AgencyStoreError(Exception):
    pass


class AgencyStore:
    """Agent 名册与运行历史的 SQLite 存储。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        directory = os.path.dirname(db_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            conn.execute('PRAGMA journal_mode=WAL')

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 定义
    # ------------------------------------------------------------------
    @staticmethod
    def _row(row: sqlite3.Row) -> Dict[str, Any]:
        data = dict(row)
        data['intents'] = _loads(data.get('intents'), [])
        data['capabilities'] = _loads(data.get('capabilities'), [])
        data['schedule'] = _loads(data.get('schedule'), {})
        data['settings'] = _loads(data.get('settings'), {})
        data['enabled'] = bool(data.get('enabled'))
        data['builtin'] = bool(data.get('builtin'))
        return data

    def seed(self, definitions: List[Dict[str, Any]]) -> None:
        """只补齐缺失的内置 Agent，不覆盖用户已经改过的配置。"""
        now = _now()
        with self._connect() as conn:
            for item in definitions:
                conn.execute(
                    'INSERT OR IGNORE INTO agent_definitions '
                    '(id, display_name, role, description, persona, intents, capabilities, '
                    ' model_provider_id, enabled, builtin, schedule, settings, sort_order, '
                    ' created_at, updated_at) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (
                        item['id'],
                        item['display_name'],
                        item.get('role', 'sub'),
                        item.get('description', ''),
                        item.get('persona', ''),
                        _dumps(item.get('intents', [])),
                        _dumps(item.get('capabilities', [])),
                        item.get('model_provider_id', ''),
                        1 if item.get('enabled', True) else 0,
                        1 if item.get('builtin', True) else 0,
                        _dumps(item.get('schedule', {})),
                        _dumps(item.get('settings', {})),
                        int(item.get('sort_order', 100)),
                        now,
                        now,
                    ),
                )

    def list_agents(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_definitions "
                "ORDER BY CASE role WHEN 'orchestrator' THEN 0 ELSE 1 END, sort_order, created_at"
            ).fetchall()
        return [self._row(row) for row in rows]

    def get_agent(self, agent_id: str) -> Optional[Dict[str, Any]]:
        if not agent_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                'SELECT * FROM agent_definitions WHERE id = ?', (agent_id,)
            ).fetchone()
        return self._row(row) if row else None

    def create_agent(self, data: Dict[str, Any]) -> Dict[str, Any]:
        name = str(data.get('display_name') or '').strip()
        if not name:
            raise AgencyStoreError('请填写 Agent 名称')
        base = 'custom_' + _slug(data.get('id') or name)
        with self._connect() as conn:
            agent_id = base
            suffix = 2
            while conn.execute(
                'SELECT 1 FROM agent_definitions WHERE id = ?', (agent_id,)
            ).fetchone():
                agent_id = f'{base}_{suffix}'
                suffix += 1
            now = _now()
            conn.execute(
                'INSERT INTO agent_definitions '
                '(id, display_name, role, description, persona, intents, capabilities, '
                ' model_provider_id, enabled, builtin, schedule, settings, sort_order, '
                ' created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    agent_id, name, 'sub',
                    str(data.get('description') or ''),
                    str(data.get('persona') or ''),
                    _dumps(data.get('intents') or data.get('capabilities') or []),
                    _dumps(data.get('capabilities') or []),
                    str(data.get('model_provider_id') or ''),
                    1 if data.get('enabled', True) else 0,
                    0,
                    _dumps(data.get('schedule') or {}),
                    _dumps(data.get('settings') or {}),
                    int(data.get('sort_order') or 200),
                    now, now,
                ),
            )
        return self.get_agent(agent_id) or {}

    def update_agent(self, agent_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        current = self.get_agent(agent_id)
        if current is None:
            raise AgencyStoreError('Agent 不存在')

        fields: Dict[str, Any] = {}
        if 'display_name' in data:
            name = str(data.get('display_name') or '').strip()
            if not name:
                raise AgencyStoreError('Agent 名称不能为空')
            fields['display_name'] = name
        for key in ('description', 'persona', 'model_provider_id'):
            if key in data:
                fields[key] = str(data.get(key) or '')
        for key in ('intents', 'capabilities'):
            if key in data:
                value = data.get(key)
                if not isinstance(value, list):
                    raise AgencyStoreError(f'{key} 必须是数组')
                fields[key] = _dumps([str(v) for v in value if str(v).strip()])
        if 'enabled' in data:
            fields['enabled'] = 1 if data.get('enabled') else 0
        if 'schedule' in data:
            schedule = dict(data.get('schedule') or {})
            time_text = str(schedule.get('time') or '08:30').strip()
            if not re.match(r'^([01]\d|2[0-3]):[0-5]\d$', time_text):
                raise AgencyStoreError('定时时间格式应为 HH:MM')
            schedule['time'] = time_text
            schedule['type'] = str(schedule.get('type') or 'daily')
            schedule['enabled'] = bool(schedule.get('enabled'))
            fields['schedule'] = _dumps(schedule)
        if 'settings' in data:
            settings = dict(data.get('settings') or {})
            fields['settings'] = _dumps(settings)
        if 'sort_order' in data:
            fields['sort_order'] = int(data.get('sort_order') or 100)

        if not fields:
            return current
        fields['updated_at'] = _now()
        assignments = ', '.join(f'{key} = ?' for key in fields)
        values = list(fields.values()) + [agent_id]
        with self._connect() as conn:
            conn.execute(f'UPDATE agent_definitions SET {assignments} WHERE id = ?', values)
        return self.get_agent(agent_id) or {}

    def delete_agent(self, agent_id: str) -> bool:
        current = self.get_agent(agent_id)
        if current is None:
            return False
        if current.get('builtin'):
            raise AgencyStoreError('内置 Agent 不能删除，可以禁用')
        with self._connect() as conn:
            conn.execute('DELETE FROM agent_definitions WHERE id = ?', (agent_id,))
        return True

    # ------------------------------------------------------------------
    # 全局运行参数
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        if not key:
            return default
        with self._connect() as conn:
            row = conn.execute(
                'SELECT value FROM agency_settings WHERE key = ?', (key,),
            ).fetchone()
        if not row:
            return default
        return _loads(row['value'], default)

    def set_setting(self, key: str, value: Any) -> None:
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO agency_settings (key, value, updated_at) VALUES (?,?,?) '
                'ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at',
                (key, _dumps(value), _now()),
            )

    # ------------------------------------------------------------------
    # 运行记录
    # ------------------------------------------------------------------
    def start_run(self, agent_id: str, agent_name: str, trigger: str,
                  goal: str, intent: str, inputs: Dict[str, Any]) -> str:
        run_id = _new_id()
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO agent_runs '
                '(id, agent_id, agent_name, trigger, status, goal, intent, input, created_at) '
                'VALUES (?,?,?,?,?,?,?,?,?)',
                (
                    run_id, agent_id, agent_name, trigger, 'running',
                    goal or '', intent or '', _dumps(inputs or {}), _now(),
                ),
            )
        return run_id

    def finish_run(self, run_id: str, status: str, output: str = '', summary: str = '',
                   error: str = '', duration_ms: int = 0) -> None:
        with self._connect() as conn:
            conn.execute(
                'UPDATE agent_runs SET status = ?, output = ?, summary = ?, error = ?, '
                'duration_ms = ?, finished_at = ? WHERE id = ?',
                (status, output or '', summary or '', error or '', int(duration_ms or 0), _now(), run_id),
            )

    def list_runs(self, agent_id: str = '', limit: int = 50,
                  include_output: bool = True) -> List[Dict[str, Any]]:
        query = 'SELECT * FROM agent_runs'
        params: List[Any] = []
        if agent_id:
            query += ' WHERE agent_id = ?'
            params.append(agent_id)
        query += ' ORDER BY created_at DESC LIMIT ?'
        params.append(max(1, min(int(limit or 50), 200)))
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data['input'] = _loads(data.get('input'), {})
            if not include_output:
                data['output'] = ''
            result.append(data)
        return result

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        if not run_id:
            return None
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM agent_runs WHERE id = ?', (run_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        data['input'] = _loads(data.get('input'), {})
        return data

    def update_run_input(self, run_id: str, patch: Dict[str, Any]) -> None:
        """把运行中产生的补充信息（如待确认操作）写回 input 字段。"""
        run = self.get_run(run_id)
        if run is None:
            return
        data = dict(run.get('input') or {})
        data.update(patch or {})
        with self._connect() as conn:
            conn.execute('UPDATE agent_runs SET input = ? WHERE id = ?', (_dumps(data), run_id))

    def last_run(self, agent_id: str) -> Optional[Dict[str, Any]]:
        runs = self.list_runs(agent_id, limit=1, include_output=False)
        return runs[0] if runs else None

    def count_runs_today(self) -> Dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS errors "
                "FROM agent_runs WHERE date(created_at) = date('now', 'localtime')"
            ).fetchone()
        return {'total': int(row['total'] or 0), 'errors': int(row['errors'] or 0)}

    # ------------------------------------------------------------------
    # 定时去重
    # ------------------------------------------------------------------
    def claim_schedule(self, agent_id: str, run_date: str) -> bool:
        """当天第一次抢占成功返回 True；已执行过返回 False。"""
        with self._connect() as conn:
            cursor = conn.execute(
                'INSERT OR IGNORE INTO agent_schedule_fires (agent_id, run_date, fired_at) '
                'VALUES (?, ?, ?)',
                (agent_id, run_date, _now()),
            )
            return cursor.rowcount > 0

    def schedule_fired(self, agent_id: str, run_date: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                'SELECT 1 FROM agent_schedule_fires WHERE agent_id = ? AND run_date = ?',
                (agent_id, run_date),
            ).fetchone()
        return row is not None