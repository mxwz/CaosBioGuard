"""离屏渲染端侧终端各布局的预览图（无需摄像头/模型）。

用法（项目根执行）::

    .venv\\Scripts\\python.exe scripts/render_terminal_previews.py

产物：``docs/screenshots/terminal/*.png``。这些图只用于设计走查与文档，
其中的姓名、数字均为示例数据。
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QTableWidgetItem  # noqa: E402

from sideUI.terminal.config import TerminalConfig  # noqa: E402
from sideUI.terminal.demo import synthetic_scene  # noqa: E402
from sideUI.terminal.shell import TerminalWindow  # noqa: E402
from sideUI.terminal.tokens import TerminalTheme  # noqa: E402

OUT = ROOT / 'docs' / 'screenshots' / 'terminal'
SAMPLE_EVENTS = [
    ('09:41:07', '林知远', 'face', '通过'),
    ('09:40:52', '陈可依', 'face', '通过'),
    ('09:40:31', '未注册人员', 'face', '拒绝'),
    ('09:39:58', '周叙白', 'face', '通过'),
    ('09:39:12', '苏念', 'face', '通过'),
    ('09:38:44', '未注册人员', 'face', '拒绝'),
]
SAMPLE_PEOPLE = [
    ('林知远', '有', '2', '09-22 14:10'),
    ('陈可依', '有', '1', '09-22 11:36'),
    ('周叙白', '有', '3', '09-21 16:02'),
    ('苏念', '有', '1', '09-20 09:18'),
]


def _fill_demo(console) -> None:
    console.tile_total.set_value('128')
    console.tile_pass.set_value('123')
    console.tile_deny.set_value('5')
    console.tile_subjects.set_value('46')
    console.recent_table.setRowCount(len(SAMPLE_EVENTS))
    for row, (when, name, modality, result) in enumerate(SAMPLE_EVENTS):
        for col, text in enumerate((when, name, modality, result)):
            item = QTableWidgetItem(text)
            console.recent_table.setItem(row, col, item)
    console.people_table.setRowCount(len(SAMPLE_PEOPLE))
    for row, values in enumerate(SAMPLE_PEOPLE):
        for col, text in enumerate(values):
            console.people_table.setItem(row, col, QTableWidgetItem(text))
    console.people_empty.setVisible(False)


def _prepare_window(app, config, layout: str, exposure: str, width: int, height: int,
                    result: str = 'none'):
    window = TerminalWindow(config, layout=layout, exposure=exposure, preview=True)
    window.resize(width, height)
    window.show()
    app.processEvents()
    frame_height = int(height * 0.58) if layout == 'portrait' else height
    frame = synthetic_scene(width, frame_height, phase=0.6)
    window.view.set_frame(frame)
    window.view.set_stats({'total': 128, 'passed': 123, 'denied': 5})
    window.view.tick_clock(datetime(2026, 12, 3, 9, 41, 7))
    window.view.set_footer('Caos BioGuard · EDGE-KIOSK-01 · 本地模式', 'v0.3.0-dev · FPS 30')
    if window.console is not None:
        window.console.set_frame(frame)
    if result == 'pass':
        window.view.set_result('林知远', True, 0.87, 0.93, 46.0)
    elif result == 'deny':
        window.view.set_result('', False, 0.31, 0.24, 52.0, '未匹配到人员')
    app.processEvents()
    # 截图不走动画，直接展开到 100%，避免抓到淡入中间帧
    if hasattr(window.view.hud, 'banner'):
        window.view.hud.banner._set_reveal(1.0)
    if getattr(window.view, 'panel', None) is not None:
        window.view.panel._set_reveal(1.0)
    app.processEvents()
    window.view.camera._timer.stop()
    return window


def _save(window, name: str) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f'{name}.png'
    window.grab().save(str(path))
    window.close()
    return path


def main() -> int:
    app = QApplication(sys.argv[:1])
    app.setStyle('Fusion')
    theme = TerminalTheme(app)
    theme.apply('obsidian')

    tmp = tempfile.TemporaryDirectory()
    config_path = Path(tmp.name) / 'config.ini'
    # 复制真实配置（含模板加密密钥），但所有写入都落在临时文件，避免污染现场配置
    source = ROOT / 'config.ini'
    if source.exists():
        config_path.write_text(source.read_text(encoding='utf-8'), encoding='utf-8')
    config = TerminalConfig(config_path)
    saved = []

    saved.append(_save(_prepare_window(app, config, 'stage', 'hidden', 1440, 900, 'pass'),
                       '01-stage-hidden-pass'))
    saved.append(_save(_prepare_window(app, config, 'stage', 'pure', 1440, 900, 'none'),
                       '02-stage-pure-idle'))
    saved.append(_save(_prepare_window(app, config, 'portrait', 'hidden', 720, 1280, 'pass'),
                       '03-portrait-hidden-pass'))
    saved.append(_save(_prepare_window(app, config, 'compact', 'pure', 1024, 600, 'none'),
                       '04-compact-pure-idle'))
    saved.append(_save(_prepare_window(app, config, 'minimal', 'pure', 800, 480, 'deny'),
                       '05-minimal-pure-deny'))

    # 认证弹层
    window = _prepare_window(app, config, 'compact', 'hidden', 1024, 600, 'none')
    window.auth.set_pin('2468')
    window._on_entry()
    for digit in '24':
        window.sheet._digit(digit)
    app.processEvents()
    saved.append(_save(window, '06-auth-sheet'))

    # 管理台：概览
    window = _prepare_window(app, config, 'stage', 'hidden', 1440, 900, 'none')
    window.enter_admin()
    app.processEvents()
    _fill_demo(window.console)
    window.console._show_page(0)
    app.processEvents()
    saved.append(_save(window, '07-admin-overview'))

    # 管理台：人员
    window = _prepare_window(app, config, 'stage', 'hidden', 1440, 900, 'none')
    window.enter_admin()
    app.processEvents()
    _fill_demo(window.console)
    window.console._show_page(1)
    app.processEvents()
    saved.append(_save(window, '08-admin-people'))

    # 管理台：外观
    window = _prepare_window(app, config, 'stage', 'hidden', 1440, 900, 'none')
    window.enter_admin()
    app.processEvents()
    window.console._show_page(3)
    app.processEvents()
    saved.append(_save(window, '09-admin-appearance'))

    tmp.cleanup()
    for path in saved:
        print(path.relative_to(ROOT))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
