"""端侧终端 UI 的响应式度量与专属样式。

设计约束（与旧 Kiosk 壳的区别）：

1. **识别画面独占屏幕**：设置项不再与人脸画面左右分栏，小屏不会被挤压；
2. **一切尺寸由窗口短边推导**：4 寸嵌入屏与 21.5 寸门禁大屏共用同一套组件；
3. **两档暴露模式**：``pure`` 只有识别；``hidden`` 多一个隐藏入口与全屏管理台。

主题颜色仍然复用 ``ui_kit`` 的令牌，这里只追加终端专用样式类，
避免改动已交付的 Kiosk 外观。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from string import Template
from typing import Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from ui_kit import THEME_MANAGER, Theme, qss_for

LAYOUTS = ('stage', 'portrait', 'compact', 'minimal')
LAYOUT_LABELS = {
    'stage': '沉浸横屏 · 15.6–21.5 寸',
    'portrait': '竖屏门禁机 · 8–10.1 寸',
    'compact': '紧凑横屏 · 7–10.1 寸',
    'minimal': '极简小屏 · 4–5 寸',
}
EXPOSURES = ('pure', 'hidden')
EXPOSURE_LABELS = {'pure': '纯识别（无后台）', 'hidden': '隐藏管理入口'}
ENTRY_MODES = ('corner', 'statusbar', 'hidden')
ENTRY_GESTURES = ('tap', 'longpress', 'double', 'triple')


LAYOUT_MINIMUMS = {
    # layout: (最小宽, 最小高, 最小宽高比, 最大宽高比)
    'stage': (1100, 650, 1.20, 4.00),
    'portrait': (480, 720, 0.35, 1.05),
    'compact': (760, 440, 1.10, 4.00),
    'minimal': (480, 320, 0.35, 4.00),
}


def layout_fits(layout: str, width: int, height: int) -> bool:
    """判断某个布局在当前可用区域里是否可读。

    显式布局（config/服务端下发）不能只看名字：把 ``stage`` 推到 600×1024 的
    七寸屏上，横幅和状态栏会挤爆。这里用最小尺寸和宽高比做闸门，失败时由
    ``safe_layout`` 回退，避免现场黑屏或只剩一条缝。
    """
    limits = LAYOUT_MINIMUMS.get(layout)
    if limits is None:
        return False
    width = max(1, int(width))
    height = max(1, int(height))
    min_w, min_h, min_ratio, max_ratio = limits
    ratio = width / height
    return width >= min_w and height >= min_h and min_ratio <= ratio <= max_ratio


def safe_layout(requested: str, width: int, height: int) -> str:
    """把请求布局收敛到当前屏幕放得下的布局。

    顺序：请求布局 → ``pick_layout`` 自动结果 → 紧凑横屏 → 极简 → 竖屏 → 横屏。
    全部不满足时退到 ``minimal``，保证至少能刷脸。
    """
    if requested in LAYOUTS and layout_fits(requested, width, height):
        return requested
    candidates = [pick_layout(width, height), 'compact', 'minimal', 'portrait', 'stage']
    for candidate in candidates:
        if layout_fits(candidate, width, height):
            return candidate
    return 'minimal'


def pick_layout(width: int, height: int) -> str:
    """按窗口比例与短边自动选择布局，供 ``layout=auto`` 使用。"""
    width = max(1, int(width))
    height = max(1, int(height))
    vmin = min(width, height)
    ratio = width / height
    if ratio < 1.05:
        return 'portrait'
    if vmin <= 500:
        return 'minimal'
    if vmin <= 660 or width < 1150:
        return 'compact'
    return 'stage'


@dataclass(frozen=True)
class Metrics:
    """一次布局计算得到的全部像素度量。"""

    width: int = 1280
    height: int = 800
    vmin: int = 800
    scale: float = 1.0
    layout: str = 'stage'
    pad: int = 28
    gap: int = 14
    radius: int = 18
    clock: int = 36
    date: int = 12
    brand: int = 18
    guide: int = 22
    name: int = 56
    state: int = 24
    metric: int = 14
    tiny: int = 11
    glyph: int = 40
    banner_h: int = 150
    banner_w: int = 720
    bar_h: int = 46
    key: int = 30

    def pt(self, role: str) -> int:
        return int(getattr(self, role))


# 各布局在「基准短边」下的原始字号，缩放系数 = 实际短边 / 基准短边
_BASE = {
    'stage': (800, dict(pad=30, gap=14, radius=18, clock=38, date=12, brand=18, guide=22,
                        name=56, state=24, metric=14, tiny=11, glyph=42, banner_h=152,
                        bar_h=48, key=30)),
    'portrait': (720, dict(pad=24, gap=12, radius=18, clock=32, date=12, brand=16, guide=19,
                           name=58, state=22, metric=14, tiny=11, glyph=34, banner_h=0,
                           bar_h=0, key=26)),
    'compact': (600, dict(pad=18, gap=10, radius=14, clock=28, date=11, brand=14, guide=17,
                          name=40, state=20, metric=13, tiny=10, glyph=30, banner_h=104,
                          bar_h=34, key=22)),
    'minimal': (480, dict(pad=12, gap=8, radius=12, clock=22, date=10, brand=12, guide=15,
                          name=34, state=18, metric=11, tiny=9, glyph=24, banner_h=80,
                          bar_h=0, key=18)),
}


def metrics_for(width: int, height: int, layout: str = 'stage',
                ui_scale: float = 1.0) -> Metrics:
    """把当前窗口尺寸换算成一套像素度量。"""
    width = max(240, int(width))
    height = max(240, int(height))
    layout = layout if layout in LAYOUTS else 'stage'
    base, raw = _BASE[layout]
    vmin = min(width, height)
    scale = max(0.55, min(2.2, (vmin / base) * max(0.6, min(2.0, ui_scale))))

    def px(value: int, low: int = 7, high: int = 200) -> int:
        return int(max(low, min(high, round(value * scale))))

    values = {k: px(v) for k, v in raw.items()}
    # 0 表示该布局不显示这条元素（竖屏无状态栏、无横幅），不能抬到最小字号
    values['bar_h'] = 0 if raw['bar_h'] == 0 else values['bar_h']
    values['banner_h'] = 0 if raw['banner_h'] == 0 else values['banner_h']
    banner_w = int(min(width - px(48), max(px(320), width * (0.58 if layout == 'stage' else 0.84))))
    if layout == 'portrait':
        banner_w = 0
    return Metrics(width=width, height=height, vmin=vmin, scale=scale, layout=layout,
                   banner_w=banner_w, **values)


def admin_metrics(width: int, height: int, ui_scale: float = 1.0) -> Metrics:
    """管理台沿用 stage 的刻度，但字号更克制，保证 1024×600 也能完整显示。"""
    m = metrics_for(width, height, 'compact', ui_scale)
    return replace(m, name=34, glyph=28, banner_h=0)


_EXTRA_QSS = Template('''
/* ---------- 终端管理台 / 认证弹层 ---------- */
QFrame[class="panel"] {
    background: $surface;
    border: 1px solid $border_soft;
    border-radius: ${radius}px;
}
QFrame[class="panelAlt"] {
    background: $surface_2;
    border: 1px solid $border;
    border-radius: ${radius_sm}px;
}
QLabel[class="h1"] { font-size: 24px; font-weight: 700; letter-spacing: 0.5px; }
QLabel[class="h2"] { font-size: 16px; font-weight: 600; }
QLabel[class="cap"] { font-size: 12px; color: $text_faint; }
QLabel[class="value"] { font-size: 14px; color: $text; }
QLabel[class="code"] {
    font-family: "Cascadia Mono", "Consolas", "DejaVu Sans Mono", monospace;
    font-size: 12px; color: $text_muted;
}
QPushButton[class="rail"] {
    background: transparent; border: none; border-radius: 14px;
    padding: 12px 8px; color: $text_muted; font-size: 12px; text-align: center;
}
QPushButton[class="rail"]:hover { background: $surface_2; color: $text; }
QPushButton[class="rail"]:checked {
    background: $accent_soft; color: $accent; font-weight: 700;
}
QPushButton[class="key"] {
    background: $surface_2; border: 1px solid $border; border-radius: 16px;
    font-size: 26px; font-weight: 600; color: $text; padding: 0;
}
QPushButton[class="key"]:hover { border-color: $accent; background: $accent_soft; }
QPushButton[class="key"]:pressed { background: $accent; color: #041014; }
QPushButton[class="keyAction"] {
    background: $accent; border: none; border-radius: 16px;
    font-size: 22px; font-weight: 700; color: #041014; padding: 0;
}
QPushButton[class="keyAction"]:hover { background: $accent_2; color: #ffffff; }
QPushButton[class="keyAction"]:disabled { background: $surface_2; color: $text_faint; }
QPushButton[class="swatch"] {
    background: $surface_2; border: 2px solid $border; border-radius: ${radius_sm}px;
    padding: 10px; text-align: left; color: $text_muted;
}
QPushButton[class="swatch"]:checked { border-color: $accent; color: $text; }
QTableWidget[class="plain"] { background: transparent; border: none; }
QLineEdit[class="search"] { min-height: 34px; }
QScrollArea[class="page"] { background: transparent; border: none; }
QWidget[class="pageBody"] { background: transparent; }
QDialog { background: $bg; }
''')


def terminal_qss(theme: Theme) -> str:
    """主题令牌 + 终端专属样式；由 :class:`TerminalTheme` 统一挂到 QApplication。"""
    values = dict(theme.__dict__)
    values['radius'] = theme.radius
    values['radius_sm'] = theme.radius_sm
    return _EXTRA_QSS.safe_substitute(values)


class TerminalTheme(QObject):
    """把 ``ui_kit`` 主题与终端追加样式一起应用到 QApplication。"""

    changed = Signal(str)

    def __init__(self, app: Optional[QApplication] = None) -> None:
        super().__init__()
        self._app = app
        self._key = THEME_MANAGER.current.key
        THEME_MANAGER.themeChanged.connect(self._on_theme_changed)

    @property
    def key(self) -> str:
        return self._key

    def apply(self, key: str) -> str:
        from ui_kit.theme import THEMES
        target = THEMES.get(key, THEMES['obsidian'])
        desired = qss_for(target) + terminal_qss(target)
        self._key = target.key
        if (self._app is not None
                and THEME_MANAGER.current.key == target.key
                and self._app.styleSheet() == desired):
            self.changed.emit(target.key)
            return target.key
        theme = THEME_MANAGER.apply(self._app, target.key)
        self._key = theme.key
        self._restyle(theme)
        self.changed.emit(theme.key)
        return theme.key

    def _on_theme_changed(self, theme: Theme) -> None:
        self._key = theme.key
        self._restyle(theme)

    def _restyle(self, theme: Theme) -> None:
        if self._app is None:
            return
        desired = qss_for(theme) + terminal_qss(theme)
        if self._app.styleSheet() == desired:
            return
        self._app.setStyleSheet(desired)
