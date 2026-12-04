"""Caos BioGuard 视觉组件包：主题令牌 + Kiosk 组件。"""

from .theme import (THEME_MANAGER, THEMES, Theme, current_theme, qss_for, theme_names)
from .loading import LoadingScreen
from .exit_guard import (HoldToExit, HoldToExitOverlay, force_quit, handle_exit_key,
                         install_exit_shortcut)
from .widgets import (AnimatedStackedWidget, Avatar, BusyIndicator, Card, IconTabBar,
                      KioskBackground, MetricTile, SectionHeader, SignaturePad, StatusPill,
                      Toast, ToggleSwitch, VideoCanvas)

__all__ = [
    'THEME_MANAGER', 'THEMES', 'Theme', 'current_theme', 'qss_for', 'theme_names',
    'LoadingScreen',
    'HoldToExit', 'HoldToExitOverlay', 'force_quit', 'handle_exit_key',
    'install_exit_shortcut',
    'AnimatedStackedWidget', 'Avatar', 'BusyIndicator', 'Card', 'IconTabBar',
    'KioskBackground', 'MetricTile', 'SectionHeader', 'SignaturePad', 'StatusPill',
    'Toast', 'ToggleSwitch', 'VideoCanvas',
]
