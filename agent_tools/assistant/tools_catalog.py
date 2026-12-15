"""把系统内置工具、技能与外部 MCP 工具统一成 LLM 可调用的工具目录。

三层来源：
- **内置工具**：``agent_tools.tools.TOOLS``（读写分离，写工具带二次确认）；
- **技能**：分层 Agent 能力目录里的 ``skill``（多工具编排，如考勤日报）；
- **MCP**：外部 MCP 服务拉取到的工具，按 ``mcp_<服务>_<工具>`` 命名，避免与内置冲突。

执行结果统一成 ``{'status': 'ok'|'error'|'pending_confirmation', ...}``，
由编排层决定是回填给模型还是等用户确认。
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .mcp_client import MCPClient, MCPError
from agent_tools.tool_runtime import (
    bind as bind_tool_context,
    report_progress as report_tool_progress,
    reset as reset_tool_context,
)

WEB_SEARCH_SPEC: Dict[str, Any] = {
    'description': (
        '联网搜索公开网页，返回标题、链接与摘要。适合查最新政策、产品文档、'
        '新闻或系统外的公开资料；结果未经核实，回答时必须附原始链接并提示需交叉验证。'
    ),
    'parameters': {
        'type': 'object',
        'properties': {
            'query': {'type': 'string', 'description': '搜索关键词，尽量具体'},
            'max_results': {'type': 'integer', 'description': '返回条数，默认使用搜索源配置，最多 10'},
        },
        'required': ['query'],
    },
}

TOOL_LOG_SPEC: Dict[str, Any] = {
    'description': (
        '查看最近工具调用及其心跳/进度日志。用于确认一个耗时工具是在正常运行、'
        '还是已经卡住；返回工具名、状态、耗时、心跳次数和事件。'
    ),
    'parameters': {
        'type': 'object',
        'properties': {
            'call_id': {'type': 'string', 'description': '可选：查看某次工具调用的完整事件'},
            'tool': {'type': 'string', 'description': '可选：按工具名过滤'},
            'status': {'type': 'string', 'description': '可选：running/ok/error/pending_confirmation'},
            'limit': {'type': 'integer', 'description': '返回条数，默认 20，最多 100'},
        },
    },
}

WAIT_FOR_SPEC: Dict[str, Any] = {
    'description': (
        '等待一段时间后继续（最长 60 秒，受管理员运行参数限制）。适合轮询长任务、'
        '等待外部系统完成；等待期间工具会持续写心跳日志，不会把正常长任务误判为卡死。'
    ),
    'parameters': {
        'type': 'object',
        'properties': {
            'seconds': {'type': 'integer', 'description': '等待秒数，1–60'},
            'reason': {'type': 'string', 'description': '等待原因，便于日志排查'},
        },
        'required': ['seconds'],
    },
}


def _slug(text: str, limit: int = 28) -> str:
    value = re.sub(r'[^0-9A-Za-z_-]+', '_', str(text or '')).strip('_')
    return (value or 'item')[:limit]


def _truncate(value: Any, limit: int = 12000) -> str:
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    return text[:limit] + f'\n…（结果过长，已截断，原长 {len(text)} 字符）'


# 技能参数：LLM 需要明确的入参 schema，避免瞎填
SKILL_SPECS: Dict[str, Dict[str, Any]] = {
    'attendance_daily_report': {
        'description': '汇总指定时间范围的考勤记录与统计，生成考勤日报数据。',
        'parameters': {
            'type': 'object',
            'properties': {
                'start_date': {'type': 'string', 'description': '开始时间 YYYY-MM-DD HH:MM:SS'},
                'end_date': {'type': 'string', 'description': '结束时间 YYYY-MM-DD HH:MM:SS'},
                'limit': {'type': 'integer', 'description': '最多纳入的明细条数，默认 500'},
            },
        },
    },
    'system_health_overview': {
        'description': '汇总服务健康、设备数量与云端开关，给出系统健康总览。',
        'parameters': {'type': 'object', 'properties': {}},
    },
    'access_anomaly_brief': {
        'description': '汇总指定时间窗内的拒绝通行记录与异常比例，指出高风险人员与设备。',
        'parameters': {
            'type': 'object',
            'properties': {
                'start_date': {'type': 'string', 'description': '开始时间 YYYY-MM-DD HH:MM:SS'},
                'end_date': {'type': 'string', 'description': '结束时间 YYYY-MM-DD HH:MM:SS'},
                'limit': {'type': 'integer', 'description': '最多返回的拒绝记录条数，默认 200'},
            },
        },
    },
    'device_fleet_status': {
        'description': '列出全部设备的在线/离线状态与最近心跳，给出离线设备清单。',
        'parameters': {'type': 'object', 'properties': {}},
    },
}

AGENT_TOOL_SPECS: Dict[str, Dict[str, Any]] = {
    'agent_roster': {
        'description': '列出当前可用的主/子 Agent（巡检日报、运行日志、设备、人脸库、配置、系统运维等）及其职责。',
        'parameters': {'type': 'object', 'properties': {}},
    },
    'delegate_agent': {
        'description': '把任务派给指定子 Agent 执行，例如让巡检日报 Agent 生成日报、让运行日志 Agent 分析异常。写操作会返回待确认。',
        'parameters': {
            'type': 'object',
            'properties': {
                'agent_id': {'type': 'string', 'description': '目标 Agent ID，可从 agent_roster 获取'},
                'goal': {'type': 'string', 'description': '用一句话说明要它做什么'},
                'intent': {'type': 'string', 'description': '可选：明确指定能力名，多个能力的 Agent 建议填写'},
                'arguments': {'type': 'object', 'description': '可选：传给该 Agent 的参数'},
            },
            'required': ['agent_id', 'goal'],
        },
    },
}


class ToolRunner:
    """工具目录 + 执行器。"""

    def __init__(self, tool_registry, catalog=None, store=None, audit: Optional[Callable] = None,
                 upload_root: str = '', agency: Any = None, telemetry: Any = None,
                 heartbeat_seconds: int = 15, limits_provider=None):
        self.tool_registry = tool_registry
        self.capability_catalog = catalog
        self.store = store
        self.audit = audit
        self.upload_root = upload_root
        self.agency = agency
        self.telemetry = telemetry
        self.heartbeat_seconds = max(5, int(heartbeat_seconds or 15))
        self.limits_provider = limits_provider or (lambda: {})
        self._entries: Dict[str, Dict[str, Any]] = {}
        self._mcp_cache: Dict[str, MCPClient] = {}

    # ------------------------------------------------------------------
    # 目录构建
    # ------------------------------------------------------------------
    def refresh(self) -> None:
        entries: Dict[str, Dict[str, Any]] = {}
        # 1) 内置工具
        try:
            builtin = self.tool_registry.schema_list() if self.tool_registry else []
        except Exception:
            builtin = []
        for meta in builtin:
            name = meta.get('name')
            if not name:
                continue
            description = meta.get('description') or ''
            if meta.get('requires_confirmation'):
                description += '（写操作，执行前必须征得用户确认）'
            entries[name] = {
                'name': name,
                'source': 'builtin',
                'kind': 'tool',
                'description': description,
                'parameters': meta.get('parameters') or {'type': 'object', 'properties': {}},
                'requires_confirmation': bool(meta.get('requires_confirmation')),
                'tags': list(meta.get('tags') or []),
                'display_name': meta.get('display_name') or name,
            }

        # 1.1) 运行时可观测性工具：工具日志与可配置等待
        if self.telemetry is not None:
            entries['tool_logs'] = {
                'name': 'tool_logs', 'source': 'runtime', 'kind': 'tool',
                'description': TOOL_LOG_SPEC['description'],
                'parameters': TOOL_LOG_SPEC['parameters'],
                'requires_confirmation': False,
                'tags': ['运行时', '日志', '心跳'],
                'display_name': '工具运行日志',
            }
        entries['wait_for'] = {
            'name': 'wait_for', 'source': 'runtime', 'kind': 'tool',
            'description': WAIT_FOR_SPEC['description'],
            'parameters': WAIT_FOR_SPEC['parameters'],
            'requires_confirmation': False,
            'tags': ['运行时', '等待'],
            'display_name': '等待一段时间',
        }

        # 2) 技能
        if self.capability_catalog is not None:
            try:
                from agent_tools.agents.capabilities import CapabilityKind
                skills = self.capability_catalog.list(CapabilityKind.SKILL)
            except Exception:
                skills = []
            for skill in skills:
                name = skill.get('name')
                if not name or name in entries:
                    continue
                spec = SKILL_SPECS.get(name, {})
                entries[name] = {
                    'name': name,
                    'source': 'skill',
                    'kind': 'skill',
                    'description': skill.get('description') or spec.get('description') or '',
                    'parameters': spec.get('parameters') or {'type': 'object', 'properties': {}},
                    'requires_confirmation': False,
                    'tags': list(skill.get('tags') or []),
                    'display_name': name,
                }

        # 3) Agent 中心：名册与派单
        if self.agency is not None:
            roster = []
            try:
                roster = self.agency.roster()
            except Exception:
                roster = []
            roster_text = '、'.join(
                f"{item['id']}={item['display_name']}" for item in roster
                if item.get('role') != 'orchestrator'
            ) or '尚未配置'
            for name in ('agent_roster', 'delegate_agent'):
                spec = AGENT_TOOL_SPECS[name]
                entries[name] = {
                    'name': name,
                    'source': 'agent',
                    'kind': 'agent',
                    'description': spec['description'] + f'（可用：{roster_text}）',
                    'parameters': spec['parameters'],
                    'requires_confirmation': False,
                    'tags': ['Agent', '派单'],
                    'display_name': 'Agent 名册' if name == 'agent_roster' else '派单给子 Agent',
                }

        # 4) 联网搜索（配置了启用的搜索源才暴露）
        if self.store is not None:
            try:
                search_provider = self.store.get_default_web_search_provider(with_key=False)
            except Exception:
                search_provider = None
            if search_provider:
                entries['web_search'] = {
                    'name': 'web_search',
                    'source': 'web',
                    'kind': 'web',
                    'description': WEB_SEARCH_SPEC['description'] + f"（当前搜索源：{search_provider['name']}）",
                    'parameters': WEB_SEARCH_SPEC['parameters'],
                    'requires_confirmation': False,
                    'tags': ['联网', '搜索', search_provider['provider']],
                    'display_name': '联网搜索',
                }

        # 5) MCP
        if self.store is not None:
            for server in self.store.list_mcp_servers(with_token=False):
                if not server.get('enabled'):
                    continue
                for tool in server.get('tools') or []:
                    tool_name = str(tool.get('name') or '').strip()
                    if not tool_name:
                        continue
                    name = f"mcp_{_slug(server['name'], 18)}_{_slug(tool_name, 30)}"
                    base = name
                    suffix = 2
                    while name in entries:
                        name = f'{base}_{suffix}'
                        suffix += 1
                    entries[name] = {
                        'name': name,
                        'source': 'mcp',
                        'kind': 'mcp',
                        'description': f"[MCP:{server['name']}] {tool.get('description') or tool_name}",
                        'parameters': tool.get('input_schema') or {'type': 'object', 'properties': {}},
                        'requires_confirmation': bool(server.get('requires_confirmation')),
                        'tags': ['MCP', server['name']],
                        'display_name': tool_name,
                        'server_id': server['id'],
                        'server_name': server['name'],
                        'remote_name': tool_name,
                    }

        self._entries = entries

    def ensure(self) -> None:
        if not self._entries:
            self.refresh()

    # ------------------------------------------------------------------
    def specs(self, names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """OpenAI function-calling 工具清单。

        ``names`` 用于子 Agent 的能力边界：只暴露允许调用的工具，避免模型
        在循环里越界调用未授权能力。
        """
        self.ensure()
        allowed = {str(name) for name in (names or []) if str(name).strip()} or None
        return [
            {
                'type': 'function',
                'function': {
                    'name': entry['name'],
                    'description': entry['description'][:1024],
                    'parameters': entry['parameters'],
                },
            }
            for entry in self._entries.values()
            if allowed is None or entry['name'] in allowed
        ]

    def catalog(self) -> List[Dict[str, Any]]:
        self.ensure()
        return [
            {
                'name': entry['name'],
                'source': entry['source'],
                'kind': entry['kind'],
                'description': entry['description'],
                'requires_confirmation': entry['requires_confirmation'],
                'tags': entry['tags'],
                'display_name': entry.get('display_name') or entry['name'],
            }
            for entry in self._entries.values()
        ]

    def entry(self, name: str) -> Optional[Dict[str, Any]]:
        self.ensure()
        return self._entries.get(name)

    def requires_confirmation(self, name: str) -> bool:
        entry = self.entry(name)
        return bool(entry and entry.get('requires_confirmation'))

    def _limit(self, key: str, fallback: int) -> int:
        try:
            from agent_tools.runtime import effective_value, normalize_runtime
            return effective_value(normalize_runtime(self.limits_provider() or {}), key)
        except Exception:
            return fallback

    def _heartbeat_interval(self) -> int:
        return max(5, int(self._limit('tool_heartbeat_seconds', self.heartbeat_seconds) or self.heartbeat_seconds))

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def call(self, name: str, arguments: Optional[Dict[str, Any]], confirmed: bool = False,
             actor: str = 'assistant', attachments: Optional[List[Dict[str, Any]]] = None,
             source: str = 'tool', run_id: str = '', conversation_id: str = '',
             agent_id: str = '') -> Dict[str, Any]:
        entry = self.entry(name)
        if entry is None:
            return {'status': 'error', 'error': f'未知工具：{name}'}
        args = dict(arguments or {})
        started = time.time()
        call_id = ''
        stop_event = None
        beat_thread = None
        heartbeat_count = 0
        context_token = None
        if self.telemetry is not None:
            try:
                call_id = self.telemetry.start_tool(
                    source=source, tool=name, label=entry.get('display_name') or name,
                    arguments=args, run_id=run_id, conversation_id=conversation_id,
                    agent_id=agent_id,
                )
                self.telemetry.event(call_id, '工具开始执行')
                context_token = bind_tool_context(self.telemetry, call_id)
                stop_event = threading.Event()

                def _beat(call=call_id, event=stop_event):
                    nonlocal heartbeat_count
                    interval = self._heartbeat_interval()
                    while not event.wait(interval):
                        elapsed = time.time() - started
                        heartbeat_count = self.telemetry.heartbeat(
                            call, elapsed, progress=0,
                        )

                beat_thread = threading.Thread(
                    target=_beat, name=f'tool-heartbeat-{name}', daemon=True,
                )
                beat_thread.start()
            except Exception:
                if context_token is not None:
                    reset_tool_context(context_token)
                    context_token = None
                call_id = ''

        try:
            if entry['source'] == 'runtime':
                result = self._call_runtime(entry, args)
            elif entry['source'] == 'builtin':
                result = self._call_builtin(entry, args, confirmed, actor, attachments)
            elif entry['source'] == 'skill':
                result = self._call_skill(entry, args, confirmed)
            elif entry['source'] == 'agent':
                result = self._call_agent(entry, args, confirmed)
            elif entry['source'] == 'web':
                result = self._call_web(entry, args)
            else:
                result = self._call_mcp(entry, args)
        except Exception as exc:  # 工具内部异常不打断整轮对话
            result = {'status': 'error', 'error': str(exc)}
        finally:
            if context_token is not None:
                reset_tool_context(context_token)
            if stop_event is not None:
                stop_event.set()
            if beat_thread is not None:
                beat_thread.join(timeout=1.5)

        result['duration_ms'] = int((time.time() - started) * 1000)
        result['tool'] = name
        if call_id:
            try:
                self.telemetry.finish_tool(
                    call_id, status=result.get('status') or 'error',
                    duration_ms=result['duration_ms'], error=result.get('error') or '',
                    result=result.get('result') if result.get('status') == 'ok' else result,
                    heartbeat_count=heartbeat_count,
                )
                self.telemetry.event(
                    call_id,
                    f"工具结束：{result.get('status')}，耗时 {result['duration_ms']} ms",
                    level='info' if result.get('status') == 'ok' else 'warning',
                    progress=100,
                )
            except Exception:
                pass
        if result.get('status') == 'ok' and actor:
            self._audit(entry, args, actor, result)
        return result

    def _call_runtime(self, entry, args) -> Dict[str, Any]:
        if entry['name'] == 'tool_logs':
            if self.telemetry is None:
                return {'status': 'error', 'error': '遥测库未启用'}
            call_id = str(args.get('call_id') or '').strip()
            if call_id:
                detail = self.telemetry.tool_call(call_id)
                if detail is None:
                    return {'status': 'error', 'error': f'找不到工具调用：{call_id}'}
                return {'status': 'ok', 'result': detail}
            try:
                limit = max(1, min(int(args.get('limit') or 20), 100))
            except (TypeError, ValueError):
                limit = 20
            items = self.telemetry.recent_tool_logs(
                limit=limit, tool=str(args.get('tool') or ''),
                status=str(args.get('status') or ''),
            )
            return {'status': 'ok', 'result': {'calls': items, 'count': len(items)}}

        if entry['name'] == 'wait_for':
            max_wait = self._limit('tool_wait_max_seconds', 60)
            try:
                seconds = int(args.get('seconds') or 0)
            except (TypeError, ValueError):
                seconds = 0
            seconds = max(1, min(seconds, max_wait))
            reason = str(args.get('reason') or '').strip()
            started = time.time()
            for remaining in range(seconds, 0, -1):
                time.sleep(1)
                done = seconds - remaining + 1
                if done == 1 or done % 5 == 0 or remaining == 1:
                    report_tool_progress(
                        f"等待中 {done}/{seconds} 秒" + (f"：{reason}" if reason else ''),
                        progress=min(95, int(done / max(1, seconds) * 90)),
                    )
            return {
                'status': 'ok',
                'result': {
                    'waited_seconds': round(time.time() - started, 1),
                    'reason': reason,
                    'note': '等待已结束；如任务仍未完成，可再次调用 wait_for 或查看 tool_logs。',
                },
            }
        return {'status': 'error', 'error': f'未知运行时工具：{entry["name"]}'}

    def _call_builtin(self, entry, args, confirmed, actor, attachments) -> Dict[str, Any]:
        args = dict(args)
        args['_actor'] = actor
        if confirmed:
            args['_confirmed'] = True
        if attachments:
            args['_attachments'] = attachments
            if entry['name'] == 'add_face' and not args.get('image'):
                image = self._first_image_base64(attachments)
                if image:
                    args['image'] = image
        body, _code = self.tool_registry.dispatch(entry['name'], args)
        status = body.get('status')
        if status == 'ok':
            return {'status': 'ok', 'result': body.get('result')}
        if status == 'pending_confirmation':
            return {
                'status': 'pending_confirmation',
                'hint': body.get('message') or '该操作需要二次确认',
                'arguments': body.get('arguments') or args,
            }
        return {'status': 'error', 'error': body.get('error') or '工具执行失败'}

    def _call_skill(self, entry, args, confirmed) -> Dict[str, Any]:
        if self.capability_catalog is None:
            return {'status': 'error', 'error': '能力目录未加载'}
        try:
            result = self.capability_catalog.invoke(entry['name'], args, confirmed=confirmed)
            return {'status': 'ok', 'result': result}
        except Exception as exc:
            # ConfirmationRequired / CapabilityError 都按可读错误返回
            hint = getattr(exc, 'hint', '')
            if hint:
                return {'status': 'pending_confirmation', 'hint': hint, 'arguments': args}
            return {'status': 'error', 'error': str(exc)}

    def _call_agent(self, entry, args, confirmed) -> Dict[str, Any]:
        if self.agency is None:
            return {'status': 'error', 'error': 'Agent 中心未加载'}
        if entry['name'] == 'agent_roster':
            try:
                return {'status': 'ok', 'result': {'agents': self.agency.roster()}}
            except Exception as exc:
                return {'status': 'error', 'error': f'读取 Agent 名册失败：{exc}'}

        agent_id = str(args.get('agent_id') or '').strip()
        if not agent_id:
            return {'status': 'error', 'error': '缺少 agent_id，请先调用 agent_roster'}
        goal = str(args.get('goal') or '').strip()
        intent = str(args.get('intent') or '').strip()
        extra = args.get('arguments') if isinstance(args.get('arguments'), dict) else {}
        try:
            result = self.agency.run(
                agent_id, goal=goal, arguments=extra, trigger='assistant',
                confirmed=confirmed, intent=intent,
            )
        except Exception as exc:
            return {'status': 'error', 'error': f'Agent 执行失败：{exc}'}

        status = result.get('status')
        if status in ('ok', 'exists'):
            return {
                'status': 'ok',
                'result': {
                    'agent': result.get('agent'),
                    'summary': result.get('summary'),
                    'output': _truncate(result.get('output') or result.get('data'), 12000),
                    'data': result.get('data'),
                    'run_id': result.get('run_id'),
                    'existing': status == 'exists',
                },
            }
        if status == 'pending_confirmation':
            pending = result.get('pending') or {}
            return {
                'status': 'pending_confirmation',
                'hint': result.get('confirm_hint') or '该操作需要确认',
                'arguments': {
                    'agent_id': agent_id,
                    'goal': goal,
                    'intent': pending.get('intent') or intent,
                    'arguments': pending.get('arguments') or extra,
                },
            }
        return {'status': 'error', 'error': result.get('error') or 'Agent 执行失败'}

    def _call_web(self, entry, args) -> Dict[str, Any]:
        if self.store is None:
            return {'status': 'error', 'error': '搜索源配置未加载'}
        provider = self.store.get_default_web_search_provider(with_key=True)
        if not provider:
            return {'status': 'error', 'error': '尚未配置可用的联网搜索源'}
        from . import websearch
        query = str(args.get('query') or '').strip()
        if not query:
            return {'status': 'error', 'error': '缺少搜索关键词 query'}
        limit = args.get('max_results')
        try:
            limit = int(limit) if limit is not None else int(provider.get('max_results') or 5)
        except (TypeError, ValueError):
            limit = 5
        limit = min(max(limit, 1), 10)
        try:
            result = websearch.search(provider, query, max_results=limit,
                                      timeout=int(provider.get('timeout') or 15))
        except websearch.WebSearchError as exc:
            return {'status': 'error', 'error': f'联网搜索失败：{exc}'}
        return {
            'status': 'ok',
            'result': {
                'query': result['query'],
                'provider': result['provider'],
                'results': result['results'],
                'count': result['count'],
                'fetched_at': result['fetched_at'],
                'notice': result['notice'],
                'text': websearch.compact(result),
            },
        }

    def _call_mcp(self, entry, args) -> Dict[str, Any]:
        if self.store is None:
            return {'status': 'error', 'error': 'MCP 配置未加载'}
        server = self.store.get_mcp_server(entry['server_id'], with_token=True)
        if not server:
            return {'status': 'error', 'error': 'MCP 服务已删除'}
        client = self._mcp_cache.get(server['id'])
        if client is None or client.url != server['url'] or client.token != server.get('token', ''):
            client = MCPClient(server['url'], server.get('token') or '')
            self._mcp_cache[server['id']] = client
        try:
            result = client.call_tool(entry['remote_name'], args)
        except MCPError as exc:
            return {'status': 'error', 'error': f"MCP 调用失败：{exc}"}
        if result.get('is_error'):
            return {'status': 'error', 'error': result.get('text') or 'MCP 工具返回错误'}
        return {
            'status': 'ok',
            'result': result.get('structured') if result.get('structured') is not None else result.get('text'),
        }

    # ------------------------------------------------------------------
    def _first_image_base64(self, attachments: List[Dict[str, Any]]) -> str:
        for item in attachments:
            if item.get('kind') != 'image':
                continue
            path = item.get('path') or ''
            if not path or not os.path.exists(path):
                continue
            try:
                with open(path, 'rb') as handle:
                    return base64.b64encode(handle.read()).decode('ascii')
            except OSError:
                continue
        return ''

    def _audit(self, entry, args, actor, result) -> None:
        if self.audit is None:
            return
        try:
            self.audit(
                actor,
                f"assistant_{entry['source']}_call",
                entry['name'],
                _truncate({'arguments': {k: v for k, v in args.items() if not k.startswith('_')},
                           'status': result.get('status')}, 1500),
                'high' if entry.get('requires_confirmation') else 'low',
            )
        except Exception:
            pass
