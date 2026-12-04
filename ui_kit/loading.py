"""启动加载层：在引擎/摄像头就绪前顶在最上层，避免用户看到半成品界面。

为什么单独一层而不是 QSplashScreen：
- QSplashScreen 是独立窗口，全屏切换/多屏部署时会闪一下，焦点也容易丢；
- 这里做成主窗口的子控件层，跟着窗口尺寸走，主题切换、缩放都天然一致；
- 只画品牌 + 旋转指示器 + 一行状态文案，不做进度百分比（模型加载无可靠进度，
  假进度反而误导现场）。
"""

from __future__ import annotations

import math
from typing import Optional

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .theme import THEME_MANAGER
from .widgets import BusyIndicator


def _c(value: str, alpha: int = 255) -> QColor:
    color = QColor(value)
    color.setAlpha(alpha)
    return color


class LoadingScreen(QWidget):
    """全屏加载层：``set_status()`` 更新文案，``finish()`` 淡出销毁。

    用法：构造后 ``show()``，收到首帧或超时后 ``finish()``；中途可以多次
    ``set_status('正在加载人脸引擎…')`` 让等待变得可解释。
    """

    FADE_MS = 260

    def __init__(self, parent: Optional[QWidget] = None,
                 title: str = 'CAOS BIOGUARD',
                 subtitle: str = 'MULTIMODAL ACCESS TERMINAL · 多模态门禁终端') -> None:
        super().__init__(parent)
        self._title = title
        self._subtitle = subtitle
        self._status = '正在启动…'
        self._phase = 0.0
        self.setAttribute(Qt.WA_StyledBackground, False)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.NoFocus)

        self._busy = BusyIndicator(self, size=44)
        self._busy.start()

        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        self._fade_timer = QTimer(self)
        self._fade_timer.setInterval(30)
        self._fade_timer.timeout.connect(self._fade_step)
        self._opacity = 1.0

    # ------------------------------------------------------------------
    def set_status(self, text: str) -> None:
        text = (text or '').strip()
        if text and text != self._status:
            self._status = text
            self.update()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.035) % 1.0
        self.update()

    def _fade_step(self) -> None:
        self._opacity = max(0.0, self._opacity - 0.12)
        self.update()
        if self._opacity <= 0.0:
            self._fade_timer.stop()
            self.hide()
            self.deleteLater()

    def finish(self) -> None:
        """淡出并移除；重复调用安全。"""
        if self._fade_timer.isActive():
            return
        self._busy.stop()
        self._timer.stop()
        self._fade_timer.start()

    # ------------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect())

        gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
        gradient.setColorAt(0.0, _c(theme.bg))
        gradient.setColorAt(0.55, _c(theme.bg_alt))
        gradient.setColorAt(1.0, _c(theme.bg))
        p.fillRect(rect, gradient)
        p.setOpacity(self._opacity)

        # 中心品牌
        cx = rect.center().x()
        cy = rect.center().y()
        p.setPen(_c(theme.text))
        brand_font = QFont()
        brand_font.setPointSize(28)
        brand_font.setWeight(QFont.Weight.Bold)
        brand_font.setLetterSpacing(QFont.AbsoluteSpacing, 1.6)
        p.setFont(brand_font)
        p.drawText(QRectF(0, cy - 100, rect.width(), 44), Qt.AlignHCenter | Qt.AlignVCenter,
                   self._title)
        p.setPen(_c(theme.text_faint))
        small_font = QFont()
        small_font.setPointSize(10)
        p.setFont(small_font)
        p.drawText(QRectF(0, cy - 56, rect.width(), 22), Qt.AlignHCenter | Qt.AlignVCenter,
                   self._subtitle)

        # 旋转指示器
        self._busy.move(int(cx - self._busy.width() / 2), int(cy - self._busy.height() / 2))

        # 状态文案
        p.setPen(_c(theme.text_muted, 230))
        status_font = QFont()
        status_font.setPointSize(11)
        p.setFont(status_font)
        p.drawText(QRectF(0, cy + 44, rect.width(), 24), Qt.AlignHCenter | Qt.AlignVCenter,
                   self._status)

        # 底部不确定进度条：一段光带左右循环，表示“还在动”
        bar_w = min(320, int(rect.width() * 0.36))
        bar_x = cx - bar_w / 2
        bar_y = cy + 82
        p.setPen(Qt.NoPen)
        p.setBrush(_c(theme.border_soft))
        p.drawRoundedRect(QRectF(bar_x, bar_y, bar_w, 3), 1.5, 1.5)
        head = bar_w * 0.34
        travel = (bar_w - head) * (0.5 - 0.5 * math.cos(self._phase * 2 * math.pi))
        p.setBrush(_c(theme.accent, 220))
        p.drawRoundedRect(QRectF(bar_x + travel, bar_y, head, 3), 1.5, 1.5)

        p.setOpacity(1.0)
        p.end()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._busy.move(int(self.width() / 2 - self._busy.width() / 2),
                        int(self.height() / 2 - self._busy.height() / 2))
