"""端侧终端「浅待机屏保」：低亮全屏覆盖层 + 低频巡检，纯视觉人脸/触摸/鼠标/键盘唤醒。

与深度休眠的区别
----------------
- 浅待机**不释放摄像头、不停止推理线程**（``_suspended`` 保持 False），只把 ``InferenceWorker``
  的实例级限频调到默认 2 fps，并用全屏暗色屏保层盖住识别画面；
- 屏保期间**绝不触发开门或打卡**：识别结果在人脸唤醒那一步只负责退出屏保回到检测界面，
  后续正常帧再按该人员的认证策略（人脸单因子或配置的 MFA 策略）放行；
- 支持 ``mode='off'``（无待机）：永远不进屏保，主画面与推理帧率完全保持原状。
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QEvent, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QWidget

from datetime import datetime


class StandbyStateMachine:
    """浅待机纯逻辑状态机（不依赖 Qt，便于单测与跨线程调用）。"""

    def __init__(self, mode: str = 'light', enter_sec: float = 30.0, fps: float = 2.0,
                 now: float = 0.0) -> None:
        self.active = False
        self.suppressed = True
        self.last_activity = float(now)
        self.configure(mode, enter_sec, fps)

    @staticmethod
    def normalize_mode(mode: Any) -> str:
        return 'off' if str(mode or 'light').strip().lower() in ('off', 'none', '0', 'false', '无待机') else 'light'

    def configure(self, mode: Any = None, enter_sec: Any = None, fps: Any = None) -> None:
        if mode is not None:
            self.mode = self.normalize_mode(mode)
        if enter_sec is not None:
            try:
                self.enter_sec = max(5.0, min(float(enter_sec), 3600.0))
            except Exception:
                self.enter_sec = 30.0
        if fps is not None:
            try:
                self.fps = max(0.5, min(float(fps), 10.0))
            except Exception:
                self.fps = 2.0
        if self.mode == 'off':
            self.active = False

    def touch(self, now: float) -> None:
        self.last_activity = float(now)

    def tick(self, now: float, suppressed: bool = False) -> bool:
        """推进状态机；返回当前是否应显示屏保层。"""
        now = float(now)
        if self.mode != 'light' or suppressed:
            self.active = False
            if suppressed:
                self.last_activity = now
            self.suppressed = bool(suppressed)
            return False
        self.suppressed = False
        if self.active:
            return True
        if (now - self.last_activity) >= self.enter_sec:
            self.active = True
        return self.active

    def wake(self, now: float) -> bool:
        """外部唤醒；返回 True 表示「确实从屏保中醒来」（调用方应消费这次唤醒输入）。"""
        was = self.active
        self.active = False
        self.last_activity = float(now)
        return was


class StandbyOverlay(QWidget):
    """覆盖在识别界面之上的全屏暗色屏保层（子控件，不另开系统窗口）。"""

    wakeRequested = Signal(str)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName('TerminalStandbyOverlay')
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setVisible(False)
        self._timer = QTimer(self)
        self._timer.setInterval(5000)
        self._timer.timeout.connect(self._on_tick)

    def show_overlay(self) -> None:
        self._timer.start()
        self.setVisible(True)
        self.raise_()
        self.update()

    def hide_overlay(self) -> None:
        self._timer.stop()
        self.setVisible(False)

    def _on_tick(self) -> None:
        if self.isVisible():
            self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#05070b'))
        w, h = self.width(), self.height()
        # 极淡的呼吸圆环（静态绘制，不做连续动画，避免屏保本身耗电）
        pen = QPen(QColor('#111a2a'), 2)
        p.setPen(pen)
        r = min(w, h) * 0.34
        p.drawEllipse(QRectF(w / 2 - r, h / 2 - r * 0.92 - 24, r * 2, r * 1.84))

        now = datetime.now()
        f_clock = QFont(self.font())
        f_clock.setPointSize(max(36, int(min(w, h) * 0.075)))
        f_clock.setWeight(QFont.Weight.DemiBold)
        p.setFont(f_clock)
        p.setPen(QColor('#2e3d57'))
        p.drawText(QRectF(0, h * 0.34, w, h * 0.14), Qt.AlignCenter, now.strftime('%H:%M'))

        f_date = QFont(self.font())
        f_date.setPointSize(max(12, int(min(w, h) * 0.020)))
        p.setFont(f_date)
        p.setPen(QColor('#253146'))
        weekdays = ('星期一', '星期二', '星期三', '星期四', '星期五', '星期六', '星期日')
        p.drawText(QRectF(0, h * 0.50, w, 28), Qt.AlignCenter,
                   now.strftime('%Y年%m月%d日 ') + weekdays[now.weekday()])

        f_tip = QFont(self.font())
        f_tip.setPointSize(max(11, int(min(w, h) * 0.018)))
        p.setFont(f_tip)
        p.setPen(QColor('#354562'))
        p.drawText(QRectF(20, h * 0.62, w - 40, 30), Qt.AlignCenter,
                   '待机屏保中 · 靠近人脸自动唤醒 / 触摸屏幕 / 点击鼠标 / 按任意键')
        p.end()

    def event(self, event) -> bool:
        t = event.type()
        if t in (QEvent.Type.MouseButtonPress, QEvent.Type.TouchBegin, QEvent.Type.Wheel):
            self.wakeRequested.emit('触摸/鼠标唤醒')
            event.accept()
            return True
        if t == QEvent.Type.KeyPress:
            self.wakeRequested.emit('按键唤醒')
            event.accept()
            return True
        return super().event(event)
