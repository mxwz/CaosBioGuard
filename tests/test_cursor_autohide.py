"""光标自动隐藏/恢复的最小单测。"""

from __future__ import annotations

import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from sideUI.cursor_autohide import CursorAutoHide


def test_cursor_hides_and_restores() -> None:
    app = QApplication.instance() or QApplication([])
    manager = CursorAutoHide(app, 5000)
    try:
        manager._hide()
        assert manager.hidden is True
        assert QApplication.overrideCursor().shape() == Qt.BlankCursor
        manager.restore()
        assert manager.hidden is False
    finally:
        manager.restore()
        manager.stop()


def test_disabled_timeout_does_not_start_timer() -> None:
    app = QApplication.instance() or QApplication([])
    manager = CursorAutoHide(app, 0)
    try:
        assert manager._timer is None
        assert manager.hidden is False
    finally:
        manager.stop()
