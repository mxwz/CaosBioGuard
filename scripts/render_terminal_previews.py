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

from sideUI.terminal.attendance import PunchResult  # noqa: E402
from sideUI.terminal.config import TerminalConfig  # noqa: E402
from sideUI.terminal.demo import synthetic_scene  # noqa: E402
from sideUI.terminal.shell import TerminalWindow  # noqa: E402
from sideUI.terminal.tokens import TerminalTheme  # noqa: E402
from version import CURRENT_VERSION  # noqa: E402

VERSION_TAG = CURRENT_VERSION.tag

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


def _attendance_punch(kind: str) -> PunchResult:
    """演示用考勤结论，不落库。"""
    day = datetime(2026, 12, 3)
    check_in = day.replace(hour=9, minute=12).timestamp()
    if kind == 'check_out':
        checkout = day.replace(hour=18, minute=6).timestamp()
        return PunchResult(
            kind='check_out', subject='林知远', ts=checkout,
            title='签退成功', subtitle='下班 18:06 · 工时 8h54m',
            tone='ok', check_in=check_in, check_out=checkout,
            worked=checkout - check_in, outs=1, passes=1,
            status_code='normal', status_label='正常')
    late = day.replace(hour=9, minute=26).timestamp()
    return PunchResult(
        kind='check_in', subject='林知远', ts=late,
        title='签到成功', subtitle='上班 09:26 · 迟到 16 分钟', tone='warn',
        check_in=late, late_seconds=16 * 60, outs=0, passes=0,
        status_code='late', status_label='迟到',
        status_detail='晚于 09:00 签到 16 分钟')


def _prepare_window(app, config, layout: str, exposure: str, width: int, height: int,
                    result: str = 'none', attendance: str = ''):
    window = TerminalWindow(config, layout=layout, exposure=exposure, preview=True)
    window.resize(width, height)
    window.show()
    app.processEvents()
    frame_height = int(height * 0.58) if layout == 'portrait' else height
    frame = synthetic_scene(width, frame_height, phase=0.6)
    window.view.set_frame(frame)
    window.view.set_stats({'total': 128, 'passed': 123, 'denied': 5})
    window.view.tick_clock(datetime(2026, 12, 3, 9, 41, 7))
    window.view.set_footer('Caos BioGuard · EDGE-KIOSK-01 · 本地模式', f'{VERSION_TAG} · FPS 30')
    if window.console is not None:
        window.console.set_frame(frame)
    if result == 'pass':
        window.view.set_result('林知远', True, 0.87, 0.93, 46.0)
    elif result == 'deny':
        window.view.set_result('', False, 0.31, 0.24, 52.0, '未匹配到人员')
    if attendance:
        window.view.set_purpose('attendance')
        window.view.tick_clock(datetime(2026, 12, 3, 18, 6, 4) if attendance == 'check_out'
                               else datetime(2026, 12, 3, 9, 26, 0))
        window.view.set_stats({'total': 12, 'passed': 12, 'denied': 9},
                              {'total': '今日打卡', 'passed': '已签到', 'denied': '已签退'})
        window.view.set_footer('Caos BioGuard · EDGE-KIOSK-01 · 考勤模式',
                               f'{VERSION_TAG} · FPS 30')
        window.view.show_attendance('林知远', _attendance_punch(attendance))
    app.processEvents()
    # 截图不走动画：先停掉动画，再展开到 100%，避免抓到淡入中间帧
    banner = getattr(window.view.hud, 'banner', None)
    if banner is not None:
        if banner._anim is not None:
            banner._anim.stop()
        banner._set_reveal(1.0)
    panel = getattr(window.view, 'panel', None)
    if panel is not None:
        if panel._anim is not None:
            panel._anim.stop()
        panel._set_reveal(1.0)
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
    if not source.exists():
        source = ROOT / 'edge.ini'
    if source.exists():
        config_path.write_text(source.read_text(encoding='utf-8'), encoding='utf-8')
    config = TerminalConfig(config_path)
    # 演示配置：固定班次，09:00 最晚签到、18:00 后可签退；只写临时文件。
    for key, value in {
        'attendance_shift': 'fixed',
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
    }.items():
        config.set('Terminal', key, value)
    saved = []

    saved.append(_save(_prepare_window(app, config, 'stage', 'hidden', 1440, 900, 'pass'),
                       '01-stage-hidden-pass'))
    saved.append(_save(_prepare_window(app, config, 'stage', 'pure', 1440, 900, 'none'),
                       '02-stage-pure-idle'))
    saved.append(_save(_prepare_window(app, config, 'portrait', 'hidden', 720, 1280, 'pass'),
                       '03-portrait-hidden-pass'))
    saved.append(_save(_prepare_window(app, config, 'portrait', 'pure', 720, 1280, 'pass'),
                       '17-portrait-pure-pass'))
    saved.append(_save(_prepare_window(app, config, 'compact', 'pure', 1024, 600, 'none'),
                       '04-compact-pure-idle'))
    saved.append(_save(_prepare_window(app, config, 'compact', 'hidden', 1024, 600, 'none'),
                       '18-compact-hidden-idle'))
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
    window.toast.hide()
    app.processEvents()
    _fill_demo(window.console)
    window.console._show_page(0)
    app.processEvents()
    saved.append(_save(window, '07-admin-overview'))

    # 管理台：人员
    window = _prepare_window(app, config, 'stage', 'hidden', 1440, 900, 'none')
    window.enter_admin()
    window.toast.hide()
    app.processEvents()
    _fill_demo(window.console)
    window.console._show_page(1)
    app.processEvents()
    saved.append(_save(window, '08-admin-people'))

    # 管理台：外观（页面顺序：概览/人员/考勤/参数/外观/系统）
    window = _prepare_window(app, config, 'stage', 'hidden', 1440, 900, 'none')
    window.enter_admin()
    window.toast.hide()
    app.processEvents()
    window.console._show_page(4)
    app.processEvents()
    saved.append(_save(window, '09-admin-appearance'))

    # 考勤模式：沉浸横屏签到 / 竖装门禁机签退
    saved.append(_save(_prepare_window(app, config, 'stage', 'hidden', 1440, 900,
                                       'none', attendance='check_in'),
                       '10-attendance-stage-checkin'))
    saved.append(_save(_prepare_window(app, config, 'portrait', 'hidden', 720, 1280,
                                       'none', attendance='check_out'),
                       '11-attendance-portrait-checkout'))
    # 7 寸竖屏（600×1024）：面板自动切紧凑版式，只留姓名 + 状态大字 + 工时
    saved.append(_save(_prepare_window(app, config, 'portrait', 'pure', 600, 1024,
                                       'none', attendance='check_in'),
                       '13-attendance-7inch-checkin'))

    # 七寸纯识别待机：没有后台，只有一个刷脸界面
    window = _prepare_window(app, config, 'portrait', 'pure', 600, 1024, 'none')
    window.view.set_purpose('attendance')
    window.view.reset_result()
    window.view.set_stats({'total': 12, 'passed': 12, 'denied': 9},
                          {'total': '今日打卡', 'passed': '已签到', 'denied': '已签退'})
    window.view.set_footer('Caos BioGuard · EDGE-KIOSK-01 · 考勤模式',
                           'v0.4.4-dev · FPS 30')
    app.processEvents()
    saved.append(_save(window, '14-idle-7inch-pure'))

    # 管理台：考勤规则与今日考勤
    window = _prepare_window(app, config, 'stage', 'hidden', 1440, 900, 'none')
    window.enter_admin()
    window.toast.hide()
    app.processEvents()
    _fill_demo(window.console)
    console = window.console
    console._switch_purpose('attendance')
    app.processEvents()
    window.toast.hide()
    app.processEvents()
    console.att_table.setRowCount(3)
    rows = [
        ('林知远', '09:12', '18:06', '8h54m', '正常', '1'),
        ('陈可依', '09:26', '—', '—', '在岗', '0'),
        ('周叙白', '08:58', '17:40', '8h42m', '早退', '2'),
    ]
    for r, values in enumerate(rows):
        for c, text in enumerate(values):
            console.att_table.setItem(r, c, QTableWidgetItem(text))
    console.att_empty.setVisible(False)
    console._show_page(2)
    app.processEvents()
    area = console.pages.currentWidget()
    area.verticalScrollBar().setValue(area.verticalScrollBar().maximum())
    app.processEvents()
    saved.append(_save(window, '12-admin-attendance'))

    # 七寸带后台：600×1024 隐藏入口进管理台，规则单列、后台不撑出屏幕
    def attendance_admin_7inch() -> "object":
        win = _prepare_window(app, config, 'portrait', 'hidden', 600, 1024, 'none')
        win.enter_admin()
        win.toast.hide()
        console = win.console
        console._switch_purpose('attendance')
        app.processEvents()
        win.toast.hide()
        _fill_demo(console)
        console.att_table.setRowCount(3)
        for r, values in enumerate(rows):
            for c, text in enumerate(values):
                console.att_table.setItem(r, c, QTableWidgetItem(text))
        console.att_empty.setVisible(False)
        console._show_page(2)
        app.processEvents()
        return win, console.pages.currentWidget()

    window, area = attendance_admin_7inch()
    area.verticalScrollBar().setValue(0)
    app.processEvents()
    saved.append(_save(window, '15-admin-7inch-attendance'))

    window, area = attendance_admin_7inch()
    area.verticalScrollBar().setValue(area.verticalScrollBar().maximum())
    app.processEvents()
    saved.append(_save(window, '16-admin-7inch-today'))

    tmp.cleanup()
    for path in saved:
        print(path.relative_to(ROOT))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())


