"""工具运行上下文：让工具在执行期间主动报进度，而不是只能等外层心跳。

工具通常拿不到 ``ToolRunner`` 实例；这里用 ``contextvars`` 保存当前调用的
遥测句柄，工具代码只需::

    from agent_tools.tool_runtime import report_progress
    report_progress('已处理 30%', progress=30)

没有绑定调用时是空操作，单元测试或独立调用不会报错。
"""
from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any, Optional, Tuple

_CURRENT: ContextVar[Optional[Tuple[Any, str]]] = ContextVar('caos_tool_call', default=None)


def bind(telemetry: Any, call_id: str) -> Token:
    return _CURRENT.set((telemetry, call_id) if telemetry is not None and call_id else None)


def reset(token: Token) -> None:
    try:
        _CURRENT.reset(token)
    except (ValueError, LookupError):
        pass


def report_progress(message: str, progress: int = 0, level: str = 'info') -> None:
    current = _CURRENT.get()
    if not current:
        return
    telemetry, call_id = current
    try:
        telemetry.event(call_id, message, level=level, progress=progress)
    except Exception:
        # 进度日志失败不能影响工具本身
        pass