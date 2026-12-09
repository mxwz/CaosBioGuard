"""端侧终端 UI 的启动入口与命令行参数。

示例::

    python -m sideUI.terminal --layout stage --exposure hidden
    python -m sideUI.terminal --layout portrait --exposure pure
    python -m sideUI.terminal --layout compact --exposure hidden --entry statusbar
    python -m sideUI.terminal --preview --layout minimal --windowed

所有命令行参数只覆盖本次运行，不写回 config.ini；部署形态请写
``[Terminal]`` 段，避免现场误改。新设备首次正常启动会先弹一次布局选择页，
确认后写 ``layout_chosen=1``，后续断电重启直接进入识别界面。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import List, Optional

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QDialog

from ui_kit import THEMES

from .chooser import LayoutChooser
from .config import TerminalConfig
from .shell import TerminalWindow
from .tokens import EXPOSURES, LAYOUTS, TerminalTheme, safe_layout


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='caos-terminal',
        description='Caos BioGuard 端侧终端：纯识别界面 / 隐藏管理入口')
    parser.add_argument('--layout', choices=('auto',) + LAYOUTS,
                        help='界面布局；默认读 config.ini 的 [Terminal] layout')
    parser.add_argument('--exposure', choices=EXPOSURES,
                        help='pure=无后台界面；hidden=带隐藏管理入口')
    parser.add_argument('--entry', choices=('corner', 'statusbar', 'hidden'),
                        help='隐藏入口位置（仅 hidden 模式生效）')
    parser.add_argument('--gesture', choices=('tap', 'longpress', 'double', 'triple'),
                        help='隐藏入口手势（仅 hidden 模式生效）')
    parser.add_argument('--config', help='配置文件路径，默认项目根 config.ini')
    parser.add_argument('--theme', choices=[t.key for t in THEMES.values()],
                        help='启动主题；默认沿用上次选择')
    parser.add_argument('--screen', type=int, default=0, help='目标屏幕序号（多屏部署）')
    parser.add_argument('--width', type=int, help='窗口宽度（非全屏时）')
    parser.add_argument('--height', type=int, help='窗口高度（非全屏时）')
    parser.add_argument('--windowed', action='store_true', help='强制窗口模式，便于开发调试')
    parser.add_argument('--fullscreen', action='store_true', help='强制全屏（门禁机默认）')
    parser.add_argument('--preview', action='store_true',
                        help='预览模式：不启动摄像头/推理线程，用于截图与走查')
    parser.add_argument('--allow-escape', action='store_true',
                        help='允许 Esc 退出全屏（生产环境不要开启）')
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    app = QApplication(sys.argv[:1])
    app.setApplicationName('Caos BioGuard Terminal')
    app.setStyle('Fusion')

    config = TerminalConfig(Path(args.config) if args.config else None)
    from sideUI.cursor_autohide import CursorAutoHide
    app._cursor_autohide = CursorAutoHide(
        app, config.get_int('UI', 'cursor_hide_timeout_ms', 5000))
    if args.entry:
        config.set('Terminal', 'entry', args.entry)
    if args.gesture:
        config.set('Terminal', 'entry_gesture', args.gesture)

    theme = TerminalTheme(app)
    theme.apply(args.theme or config.get('UI', 'theme', 'obsidian'))

    screens = QGuiApplication.screens()
    screen = None
    if screens:
        screen = screens[max(0, min(args.screen, len(screens) - 1))]
    geometry = screen.availableGeometry() if screen is not None else None

    # 首次启动只问一次：确认后写 layout_chosen=1，之后断电/重启/换分辨率都不再弹。
    # 预览模式与显式 --layout 不拦截，方便截图和调试。
    if (config.needs_layout_chooser and not args.preview and not args.layout and geometry
            and not os.environ.get('CAOS_SKIP_LAYOUT_CHOOSER')):
        recommended = safe_layout('auto', geometry.width(), geometry.height())
        chooser = LayoutChooser(recommended, config.layout_chooser_timeout)
        chooser.setScreen(screen)
        chooser.resize(geometry.size())
        chooser.showFullScreen()
        if chooser.exec() == QDialog.Accepted:
            config.mark_layout_chosen(chooser.selected_layout)

    window = TerminalWindow(config, layout=args.layout, exposure=args.exposure,
                            preview=args.preview, theme=theme,
                            allow_escape=args.allow_escape)

    if screen is not None:
        window.setScreen(screen)

    # 生产端强制全屏：[Startup] force_fullscreen 优先，回退旧的 [Kiosk] fullscreen
    force_fullscreen = config.get_bool(
        'Startup', 'force_fullscreen', config.get_bool('Kiosk', 'fullscreen', True))
    fullscreen = args.fullscreen or (not args.windowed and force_fullscreen)
    if fullscreen:
        if screen is not None:
            window.move(screen.geometry().topLeft())
        window.showFullScreen()
    else:
        width = args.width or config.get_int('Terminal', 'window_width', 1280)
        height = args.height or config.get_int('Terminal', 'window_height', 800)
        window.resize(width, height)
        if screen is not None:
            geo = screen.availableGeometry()
            window.move(geo.center().x() - width // 2, geo.center().y() - height // 2)
        window.show()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
