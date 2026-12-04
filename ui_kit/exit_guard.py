"""强制退出：Ctrl+Q 与长按按钮。

生产端是全屏无边框 + 管理口令的，现场如果口令忘了，不能把设备变砖。
这里给两条**不依赖口令**的退路：

1. ``Ctrl+Q``（Q 大小写均可，CapsLock 不影响）——任何界面下直接结束进程；
2. ``HoldToExitOverlay`` 长按热区——角落一个很小的圆点，**不带任何文字**，
   按住 10 秒才退出（进度环走满），松手即取消。

两条路都走同一个 ``force_quit``：先走窗口的 ``closeEvent`` 收线程/释放摄像头，
再 ``QApplication.quit()``，保证不会留下后台线程占着相机。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from .theme import THEME_MANAGER


def force_quit(window: Optional[QWidget] = None) -> None:
    """强制结束：先尝试正常关窗清理，但绝不让清理把进程挂住。

    现场实测：``closeEvent`` 里逐个 wait/terminate 采集与推理线程时，若推理正卡在
    onnxruntime 里，terminate 会把进程拖死（界面没反应、SSH 也进不来）。这里改成
    “尽力清理 + 硬兜底”：300ms 后请求 quit，1.2s 后无论清理是否完成都 ``os._exit``。
    """
    app = QApplication.instance()

    def _hard_exit() -> None:
        try:
            import os
            os._exit(0)
        except Exception:
            pass

    # 用独立定时器而不是 QTimer：即便 UI 线程正卡在 closeEvent 里，也能到点硬退。
    # 必须先挂上再 close——closeEvent 一旦阻塞，后面的代码根本执行不到。
    try:
        import threading
        t = threading.Timer(1.2, _hard_exit)
        t.daemon = True
        t.start()
    except Exception:
        QTimer.singleShot(1200, _hard_exit)

    if window is not None:
        try:
            window.setProperty('caos_force_quit', True)
            window.close()
        except Exception:
            pass
    if app is not None:
        QTimer.singleShot(300, app.quit)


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

    默认 10 秒；按钮自带进度绘制，现场能看到“还差多少”，不会误以为没反应。
    """

    triggered = Signal()

    def __init__(self, text: str = '', hold_ms: int = 10000,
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
        self.setToolTip(f'按住 {self.hold_ms / 1000:.0f} 秒强制退出应用（无需管理员口令）')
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
        if not self.text():
            self.setText('')
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._holding = True
            self._elapsed = 0.0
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
    """角落里的极小热区：没有任何文字，只有一个小圆点，按住 10 秒才退出。

    给生产端用——不占布局、不写“退出”二字（避免被现场人员当成可点的按钮），
    但位置固定、颜色极淡，维护人员知道在哪；按住时圆点外圈画进度弧。
    """

    triggered = Signal()

    def __init__(self, parent: QWidget, hold_ms: int = 10000,
                 size: int = 26) -> None:
        super().__init__(parent)
        self.hold_ms = max(800, int(hold_ms))
        self._elapsed = 0.0
        self._holding = False
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(f'按住 {self.hold_ms / 1000:.0f} 秒强制退出')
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

    def leaveEvent(self, event):
        if self._holding:
            self._stop()
        super().leaveEvent(event)

    def paintEvent(self, event):
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        ratio = min(1.0, self._elapsed / self.hold_ms) if self._holding else 0.0
        # 静止时只留一个几乎看不出来的小点；按住才逐渐亮起
        base = 60 if not theme.dark else 64
        alpha = int(base + 60 * ratio)
        dot = QRectF(self.rect()).adjusted(9, 9, -9, -9)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.text_faint if not theme.dark else '#ffffff'))
        p.setOpacity(alpha / 255.0)
        p.drawEllipse(dot)
        p.setOpacity(1.0)
        ring = QRectF(self.rect()).adjusted(4.5, 4.5, -4.5, -4.5)
        if ratio <= 0:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(theme.text_faint if not theme.dark else '#ffffff'), 1))
            p.setOpacity(0.16)
            p.drawEllipse(ring)
            p.setOpacity(1.0)
        else:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(theme.warning), 2, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(ring, 90 * 16, int(-360 * 16 * ratio))
        p.end()
