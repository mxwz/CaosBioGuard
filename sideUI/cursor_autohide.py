"""鼠标静止时隐藏光标，鼠标移动/点击后恢复。

Qt 的 ``setOverrideCursor(Qt.BlankCursor)`` 会压在所有控件自己的 cursor
之上，所以按钮的 PointingHandCursor 也会一起隐藏；恢复时只弹出我们压入的
BlankCursor，避免误弹别的模块设置的等待光标。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QEvent, QObject, QTimer, Qt
from PySide6.QtWidgets import QApplication


class CursorAutoHide(QObject):
    def __init__(self, app: QApplication, timeout_ms: int = 5000,
                 parent: Optional[QObject] = None) -> None:
        super().__init__(parent or app)
        self._app = app
        self._timeout_ms = max(0, int(timeout_ms))
        self._hidden = False
        self._timer: QTimer | None = None

        app.aboutToQuit.connect(self.stop)
        if self._timeout_ms <= 0:
            return

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(self._timeout_ms)
        self._timer.timeout.connect(self._hide)
        app.installEventFilter(self)
        self._timer.start()

    @property
    def hidden(self) -> bool:
        return self._hidden

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() in (
            QEvent.MouseMove,
            QEvent.MouseButtonPress,
            QEvent.MouseButtonRelease,
            QEvent.Wheel,
            QEvent.Enter,
        ):
            self.restore()
            if self._timer is not None:
                self._timer.start()
        return False

    def _hide(self) -> None:
        if self._hidden:
            return
        QApplication.setOverrideCursor(Qt.BlankCursor)
        self._hidden = True

    def restore(self) -> None:
        if not self._hidden:
            return
        current = QApplication.overrideCursor()
        if current is not None and current.shape() == Qt.BlankCursor:
            QApplication.restoreOverrideCursor()
        self._hidden = False

    def stop(self) -> None:
        """停止定时隐藏并移除全局事件过滤器（幂等，供应用退出或测试收尾调用）。"""
        if self._timer is not None:
            self._timer.stop()
        self.restore()
        app = self._app
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass
