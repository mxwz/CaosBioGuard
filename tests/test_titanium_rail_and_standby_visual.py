"""钛白冷银浅色导轨配色 + 边缘待机屏保视觉/动效性能保护回归测试。

跨平台约束：
- 不依赖 ``PySide6.QtTest``（树莓派 apt 版 PySide6 不带该模块）；
- 不依赖真实字体渲染（Linux/Windows offscreen QPA 可能无字体数据库），
  像素断言只针对矢量圆环与缓存位图非空/非暗；
- 只读仓库 CSS 文件，不写任何仓库内文件。
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module')
def qapp():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


# ---------------------------------------------------------------------------
# 1. 屏保文案：绝不出现触摸/鼠标/按键提示
# ---------------------------------------------------------------------------
def test_standby_texts_have_no_hardware_hints():
    from sideUI.terminal.standby import standby_texts
    clock, date_str, status = standby_texts(datetime(2026, 12, 29, 9, 47, 30))
    assert clock == '09:47'
    assert '2026年12月29日' in date_str and '星期二' in date_str
    joined = f'{clock} {date_str} {status}'.lower()
    for banned in ('触摸', '鼠标', '按键', '任意键', '点击', '键盘', 'touch', 'mouse', 'keyboard'):
        assert banned not in joined, f'屏保文案不应包含硬件提示词 {banned!r}: {joined}'
    assert status.strip(), '底部状态文案保留简洁状态字，不应为空串'

    # paintEvent 绘制文本必须来自 standby_texts，不另写含禁词的字面量
    import inspect
    from sideUI.terminal import standby as sb_mod
    src = inspect.getsource(sb_mod.StandbyOverlay.paintEvent)
    for banned in ('触摸屏幕', '点击鼠标', '按任意键'):
        assert banned not in src


# ---------------------------------------------------------------------------
# 2. 屏保渲染、低亮底色、定时器幂等不重启、动画开关与唤醒拦截
# ---------------------------------------------------------------------------
def test_standby_overlay_visual_and_idempotent_timer(qapp, monkeypatch):
    import datetime as _dt
    import types as _types
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QColor, QImage, QKeyEvent, QMouseEvent, QPointingDevice
    from sideUI.terminal import standby as _sb_mod
    from sideUI.terminal.standby import StandbyOverlay

    # 固定秒相位为 30 秒（进度弧跨 180°），避免真实时钟恰好落在整点后 <0.83s
    # 导致 5° 间隔采样只命中 12 点圆头的偶发失败（产品绘制逻辑不变）
    fixed_now = _dt.datetime(2026, 12, 29, 15, 30, 30)
    monkeypatch.setattr(_sb_mod, 'datetime', _types.SimpleNamespace(now=lambda tz=None: fixed_now))

    ov = StandbyOverlay(None, anim_enabled=True, anim_fps=10.0)  # 10 fps -> 100 ms
    try:
        ov.resize(1024, 600)
        ov.show_overlay()
        qapp.processEvents()
        assert ov.isVisible() is True
        assert ov._timer.isActive() is True
        assert ov._timer.interval() == 100

        # 幂等性回归：shell 每 500ms 重复调 show_overlay() 绝不能重启定时器
        start_calls = []
        orig_start = ov._timer.start

        def spy_start(*args):
            start_calls.append(args)
            return orig_start(*args)

        monkeypatch.setattr(ov._timer, 'start', spy_start)
        for _ in range(5):
            ov.show_overlay()
        assert start_calls == [], '重复 show_overlay() 不应重启仍在运行的定时器'

        # 渲染位图：背景保持低亮深色（避免夜间刺眼与高背光功耗），表盘区域有明亮视觉元素
        img = QImage(1024, 600, QImage.Format.Format_RGB32)
        img.fill(Qt.GlobalColor.black)
        ov.render(img)
        corner = QColor(img.pixel(8, 8))
        assert corner.red() < 25 and corner.green() < 38 and corner.blue() < 55, \
            f'屏保底色应保持低亮深色，实测 {corner.name()}'

        # 圆环与表盘外沿存在荧光青弧线像素（矢量绘制，不依赖字体）
        cx, cy, r = ov._cx, ov._cy, ov._radius
        cyan_hits = 0
        for i in range(72):
            ang = math.radians(i * 5.0)
            px = int(round(cx + r * math.cos(ang)))
            py = int(round(cy + r * math.sin(ang)))
            if 0 <= px < img.width() and 0 <= py < img.height():
                c = QColor(img.pixel(px, py))
                if c.green() > 140 and c.green() > c.red() + 60:
                    cyan_hits += 1
        assert cyan_hits >= 2, '表盘外沿应绘制高对比荧光青进度光弧'

        # 大号时钟缓存位图非空且尺寸不压圆环（宽度限制在 1.42 * R 内）
        assert not ov._clock_pix.isNull()
        assert ov._clock_pix.width() <= r * 1.42 + 24

        # 动画开关：关闭动效切到 2s 低频静态刷新，重新开启回到 20fps(50ms)
        ov.set_animation(False)
        assert ov._anim_enabled is False
        assert ov._timer.isActive() is True
        assert ov._timer.interval() == 2000
        ov.set_animation(True, 20.0)
        assert ov._anim_enabled is True
        assert ov._timer.interval() == 50

        # 隐藏立即停表（不留后台空转定时器）
        ov.hide_overlay()
        assert ov._timer.isActive() is False
        assert ov.isVisible() is False

        # 唤醒功能完整保留且事件被消费（鼠标点击与按键）
        emitted = []
        ov.wakeRequested.connect(emitted.append)
        me = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(20.0, 20.0),
                         Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
                         QPointingDevice.primaryPointingDevice())
        assert ov.event(me) is True
        ke = QKeyEvent(QEvent.Type.KeyPress, Qt.Key_Q, Qt.ControlModifier)
        assert ov.event(ke) is True
        assert emitted == ['触摸/鼠标唤醒', '按键唤醒']
    finally:
        ov.hide_overlay()
        ov.close()
        ov.deleteLater()


def test_terminal_standby_anim_config_default(tmp_path):
    from sideUI.terminal.config import TERMINAL_DEFAULTS, TerminalConfig
    assert TERMINAL_DEFAULTS.get('standby_anim') == '1'
    cfg = TerminalConfig(tmp_path / 'config.ini')
    assert cfg.get_bool('Terminal', 'standby_anim', False) is True
    cfg.set('Terminal', 'standby_anim', '0')
    assert cfg.get_bool('Terminal', 'standby_anim', True) is False


# ---------------------------------------------------------------------------
# 3. 钛白冷银 CSS：导轨为浅色背景且文字对比度全部满足 WCAG AA
# ---------------------------------------------------------------------------
def _parse_hex(h: str):
    h = h.lstrip('#')
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _lum(rgb):
    vals = []
    for c in rgb:
        v = c / 255.0
        vals.append(v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4)
    return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]


def _contrast(c1, c2):
    l1, l2 = _lum(c1), _lum(c2)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


def test_titanium_sidebar_css_light_and_high_contrast():
    css = (ROOT / 'web_admin' / 'static' / 'css' / 'deck.css').read_text(encoding='utf-8')
    m = re.search(r'html\[data-deck="1"\]\[data-theme="titanium"\]\s*\{(.*?)\n\}', css, re.S)
    assert m, '缺少 titanium 主题变量块'
    block = m.group(1)
    vars_map = dict(re.findall(r'--([\w-]+)\s*:\s*([^;]+);', block))

    rail_bg_hex = vars_map['rail-bg'].strip()
    assert rail_bg_hex.startswith('#') and len(rail_bg_hex) == 7
    rail_bg = _parse_hex(rail_bg_hex)
    assert _lum(rail_bg) > 0.88, f'titanium 侧边栏背景应为浅钛白，实测 {rail_bg_hex}'

    # 旧的深导轨专用浅色文字硬编码必须清除（否则白底白字）
    ti_sidebar_section = css[css.index('/* titanium 侧栏'):css.index('2. 底层背景场')]
    for stale in ('#eef7fa', '#b8cadb', '#6f8ba3', '#84a3ba'):
        assert stale not in ti_sidebar_section, f'钛白侧栏仍残留深色导轨专用色值 {stale}'

    text_ink = _parse_hex(vars_map['sidebar-text'].strip())
    muted_ink = _parse_hex(vars_map['sidebar-muted'].strip())
    assert _contrast(text_ink, rail_bg) >= 7.0
    assert _contrast(muted_ink, rail_bg) >= 4.5

    brand_m = re.search(r'titanium"\] \.sidebar \.brand-name\s*\{\s*color:\s*(#[0-9a-fA-F]{6})', css)
    assert brand_m, '缺少 titanium brand-name 显式颜色规则'
    assert _contrast(_parse_hex(brand_m.group(1)), rail_bg) >= 12.0
