"""端侧终端 UI（新增界面，不改动旧 sideUI.kiosk）。

四种布局 × 两种暴露模式：

- ``stage`` / ``portrait`` / ``compact`` / ``minimal``：识别画面独占屏幕的四种构图；
- ``pure``：没有后台，也没有任何隐藏入口；
- ``hidden``：角落/状态栏隐藏按钮，口令或管理员人脸验证后进入整屏管理台。

快速启动::

    from sideUI.terminal import TerminalWindow, TerminalConfig
    from PySide6.QtWidgets import QApplication
    app = QApplication([])
    window = TerminalWindow(TerminalConfig(), layout='stage', exposure='hidden')
    window.showFullScreen()
    app.exec()
"""

from .app import main
from .config import TerminalConfig
from .shell import TerminalWindow
from .tokens import (EXPOSURES, EXPOSURE_LABELS, LAYOUTS, LAYOUT_LABELS, TerminalTheme,
                     metrics_for, pick_layout)
from .view import (CompactView, MinimalView, PortraitView, RecognitionView, StageView,
                   build_view)

__all__ = [
    'main', 'TerminalConfig', 'TerminalWindow', 'TerminalTheme',
    'LAYOUTS', 'LAYOUT_LABELS', 'EXPOSURES', 'EXPOSURE_LABELS',
    'metrics_for', 'pick_layout',
    'RecognitionView', 'StageView', 'PortraitView', 'CompactView', 'MinimalView',
    'build_view',
]
