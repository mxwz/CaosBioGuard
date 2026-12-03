"""端侧终端的配置：在 ``KioskConfig`` 上加一个 ``[Terminal]`` 段。

不改动旧 Kiosk 的默认值，两套 UI 可以读同一份 ``config.ini`` 并行存在，
只是终端 UI 多读取 ``[Terminal]`` 下的部署参数。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from sideUI.kiosk.data import KioskConfig

TERMINAL_DEFAULTS = {
    'layout': 'auto',            # auto | stage | portrait | compact | minimal
    'exposure': 'hidden',        # pure（无后台） | hidden（隐藏入口）
    'entry': 'corner',           # corner | statusbar | hidden
    'entry_gesture': 'longpress',  # tap | longpress | double | triple
    'entry_visible': '1',        # 0 = 完全隐形的热区
    'mirror': '1',
    'ui_scale': '1.0',
    'admin_idle_timeout': '120',
    'admin_pin': '',
    'admin_face_threshold': '0.55',
    'admin_face_liveness': 'degraded',  # off | degraded | strict
    'window_width': '1280',
    'window_height': '800',
}


class TerminalConfig(KioskConfig):
    """带 ``[Terminal]`` 默认值的配置读写器。"""

    def __init__(self, path: Optional[Path] = None) -> None:
        super().__init__(path)
        self._ensure('Terminal', TERMINAL_DEFAULTS)
        self._ensure('Kiosk', {'fullscreen': '1'})

    @property
    def layout(self) -> str:
        value = self.get('Terminal', 'layout', 'auto').strip().lower()
        return value if value in ('auto', 'stage', 'portrait', 'compact', 'minimal') else 'auto'

    @property
    def exposure(self) -> str:
        value = self.get('Terminal', 'exposure', 'hidden').strip().lower()
        return value if value in ('pure', 'hidden') else 'hidden'

    @property
    def entry_mode(self) -> str:
        value = self.get('Terminal', 'entry', 'corner').strip().lower()
        return value if value in ('corner', 'statusbar', 'hidden') else 'corner'

    @property
    def entry_gesture(self) -> str:
        value = self.get('Terminal', 'entry_gesture', 'longpress').strip().lower()
        return value if value in ('tap', 'longpress', 'double', 'triple') else 'longpress'
