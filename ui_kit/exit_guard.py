"""强制退出：Ctrl+Q 与长按按钮。

生产端是全屏无边框 + 管理口令的，现场如果口令忘了，不能把设备变砖。
这里给两条**不依赖口令**的退路：

1. ``Ctrl+Q``（Q 大小写均可，CapsLock 不影响）——任何界面下直接结束进程；
2. ``HoldToExit`` 长按按钮——按住 3 秒，进度条走满才退出，避免误触。

两条路都走同一个 ``force_quit``：先走窗口的 ``closeEvent`` 收线程/释放摄像头，
再 ``QApplication.quit()``，保证不会留下后台线程占着相机。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from .theme import THEME_MANAGER


def force_quit(window: Optional[QWidget] = None) -> None:
    """强制结束：优先正常关窗做清理，随后一定 quit，避免线程把进程挂住。"""
    app = QApplication.instance()
    if window is not None:
        try:
            window.setProperty('caos_force_quit', True)
            window.close()
        except Exception:
            pass
    if app is not None:
        # 给 closeEvent 里的 stop/wait 留一点时间，再硬收尾
        QTimer.singleShot(300, app.quit)
        QTimer.singleShot(1500, lambda: (app.exit(0) if app else None))


def install_exit_shortcut(window: QWidget) -> QShortcut:
    """绑定 Ctrl+Q。

    Qt 的 ``QKeySequence('Ctrl+Q')`` 只匹配不带 Shift 的组合；为了让
    “Q 大小写无所谓”真正成立，这里同时注册 Ctrl+Shift+Q，并在 keyPressEvent
    兜底判断（CapsLock 打开时物理按键仍是 Q）。
    """
    shortcut = QShortcut(QKeySequence('Ctrl+Q'), window)
    shortcut.setContext(Qt.ApplicationShortcut)
    shortcut.activated.connect(lambda: force_quit(window))

    shifted = QShortcut(QKeySequence('Ctrl+Shift+Q'), window)
    shifted.setContext(Qt.ApplicationShortcut)
    shifted.activated.connect(lambda: force_quit(window))
    window._caos_exit_shortcuts = (shortcut, shifted)  # 防止被 GC
    return shortcut


def handle_exit_key(event) -> bool:
    """兜底：窗口 keyPressEvent 里调用，CapsLock/输入法异常时也能退出。"""
    try:
        if event.modifiers() & Qt.ControlModifier and event.key() == Qt.Key_Q:
            force_quit(QApplication.activeWindow())
            return True
    except Exception:
        pass
    return False


class HoldToExit(QPushButton):
    """长按退出按钮：按住 ``hold_ms`` 毫秒才触发，松手/移出即取消。

    默认 3 秒；按钮自带进度绘制，现场能看到“还差多少”，不会误以为没反应。
    """

    triggered = Signal()

    def __init__(self, text: str = '长按退出', hold_ms: int = 3000,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.hold_ms = max(800, int(hold_ms))
        self._elapsed = 0.0
        self._holding = False
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)
        self.setCursor(Qt.PointingHandCursor)
        self.setProperty('class', 'ghost')
        self.setToolTip(f'按住 {self.hold_ms / 1000:.1f} 秒强制退出应用（无需管理员口令）')
        self.setMinimumHeight(36)

    # ------------------------------------------------------------------
    def _tick(self) -> None:
        self._elapsed += self._timer.interval()
        self.update()
        if self._elapsed >= self.hold_ms:
            self._reset()
            self.triggered.emit()

    def _reset(self) -> None:
        self._timer.stop()
        self._holding = False
        self._elapsed = 0.0
        self.setText('长按退出')
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._holding = True
            self._elapsed = 0.0
            self.setText('继续按住…')
            self._timer.start()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self._holding:
            self._reset()
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        if self._holding:
            self._reset()
        super().leaveEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self._holding:
            return
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        ratio = min(1.0, self._elapsed / self.hold_ms)
        bar = QRectF(4, self.height() - 5, (self.width() - 8) * ratio, 3)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.warning))
        p.drawRoundedRect(bar, 1.5, 1.5)
        p.end()


class HoldToExitOverlay(QWidget):
    """无边框热区：浮在角落，半透明，按住同样时长触发退出。

    给布局很满的生产端用——不占状态栏位置，又能被现场找到。
    """

    triggered = Signal()

    def __init__(self, parent: QWidget, hold_ms: int = 3000,
                 size: int = 56) -> None:
        super().__init__(parent)
        self.hold_ms = max(800, int(hold_ms))
        self._elapsed = 0.0
        self._holding = False
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip('按住 3 秒强制退出')
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)

    def _tick(self) -> None:
        self._elapsed += self._timer.interval()
        self.update()
        if self._elapsed >= self.hold_ms:
            self._stop()
            self.triggered.emit()

    def _stop(self) -> None:
        self._timer.stop()
        self._holding = False
        self._elapsed = 0.0
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._holding = True
            self._elapsed = 0.0
            self._timer.start()
            self.update()

    def mouseReleaseEvent(self, event):
        self._stop()

    def paintEvent(self, event):
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(6, 6, self.width() - 12, self.height() - 12)
        p.setBrush(QColor(0, 0, 0, 60))
        p.setPen(QPen(QColor(255, 255, 255, 40), 1))
        p.drawEllipse(rect)
        ratio = min(1.0, self._elapsed / self.hold_ms) if self._holding else 0.0
        if ratio > 0:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(theme.warning), 3, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(rect.adjusted(2, 2, -2, -2), 90 * 16, int(-360 * 16 * ratio))
        p.setPen(QColor(255, 255, 255, 150))
        f = QFont()
        f.setPointSizeF(7.5)
        p.setFont(f)
        p.drawText(rect, Qt.AlignCenter, '退出')
        p.end()
