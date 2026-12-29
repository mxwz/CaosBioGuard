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
    'mirror': '0',
    'ui_scale': '1.0',
    'admin_idle_timeout': '120',
    'admin_pin': '',
    'admin_face_threshold': '0.55',
    'admin_face_liveness': 'degraded',  # off | degraded | strict
    'window_width': '1280',
    'window_height': '800',
    # 首次启动布局选择：0=还没确认过（会弹一次），1=已确认（永不自动再弹）
    'layout_chosen': '0',
    'layout_chooser_timeout': '10',
    # 用途：门禁 / 考勤，运行期可在管理台切换
    'purpose': 'access',         # access | attendance
    'attendance_shift': 'fixed',  # fixed | flexible | hybrid
    'attendance_in_open': '07:00',
    'attendance_in_deadline': '09:00',
    'attendance_in_close': '12:00',
    'attendance_out_open': '18:00',
    'attendance_out_close': '23:59',
    'attendance_required_hours': '0.0',
    'attendance_grace_minutes': '10',
    'attendance_early_grace_minutes': '0',
    'attendance_day_cutoff': '05:00',
    'attendance_precision': 'second',
    'attendance_late_check': '1',
    'attendance_unlock': '0',
    # 浅待机屏保：light = 浅待机屏保（人脸/触摸/鼠标/键盘唤醒），off = 无待机常亮
    'standby_mode': 'light',
    'standby_enter_sec': '30',
    'standby_fps': '2.0',
    # 屏保光轨微动效：1 = 低负载 20fps 矢量光轨（默认），0 = 静态低功耗时钟
    'standby_anim': '1',
}


class TerminalConfig(KioskConfig):
    """带 ``[Terminal]`` 默认值的配置读写器。"""

    def __init__(self, path: Optional[Path] = None) -> None:
        super().__init__(path)
        existed = self.path.exists()
        had_marker = (
            self._parser.has_section('Terminal')
            and self._parser.has_option('Terminal', 'layout_chosen')
        )
        self._ensure('Terminal', TERMINAL_DEFAULTS)
        self._ensure('Kiosk', {'fullscreen': '1'})
        if existed and not had_marker:
            # 老现场升级：不把“第一次选择”强加给已经在运行的设备；
            # 新设备/新配置没有这个文件，保持 layout_chosen=0，首启才弹一次。
            self.set('Terminal', 'layout_chosen', '1')

    @property
    def needs_layout_chooser(self) -> bool:
        return not self.get_bool('Terminal', 'layout_chosen', False)

    @property
    def layout_chooser_timeout(self) -> int:
        return max(3, self.get_int('Terminal', 'layout_chooser_timeout', 10))

    def mark_layout_chosen(self, layout: str) -> None:
        """首次选择成功后落盘；之后任何启动路径都不会再弹选择页。"""
        self.set('Terminal', 'layout', layout)
        self.set('Terminal', 'layout_chosen', '1')

    @property
    def layout(self) -> str:
        value = self.get('Terminal', 'layout', 'auto').strip().lower()
        return value if value in ('auto', 'stage', 'portrait', 'compact', 'minimal') else 'auto'

    @property
    def exposure(self) -> str:
        value = self.get('Terminal', 'exposure', 'hidden').strip().lower()
        return value if value in ('pure', 'hidden') else 'hidden'

    @property
    def purpose(self) -> str:
        """终端用途：``access`` 门禁 / ``attendance`` 考勤。"""
        value = self.get('Terminal', 'purpose', 'access').strip().lower()
        return value if value in ('access', 'attendance') else 'access'

    @property
    def entry_mode(self) -> str:
        value = self.get('Terminal', 'entry', 'corner').strip().lower()
        return value if value in ('corner', 'statusbar', 'hidden') else 'corner'

    @property
    def entry_gesture(self) -> str:
        value = self.get('Terminal', 'entry_gesture', 'longpress').strip().lower()
        return value if value in ('tap', 'longpress', 'double', 'triple') else 'longpress'
