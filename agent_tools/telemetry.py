"""Agent 运行遥测：Token 用量、工具调用与工具心跳日志。

数据与 Agent 配置分开存放，默认落在 ``web_admin/data/telemetry.db``。
工具调用由 :class:`agent_tools.assistant.tools_catalog.ToolRunner` 写入，
模型用量由对话循环和子 Agent 循环写入；统计页只读这个库，不改业务数据。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_usage (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'chat',
    provider_id TEXT DEFAULT '',
    provider_name TEXT DEFAULT '',
    model TEXT DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    conversation_id TEXT DEFAULT '',
    run_id TEXT DEFAULT '',
    agent_id TEXT DEFAULT '',
    raw TEXT DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_created ON llm_usage(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_source ON llm_usage(source, created_at DESC);

CREATE TABLE IF NOT EXISTS tool_calls (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'tool',
    tool TEXT NOT NULL,
    label TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    error TEXT DEFAULT '',
    args_preview TEXT DEFAULT '',
    result_preview TEXT DEFAULT '',
    heartbeat_count INTEGER NOT NULL DEFAULT 0,
    run_id TEXT DEFAULT '',
    conversation_id TEXT DEFAULT '',
    agent_id TEXT DEFAULT '',
    created_at REAL NOT NULL,
    finished_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tool_created ON tool_calls(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tool_status ON tool_calls(status, created_at DESC);

CREATE TABLE IF NOT EXISTS tool_events (
    id TEXT PRIMARY KEY,
    call_id TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'info',
    message TEXT DEFAULT '',
    progress INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_event_call ON tool_events(call_id, created_at);
"""


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _first_int(data: Dict[str, Any], names: tuple) -> int:
    for name in names:
        if name in data:
            value = _as_int(data.get(name))
            if value:
                return value
    return 0


def normalize_usage(usage: Any) -> Dict[str, int]:
    """兼容 OpenAI / Anthropic / 常见网关的 usage 字段。"""
    data = usage if isinstance(usage, dict) else {}
    prompt = _first_int(data, ('prompt_tokens', 'input_tokens', 'promptTokens', 'inputTokens'))
    completion = _first_int(data, ('completion_tokens', 'output_tokens', 'completionTokens', 'outputTokens'))
    total = _first_int(data, ('total_tokens', 'totalTokens')) or prompt + completion
    details = data.get('prompt_tokens_details') if isinstance(data.get('prompt_tokens_details'), dict) else {}
    cached = _first_int(details, ('cached_tokens', 'cache_read_input_tokens'))
    if not cached:
        cached = _first_int(data, ('cached_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'))
    completion_details = data.get('completion_tokens_details') if isinstance(data.get('completion_tokens_details'), dict) else {}
    reasoning = _first_int(completion_details, ('reasoning_tokens',))
    return {
        'prompt_tokens': prompt,
        'completion_tokens': completion,
        'total_tokens': total,
        'cached_tokens': cached,
        'reasoning_tokens': reasoning,
    }


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(word in lowered for word in ('key', 'token', 'secret', 'password', 'authorization')):
                result[key] = '***'
            else:
                result[key] = _redact(item)
        return result
    if isinstance(value, list):
        return [_redact(item) for item in value[:20]]
    return value


def _preview(value: Any, limit: int = 500) -> str:
    try:
        text = json.dumps(_redact(value), ensure_ascii=False, default=str)
    except TypeError:
        text = str(value)
    return text[:limit]


def _time_text(value: float) -> str:
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(value or 0))


class TelemetryStore:
    """线程安全的轻量遥测库（每次操作独立连接）。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        folder = os.path.dirname(os.path.abspath(db_path))
        if folder:
            os.makedirs(folder, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            conn.execute('PRAGMA journal_mode=WAL')

    @contextmanager
    def _connect(self):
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
    # 写入
    # ------------------------------------------------------------------
    def record_usage(self, *, source: str = 'chat', provider_id: str = '',
                     provider_name: str = '', model: str = '', usage: Any = None,
                     conversation_id: str = '', run_id: str = '', agent_id: str = '') -> str:
        numbers = normalize_usage(usage)
        usage_id = _new_id()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO llm_usage
                   (id, source, provider_id, provider_name, model, prompt_tokens,
                    completion_tokens, total_tokens, cached_tokens, reasoning_tokens,
                    conversation_id, run_id, agent_id, raw, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (usage_id, source, provider_id, provider_name, model,
                 numbers['prompt_tokens'], numbers['completion_tokens'], numbers['total_tokens'],
                 numbers['cached_tokens'], numbers['reasoning_tokens'], conversation_id, run_id,
                 agent_id, _preview(usage, 2000), time.time()),
            )
        return usage_id

    def start_tool(self, *, source: str = 'tool', tool: str, label: str = '',
                   arguments: Any = None, run_id: str = '', conversation_id: str = '',
                   agent_id: str = '') -> str:
        call_id = _new_id()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO tool_calls
                   (id, source, tool, label, status, args_preview, run_id, conversation_id,
                    agent_id, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (call_id, source, tool, label or tool, 'running', _preview(arguments),
                 run_id, conversation_id, agent_id, time.time()),
            )
        return call_id

    def finish_tool(self, call_id: str, *, status: str, duration_ms: int = 0,
                    error: str = '', result: Any = None, heartbeat_count: int = 0) -> None:
        if not call_id:
            return
        with self._connect() as conn:
            conn.execute(
                """UPDATE tool_calls SET status=?, duration_ms=?, error=?, result_preview=?,
                   heartbeat_count=?, finished_at=? WHERE id=?""",
                (status or 'error', max(0, int(duration_ms or 0)), str(error or '')[:1000],
                 _preview(result), max(0, int(heartbeat_count or 0)), time.time(), call_id),
            )

    def event(self, call_id: str, message: str, *, level: str = 'info',
              progress: int = 0) -> None:
        if not call_id:
            return
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO tool_events (id, call_id, level, message, progress, created_at) VALUES (?,?,?,?,?,?)',
                (_new_id(), call_id, level, str(message or '')[:1000], max(0, min(100, int(progress or 0))), time.time()),
            )

    def heartbeat(self, call_id: str, elapsed_seconds: float, *, progress: int = 0) -> int:
        """记录一次工具心跳，返回累计心跳次数。"""
        if not call_id:
            return 0
        with self._connect() as conn:
            conn.execute(
                'UPDATE tool_calls SET heartbeat_count = heartbeat_count + 1 WHERE id = ?',
                (call_id,),
            )
            row = conn.execute(
                'SELECT heartbeat_count FROM tool_calls WHERE id = ?', (call_id,)
            ).fetchone()
            count = int(row['heartbeat_count'] or 0) if row else 0
            conn.execute(
                'INSERT INTO tool_events (id, call_id, level, message, progress, created_at) VALUES (?,?,?,?,?,?)',
                (_new_id(), call_id, 'info',
                 f'外层心跳：工具进程仍在运行，已 {int(elapsed_seconds)} 秒（第 {count} 次）',
                 max(0, min(100, int(progress or 0))), time.time()),
            )
        return count

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def usage_report(self, days: int = 30, source: str = '', model: str = '') -> Dict[str, Any]:
        days = max(1, min(int(days or 30), 365))
        since = time.time() - days * 86400
        clauses = ['created_at >= ?']
        params: List[Any] = [since]
        if source:
            clauses.append('source = ?')
            params.append(source)
        if model:
            clauses.append('model = ?')
            params.append(model)
        where = ' AND '.join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT date(created_at, 'unixepoch', 'localtime') AS day,
                           source, model, COUNT(*) AS calls,
                           SUM(prompt_tokens) AS prompt, SUM(completion_tokens) AS completion,
                           SUM(total_tokens) AS total, SUM(cached_tokens) AS cached,
                           SUM(reasoning_tokens) AS reasoning
                    FROM llm_usage WHERE {where}
                    GROUP BY day, source, model ORDER BY day DESC""",
                params,
            ).fetchall()
            models = conn.execute(
                f"""SELECT model, source, COUNT(*) AS calls, SUM(total_tokens) AS total
                    FROM llm_usage WHERE {where}
                    GROUP BY model, source ORDER BY total DESC""",
                params,
            ).fetchall()
            providers = conn.execute(
                f"""SELECT provider_name, provider_id, COUNT(*) AS calls,
                           SUM(prompt_tokens) AS prompt, SUM(completion_tokens) AS completion,
                           SUM(total_tokens) AS total
                    FROM llm_usage WHERE {where}
                    GROUP BY provider_name, provider_id ORDER BY total DESC""",
                params,
            ).fetchall()
            recent = conn.execute(
                f"""SELECT * FROM llm_usage WHERE {where}
                    ORDER BY created_at DESC LIMIT 100""",
                params,
            ).fetchall()
        by_day: Dict[str, Dict[str, Any]] = {}
        totals = {'calls': 0, 'prompt': 0, 'completion': 0, 'total': 0, 'cached': 0, 'reasoning': 0}
        for row in rows:
            day = row['day'] or ''
            item = by_day.setdefault(day, {
                'day': day, 'calls': 0, 'prompt': 0, 'completion': 0,
                'total': 0, 'cached': 0, 'reasoning': 0,
            })
            for key in ('calls', 'prompt', 'completion', 'total', 'cached', 'reasoning'):
                item[key] += int(row[key] or 0)
                totals[key] += int(row[key] or 0)
        return {
            'days': days,
            'totals': totals,
            'by_day': sorted(by_day.values(), key=lambda item: item['day']),
            'by_model': [
                {'model': row['model'] or '未命名', 'source': row['source'],
                 'calls': int(row['calls'] or 0), 'total': int(row['total'] or 0)}
                for row in models
            ],
            'by_provider': [
                {'provider': row['provider_name'] or row['provider_id'] or '未记录',
                 'calls': int(row['calls'] or 0),
                 'prompt': int(row['prompt'] or 0),
                 'completion': int(row['completion'] or 0),
                 'total': int(row['total'] or 0)}
                for row in providers
            ],
            'recent': [
                {'id': row['id'], 'source': row['source'],
                 'provider': row['provider_name'] or row['provider_id'] or '',
                 'model': row['model'] or '', 'prompt': int(row['prompt_tokens'] or 0),
                 'completion': int(row['completion_tokens'] or 0),
                 'total': int(row['total_tokens'] or 0),
                 'created_at': _time_text(row['created_at'])}
                for row in recent
            ],
        }

    def tool_report(self, days: int = 30, source: str = '', status: str = '',
                    tool: str = '', limit: int = 200) -> Dict[str, Any]:
        days = max(1, min(int(days or 30), 365))
        limit = max(1, min(int(limit or 200), 1000))
        since = time.time() - days * 86400
        clauses = ['created_at >= ?']
        params: List[Any] = [since]
        if source:
            clauses.append('source = ?')
            params.append(source)
        if status:
            clauses.append('status = ?')
            params.append(status)
        if tool:
            clauses.append('tool LIKE ?')
            params.append(f'%{tool}%')
        where = ' AND '.join(clauses)
        with self._connect() as conn:
            summary = conn.execute(
                f"""SELECT COUNT(*) AS calls, SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok,
                           SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS errors,
                           SUM(CASE WHEN status='pending_confirmation' THEN 1 ELSE 0 END) AS pending,
                           AVG(CASE WHEN duration_ms > 0 THEN duration_ms END) AS avg_ms,
                           MAX(duration_ms) AS max_ms,
                           SUM(heartbeat_count) AS heartbeats
                    FROM tool_calls WHERE {where}""",
                params,
            ).fetchone()
            rows = conn.execute(
                f"""SELECT tc.*,
                           (SELECT MAX(created_at) FROM tool_events e
                            WHERE e.call_id = tc.id
                              AND e.message NOT LIKE '外层心跳%') AS last_progress_at
                    FROM tool_calls tc WHERE {where}
                    ORDER BY tc.created_at DESC LIMIT ?""",
                params + [limit],
            ).fetchall()
            by_tool = conn.execute(
                f"""SELECT tool, COUNT(*) AS calls,
                           SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok,
                           AVG(CASE WHEN duration_ms > 0 THEN duration_ms END) AS avg_ms
                    FROM tool_calls WHERE {where}
                    GROUP BY tool ORDER BY calls DESC LIMIT 40""",
                params,
            ).fetchall()
        total = int(summary['calls'] or 0) if summary else 0
        ok = int(summary['ok'] or 0) if summary else 0
        return {
            'days': days,
            'summary': {
                'calls': total,
                'ok': ok,
                'errors': int(summary['errors'] or 0) if summary else 0,
                'pending': int(summary['pending'] or 0) if summary else 0,
                'success_rate': round(ok / total * 100, 1) if total else 0,
                'avg_ms': int(summary['avg_ms'] or 0) if summary else 0,
                'max_ms': int(summary['max_ms'] or 0) if summary else 0,
                'heartbeats': int(summary['heartbeats'] or 0) if summary else 0,
            },
            'by_tool': [
                {'tool': row['tool'], 'calls': int(row['calls'] or 0),
                 'ok': int(row['ok'] or 0), 'avg_ms': int(row['avg_ms'] or 0)}
                for row in by_tool
            ],
            'calls': [self._tool_row(row) for row in rows],
        }

    def tool_call(self, call_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT tc.*,
                          (SELECT MAX(created_at) FROM tool_events e
                           WHERE e.call_id = tc.id
                             AND e.message NOT LIKE '外层心跳%') AS last_progress_at
                   FROM tool_calls tc WHERE tc.id = ?""",
                (call_id,),
            ).fetchone()
            if row is None:
                return None
            events = conn.execute(
                'SELECT * FROM tool_events WHERE call_id = ? ORDER BY created_at ASC', (call_id,)
            ).fetchall()
        data = self._tool_row(row)
        data['events'] = [
            {'id': item['id'], 'level': item['level'], 'message': item['message'],
             'progress': int(item['progress'] or 0), 'created_at': _time_text(item['created_at'])}
            for item in events
        ]
        return data

    def recent_tool_logs(self, limit: int = 20, tool: str = '', status: str = '') -> List[Dict[str, Any]]:
        return self.tool_report(days=30, tool=tool, status=status, limit=limit)['calls']

    @staticmethod
    def _tool_row(row: sqlite3.Row) -> Dict[str, Any]:
        keys = row.keys()
        last_progress = row['last_progress_at'] if 'last_progress_at' in keys else 0
        return {
            'id': row['id'],
            'source': row['source'],
            'tool': row['tool'],
            'label': row['label'],
            'status': row['status'],
            'duration_ms': int(row['duration_ms'] or 0),
            'error': row['error'] or '',
            'args_preview': row['args_preview'] or '',
            'result_preview': row['result_preview'] or '',
            'heartbeat_count': int(row['heartbeat_count'] or 0),
            'run_id': row['run_id'] or '',
            'conversation_id': row['conversation_id'] or '',
            'agent_id': row['agent_id'] or '',
            'created_at': _time_text(row['created_at']),
            'finished_at': _time_text(row['finished_at']) if row['finished_at'] else '',
            'last_progress_at': _time_text(last_progress) if last_progress else '',
        }