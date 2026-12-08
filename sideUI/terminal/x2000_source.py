"""把 X2000 模组包装成终端的「无视频帧识别源」。

为什么单独一层
--------------
X2000 的人脸/掌静脉采集和 1:N 比对都在模组内部完成，主机只拿到
``device.face_state`` 与 ``verify.result``。终端的 ``CameraWorker`` +
``InferenceWorker`` 依赖 BGR 帧，这里不能用；改为常驻 QThread 反复发起
``MID_VERIFY``，把状态和结果翻译成终端已有的 ``FaceResult``。

线程边界
--------
- 串口读写全部在 QThread 内，UI 线程只收 Qt 信号；
- 识别结果仍交给 ``TerminalWindow._on_result``，考勤、事件入库、开门、
  冷却与统计逻辑完全复用，不在 UI 层复制一套。
"""

from __future__ import annotations

import threading
from typing import Optional

from PySide6.QtCore import QThread, Signal

from sideUI.kiosk.workers import FaceResult
from x2000.config import X2000Settings
from x2000.events import (
    EVENT_CONNECTED,
    EVENT_DISCONNECTED,
    EVENT_ERROR,
    EVENT_FACE_STATE,
    EVENT_READY,
    X2000Event,
)
from x2000.service import X2000Service
from x2000.ui_bridge import (
    IDLE_GUIDE,
    face_guide,
    payload_from_outcome,
    should_report,
)


class X2000SourceWorker(QThread):
    """常驻识别线程：连模组 → 反复 VERIFY → 发引导/结果。"""

    # 引导文案、语气（ok/warn/idle）
    guideChanged = Signal(str, str)
    # 设备状态、是否在线
    statusChanged = Signal(str, bool)
    # 标准化识别结果（sideUI.kiosk.workers.FaceResult）
    resultReady = Signal(object)

    def __init__(self, config, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.settings = X2000Settings.from_config(config)
        self.cooldown = max(0.5, float(config.get_float('Kiosk', 'cooldown', 3.0)))
        self._stop = threading.Event()
        self.service: Optional[X2000Service] = None

    # ------------------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()
        service, self.service = self.service, None
        if service is not None:
            try:
                service.stop()
            except Exception:
                pass

    # ------------------------------------------------------------------
    def run(self) -> None:  # noqa: D401 - QThread 入口
        if not self.settings.enabled:
            # 显式选了 x2000 识别源就以它为准，但把配置状态说清楚，方便排查
            print('[x2000] [X2000] enabled=false，但 [Terminal] recognize_source=x2000，仍按模组模式启动',
                  flush=True)
        while not self._stop.is_set():
            try:
                if self.service is None:
                    service = X2000Service(self.settings, hardware=None)
                    service.add_listener(self._on_event)
                    self.service = service
                self.statusChanged.emit('正在连接 X2000 模组…', False)
                self.service.start(wait_ready=True, timeout=self.settings.ready_timeout)
                self.statusChanged.emit(
                    f'X2000 模组在线 · {self.settings.port or "自动端口"}', True)
                self.guideChanged.emit(IDLE_GUIDE, 'idle')
                self._serve()
            except Exception as exc:  # 串口/协议/掉线统一兜底
                self.statusChanged.emit(f'X2000 不可用：{exc}', False)
                print(f'[x2000] 识别源异常：{exc}', flush=True)
                service, self.service = self.service, None
                if service is not None:
                    try:
                        service.stop()
                    except Exception:
                        pass
            if self._stop.is_set():
                break
            self._stop.wait(max(1.0, float(self.settings.reconnect_interval)))

    def _serve(self) -> None:
        service = self.service
        if service is None:
            return
        while not self._stop.is_set() and service.connected:
            outcome = service.authenticate()
            if self._stop.is_set():
                return
            reported = should_report(outcome)
            if reported:
                payload = payload_from_outcome(outcome)
                self.resultReady.emit(self._to_face_result(payload, outcome))
            else:
                # 没人脸的超时只回到等待引导，不要每 10 秒弹一次失败横幅
                self.guideChanged.emit(IDLE_GUIDE, 'idle')
            self._stop.wait(self.cooldown if reported else 0.35)
        if not self._stop.is_set():
            self.statusChanged.emit('X2000 已断开 · 自动重连中', False)

    @staticmethod
    def _to_face_result(payload, outcome) -> FaceResult:
        result = FaceResult(
            bbox=None,
            name=payload.name,
            score=float(payload.score),
            liveness=float(payload.liveness),
            passed=bool(payload.passed),
            reason=payload.reason,
            faces=1,
            latency_ms=float(payload.latency_ms),
            seq=-1,
        )
        result.modality = payload.modality
        result.x2000 = {
            'user_id': payload.user_id,
            'admin': payload.admin,
            'result': int(outcome.result),
            'unlock_status': int(outcome.unlock_status),
        }
        return result

    # ------------------------------------------------------------------
    def _on_event(self, event: X2000Event) -> None:
        if event.kind == EVENT_FACE_STATE:
            text, tone = face_guide(event.data)
            self.guideChanged.emit(text, tone)
        elif event.kind in (EVENT_READY, EVENT_CONNECTED):
            self.statusChanged.emit(
                f'X2000 模组在线 · {self.settings.port or "自动端口"}', True)
        elif event.kind == EVENT_DISCONNECTED:
            self.statusChanged.emit('X2000 已断开 · 自动重连中', False)
        elif event.kind == EVENT_ERROR:
            message = event.data.get('error') or event.data.get('message') or '模组错误'
            self.statusChanged.emit(f'X2000 错误：{message}', False)


__all__ = ['X2000SourceWorker']
