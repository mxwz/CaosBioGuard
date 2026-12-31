"""进程内事件总线：业务代码只投递事实，认知循环在独立线程里消费。

``emit_global`` 永不抛异常——任何投递失败都不能影响门禁考勤主流程。
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any, Dict, Optional

from .events import MindEvent, new_event

logger = logging.getLogger('mind.bus')

DEFAULT_BUS_SIZE = 5000


class EventBus:
    """线程安全、有界的进程内事件队列。"""

    def __init__(self, maxsize: int = DEFAULT_BUS_SIZE) -> None:
        self._q: 'queue.Queue[MindEvent]' = queue.Queue(maxsize=max(1, int(maxsize)))
        self._lock = threading.Lock()
        self._dropped = 0

    def publish(self, event: MindEvent) -> bool:
        if not isinstance(event, MindEvent):
            return False
        try:
            self._q.put_nowait(event)
            return True
        except queue.Full:
            with self._lock:
                self._dropped += 1
            logger.warning('认知事件总线已满，丢弃事件 %s', event.event_id)
            return False

    def get(self, timeout: Optional[float] = None) -> Optional[MindEvent]:
        try:
            if timeout is None:
                return self._q.get_nowait()
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def qsize(self) -> int:
        return self._q.qsize()

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped


_GLOBAL_BUS = EventBus()


def get_global_bus() -> EventBus:
    return _GLOBAL_BUS


def emit_global(event_type: str, *, node: str = '', payload: Optional[Dict[str, Any]] = None,
                source: str = 'internal', ts: Optional[float] = None,
                dedupe_key: str = '', causality_id: str = '',
                confidence: float = 1.0,
                snapshot: Optional[Dict[str, Any]] = None) -> bool:
    """向全局总线投递一个事件；无论成功失败都不抛异常。"""
    try:
        event = new_event(
            event_type, payload, node=node, source=source, ts=ts,
            dedupe_key=dedupe_key, causality_id=causality_id,
            confidence=confidence, snapshot=snapshot,
        )
        return _GLOBAL_BUS.publish(event)
    except Exception:  # noqa: BLE001 - 投递失败不能影响主流程
        logger.warning('投递认知事件失败：%s', event_type, exc_info=True)
        return False
