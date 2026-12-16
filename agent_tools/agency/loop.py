"""子 Agent 的多轮工具循环。

与 AI 助手的流式对话循环不同，这里面向后台/定时任务：不推送逐字增量，
只返回一次完整结果。每一轮模型可以：

1. 直接给出文字答案，循环结束；
2. 请求调用一个或多个工具，工具结果回填后再进入下一轮；
3. 请求写操作时停下，返回 ``pending_confirmation``，等调用方确认。

工具范围由 Agent 的 ``capabilities`` 决定，循环本身不暴露名册、派单等
Agent 编排工具，避免子 Agent 互相递归派单。
"""
from __future__ import annotations

import inspect
import json
import time
from typing import Any, Dict, List, Optional

from agent_tools.assistant.providers import ProviderClient, ProviderError, citations_markdown
from agent_tools.runtime import SPECS as RUNTIME_SPECS

DEFAULT_MAX_ROUNDS = RUNTIME_SPECS['loop_max_rounds']['default']
DEFAULT_MAX_TOOL_CALLS = RUNTIME_SPECS['loop_max_tool_calls']['default']
DEFAULT_TIMEOUT_SECONDS = RUNTIME_SPECS['loop_timeout_seconds']['default']
TOOL_RESULT_LIMIT = RUNTIME_SPECS['tool_result_chars']['default']
TOOL_COMPACT_LIMIT = RUNTIME_SPECS['tool_compact_chars']['default']
TRACE_LIMIT = RUNTIME_SPECS['trace_chars']['default']
MAX_CONTEXT_CHARS = RUNTIME_SPECS['context_max_chars']['default']


def _parse_args(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _tool_content(result: Dict[str, Any], limit: int = TOOL_RESULT_LIMIT) -> str:
    status = result.get('status')
    if status == 'ok':
        payload = {'ok': True, 'data': result.get('result')}
    elif status == 'pending_confirmation':
        payload = {
            'ok': False,
            'pending_confirmation': True,
            'hint': result.get('hint') or '需要用户确认',
        }
    else:
        payload = {'ok': False, 'error': result.get('error') or '执行失败'}
    text = json.dumps(payload, ensure_ascii=False, default=str)
    limit = max(100, int(limit or TOOL_RESULT_LIMIT))
    if len(text) > limit:
        text = text[:limit] + '\n…（结果过长，已截断）'
    return text


class AgentLoop:
    """带轮数、工具次数与超时上限的 ReAct 式循环。"""

    def __init__(self, runner: Any, provider: Dict[str, Any], *,
                 max_rounds: int = DEFAULT_MAX_ROUNDS,
                 max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
                 timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
                 wait_max_seconds: int = RUNTIME_SPECS['tool_wait_max_seconds']['default'],
                 max_context_chars: int = MAX_CONTEXT_CHARS,
                 tool_result_chars: int = TOOL_RESULT_LIMIT,
                 tool_compact_chars: int = TOOL_COMPACT_LIMIT,
                 trace_chars: int = TRACE_LIMIT,
                 client: Any = None,
                 cancel_event: Any = None,
                 on_open: Any = None):
        self.runner = runner
        self.cancel_event = cancel_event
        self.on_open = on_open
        self.provider = dict(provider or {})
        self.max_rounds = max(1, int(max_rounds or DEFAULT_MAX_ROUNDS))
        self.max_tool_calls = max(1, int(max_tool_calls or DEFAULT_MAX_TOOL_CALLS))
        self.wait_max_seconds = max(1, int(wait_max_seconds or 60))
        # 硬约束：无人值守超时必须比单次工具等待更长，避免 wait_for 正常等待被当成卡死。
        self.timeout_seconds = max(
            int(timeout_seconds or DEFAULT_TIMEOUT_SECONDS), self.wait_max_seconds + 1,
        )
        self.max_context_chars = max(1000, int(max_context_chars or MAX_CONTEXT_CHARS))
        self.tool_result_chars = max(100, int(tool_result_chars or TOOL_RESULT_LIMIT))
        self.tool_compact_chars = max(50, int(tool_compact_chars or TOOL_COMPACT_LIMIT))
        self.trace_chars = max(50, int(trace_chars or TRACE_LIMIT))
        self.telemetry = getattr(runner, 'telemetry', None)
        if client is not None:
            self.client = client
        else:
            self.client = ProviderClient(
                self.provider,
                timeout=(8, max(15, self.timeout_seconds)),
            )

    def run(self, system_prompt: str, goal: str, allowed_tools: List[str],
            confirmed: bool = False, actor: str = 'agency',
            run_id: str = '', agent_id: str = '') -> Dict[str, Any]:
        started = time.monotonic()
        deadline = started + self.timeout_seconds
        configured_tools = [str(name) for name in allowed_tools if str(name).strip()]
        if not configured_tools:
            return {
                'status': 'error',
                'error': '该 Agent 没有可调用的工具，请先配置能力边界',
                'rounds': 0, 'tool_calls': 0,
            }
        runtime_tools = ['wait_for']
        if self.telemetry is not None:
            runtime_tools.append('tool_logs')
        allowed_set = set(configured_tools) | set(runtime_tools)
        specs = self.runner.specs(sorted(allowed_set))
        if not specs:
            return {
                'status': 'error',
                'error': '该 Agent 没有可调用的工具，请先配置能力边界',
                'rounds': 0, 'tool_calls': 0,
            }

        messages: List[Dict[str, Any]] = [{'role': 'user', 'content': goal}]
        system_prompt = (
            f"{system_prompt.rstrip()}\n\n"
            "运行时硬边界（由代码强制执行，不能靠自行判断绕过）：\n"
            f"- 最多 {self.max_rounds} 轮思考、{self.max_tool_calls} 次工具调用；\n"
            f"- 连续无进展超过 {self.timeout_seconds} 秒会结束本轮；\n"
            f"- wait_for 单次最长 {self.wait_max_seconds} 秒，等待不计为卡死；\n"
            "- 长任务优先用 wait_for 等待、用 tool_logs 查看心跳和进度；不要用 sleep 假装执行。"
        )
        texts: List[str] = []
        trace: List[str] = []
        total_calls = 0
        rounds_used = 0

        for round_no in range(1, self.max_rounds + 1):
            if self._cancelled():
                return self._cancelled_result(texts, trace, rounds_used, total_calls)
            if time.monotonic() >= deadline:
                return self._finish(
                    texts, trace, rounds_used, total_calls,
                    note=f'已连续 {self.timeout_seconds} 秒没有进展，先给出当前结果；可用 wait_for 继续等待。',
                )
            rounds_used = round_no
            round_text: List[str] = []
            calls: List[Dict[str, Any]] = []
            round_usage: Dict[str, Any] = {}
            round_citations: List[Dict[str, str]] = []
            self._compact(messages)
            stream = self._open_stream(system_prompt, messages, specs)
            try:
                for event in stream:
                    if self._cancelled():
                        break
                    kind = event.get('type')
                    if kind == 'text':
                        round_text.append(event.get('text') or '')
                        # 模型还在输出，说明任务仍在推进；重置“无进展”计时。
                        deadline = max(deadline, time.monotonic() + self.timeout_seconds)
                    elif kind == 'tool_calls':
                        calls = event.get('calls') or []
                    elif kind == 'citations':
                        round_citations = event.get('citations') or []
                    elif kind == 'usage':
                        round_usage = event.get('usage') or {}
            except ProviderError as exc:
                if self._cancelled():
                    return self._cancelled_result(
                        texts, trace, rounds_used, total_calls, round_text,
                    )
                return self._error(str(exc), texts, trace, rounds_used, total_calls, exc.detail)
            except Exception as exc:  # 网络/解析异常兜底
                if self._cancelled():
                    return self._cancelled_result(
                        texts, trace, rounds_used, total_calls, round_text,
                    )
                return self._error(f'调用模型时出错：{exc}', texts, trace, rounds_used, total_calls)
            finally:
                try:
                    stream.close()
                except Exception:
                    pass
            if self._cancelled():
                return self._cancelled_result(
                    texts, trace, rounds_used, total_calls, round_text,
                )

            self._record_usage(round_usage, run_id, agent_id)
            if round_text:
                texts.append(''.join(round_text).strip())
            if round_citations:
                source_text = citations_markdown(round_citations)
                if source_text:
                    texts.append(source_text)

            if not calls:
                return self._finish(texts, trace, rounds_used, total_calls)

            messages.append({
                'role': 'assistant',
                'content': ''.join(round_text).strip(),
                'tool_calls': calls,
            })

            for call in calls:
                if self._cancelled():
                    return self._cancelled_result(texts, trace, rounds_used, total_calls)
                if time.monotonic() >= deadline:
                    return self._finish(
                        texts, trace, rounds_used, total_calls,
                        note=f'已连续 {self.timeout_seconds} 秒没有进展，先给出当前结果；可用 wait_for 继续等待。',
                    )
                if total_calls >= self.max_tool_calls:
                    return self._finish(
                        texts, trace, rounds_used, total_calls,
                        note=f'本轮已达到 {self.max_tool_calls} 次工具调用上限，先给出当前结果。',
                    )

                name = str(call.get('name') or '')
                arguments = _parse_args(call.get('arguments'))
                entry = self.runner.entry(name)
                if entry is None or name not in allowed_set:
                    result = {'status': 'error', 'error': f'未知或未授权的工具：{name}'}
                elif entry.get('requires_confirmation') and not confirmed:
                    return self._pending(
                        name, arguments, texts, trace, rounds_used, total_calls,
                        hint='该操作会修改系统数据，确认后才会执行。',
                    )
                else:
                    result = self._call_runner(name, arguments, confirmed, actor, run_id, agent_id)
                    # 工具正常返回即视为“有进展”：长命令跑完后仍给模型留出总结时间，
                    # 不再拿工具开始前的绝对 deadline 把总结截断。
                    deadline = max(deadline, time.monotonic() + self.timeout_seconds)

                if result.get('status') == 'pending_confirmation':
                    return self._pending(
                        name, arguments, texts, trace, rounds_used, total_calls,
                        hint=result.get('hint') or '该操作需要用户确认',
                    )

                total_calls += 1
                status = result.get('status') or 'error'
                trace.append(f'第 {round_no} 轮 · {name} · {status}')
                messages.append({
                    'role': 'tool',
                    'tool_call_id': call.get('id') or '',
                    'name': name,
                    'content': _tool_content(result, self.tool_result_chars),
                })

        if self._cancelled():
            return self._cancelled_result(texts, trace, rounds_used, total_calls)
        return self._finish(
            texts, trace, rounds_used, total_calls,
            note=f'已达到 {self.max_rounds} 轮思考上限，先给出当前结果；需要继续可以再追问。',
        )

    # ------------------------------------------------------------------
    # 结果拼装
    # ------------------------------------------------------------------
    def _cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _open_stream(self, system_prompt: str, messages: List[Dict[str, Any]],
                     specs: List[Dict[str, Any]]) -> Any:
        kwargs: Dict[str, Any] = {}
        try:
            params = inspect.signature(self.client.stream_chat).parameters
            if 'cancel_event' in params:
                kwargs['cancel_event'] = self.cancel_event
            if 'on_open' in params:
                kwargs['on_open'] = self.on_open
        except (TypeError, ValueError):
            kwargs = {}
        return self.client.stream_chat(system_prompt, messages, specs, **kwargs)

    def _cancelled_result(self, texts: List[str], trace: List[str], rounds: int, calls: int,
                          round_text: Optional[List[str]] = None) -> Dict[str, Any]:
        parts = list(texts)
        if round_text:
            piece = ''.join(round_text).strip()
            if piece:
                parts.append(piece)
        content = '\n\n'.join([text for text in parts if text]).strip()
        if not content:
            content = '（任务已被手动停止，尚未生成内容。）'
        content = self._with_trace(content, trace)
        return {
            'status': 'cancelled',
            'summary': '已手动停止',
            'output': content,
            'data': {'rounds': rounds, 'tool_calls': calls, 'trace': trace, 'cancelled': True},
        }
    def _call_runner(self, name: str, arguments: Dict[str, Any], confirmed: bool,
                     actor: str, run_id: str, agent_id: str) -> Dict[str, Any]:
        extras = {'source': 'agent', 'run_id': run_id, 'agent_id': agent_id}
        try:
            params = inspect.signature(self.runner.call).parameters
            has_var_kw = any(
                item.kind == inspect.Parameter.VAR_KEYWORD for item in params.values()
            )
            if not has_var_kw:
                extras = {key: value for key, value in extras.items() if key in params}
        except (TypeError, ValueError):
            extras = {}
        return self.runner.call(
            name, arguments, confirmed=confirmed, actor=actor, **extras,
        )

    def _record_usage(self, usage: Any, run_id: str, agent_id: str) -> None:
        if self.telemetry is None or not usage:
            return
        try:
            self.telemetry.record_usage(
                source='agent', provider_id=self.provider.get('id') or '',
                provider_name=self.provider.get('name') or '',
                model=self.provider.get('model') or '', usage=usage,
                run_id=run_id, agent_id=agent_id,
            )
        except Exception:
            pass

    def _compact(self, messages: List[Dict[str, Any]]) -> None:
        """控制回填上下文体积，避免多轮工具结果撑爆模型窗口。"""
        def total() -> int:
            return sum(len(str(item.get('content') or '')) for item in messages)

        if total() <= self.max_context_chars:
            return
        for item in messages:
            if item.get('role') == 'tool' and len(str(item.get('content') or '')) > self.tool_compact_chars:
                item['content'] = str(item['content'])[:self.tool_compact_chars] + '\n…（已压缩）'
        if total() <= self.max_context_chars:
            return
        # 仍然超限时，从最旧的 assistant+tool 组开始丢弃，保留首条用户消息和最近一组
        while total() > self.max_context_chars and len(messages) > 3:
            index = next((
                i for i, item in enumerate(messages)
                if i > 0 and item.get('role') == 'assistant' and item.get('tool_calls')
            ), None)
            if index is None:
                break
            following = 0
            while index + 1 + following < len(messages) and messages[index + 1 + following].get('role') == 'tool':
                following += 1
            if index + 1 + following >= len(messages):
                break
            del messages[index:index + 1 + following]

    def _finish(self, texts: List[str], trace: List[str], rounds: int, calls: int,
                note: str = '') -> Dict[str, Any]:
        content = '\n\n'.join([text for text in texts if text]).strip()
        if not content:
            content = '（模型没有补充文字说明，已执行完成，可以继续追问。）'
        if note:
            content = f'{content}\n\n{note}'.strip()
        content = self._with_trace(content, trace)
        return {
            'status': 'ok',
            'output': content,
            'summary': f'完成，{rounds} 轮思考 / {calls} 次工具调用',
            'data': {'rounds': rounds, 'tool_calls': calls, 'trace': trace},
        }

    def _pending(self, name: str, arguments: Dict[str, Any], texts: List[str],
                 trace: List[str], rounds: int, calls: int, hint: str) -> Dict[str, Any]:
        content = '\n\n'.join([text for text in texts if text]).strip()
        content = self._with_trace(content, trace)
        return {
            'status': 'pending_confirmation',
            'summary': hint,
            'confirm_hint': hint,
            'output': content,
            'pending': {
                'intent': name,
                'tool': name,
                'arguments': arguments,
            },
            'data': {'rounds': rounds, 'tool_calls': calls, 'trace': trace,
                     'pending_tool': name},
        }

    def _error(self, message: str, texts: List[str], trace: List[str],
               rounds: int, calls: int, detail: str = '') -> Dict[str, Any]:
        content = '\n\n'.join([text for text in texts if text]).strip()
        content = self._with_trace(content, trace)
        result = {
            'status': 'error',
            'error': message,
            'output': content,
            'data': {'rounds': rounds, 'tool_calls': calls, 'trace': trace},
        }
        if detail:
            result['detail'] = detail
        return result

    def _with_trace(self, content: str, trace: List[str]) -> str:
        if not trace:
            return content
        lines = '\n'.join(f'- {item}' for item in trace)
        if len(lines) > self.trace_chars:
            lines = lines[:self.trace_chars] + '\n- …（轨迹已截断）'
        block = f'**执行轨迹**\n{lines}'
        return f'{content}\n\n{block}'.strip() if content else block