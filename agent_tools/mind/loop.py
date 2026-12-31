"""常驻认知循环：唯一一个不结束的循环。

- 有事：从事件总线取事件 → ``service.observe()``（打分、路由、审议、入账）；
- 没事：按时间节拍调用 ``service.tick_idle()``（设备探针、慢循环复盘）。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

logger = logging.getLogger('mind.loop')


class MindLoop:
    """后台守护线程；由 ``MindService.start()`` 创建与停止。"""

    def __init__(self, service: Any, *, poll_interval: float = 0.25,
                 idle_tick: float = 2.0) -> None:
        self.service = service
        self.poll_interval = max(0.05, float(poll_interval))
        self.idle_tick = max(0.1, float(idle_tick))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name='caos-mind-loop', daemon=True)
        self._thread.start()
        self.service.loop_running = True

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        self.service.loop_running = False

    @property
    def alive(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    # ------------------------------------------------------------------
    def _run(self) -> None:
        last_idle = 0.0
        while not self._stop.is_set():
            event = None
            try:
                event = self.service.bus.get(timeout=self.poll_interval)
            except Exception:  # noqa: BLE001
                logger.warning('读取认知事件总线失败', exc_info=True)
            if event is not None:
                try:
                    self.service.observe(event)
                except Exception:  # noqa: BLE001 - 单条事件失败不能拖垮循环
                    logger.warning('处理认知事件失败：%s', getattr(event, 'event_id', '?'), exc_info=True)
            now = time.time()
            if now - last_idle >= self.idle_tick:
                last_idle = now
                try:
                    self.service.tick_idle(now)
                except Exception:  # noqa: BLE001
                    logger.warning('认知慢循环执行失败', exc_info=True)
