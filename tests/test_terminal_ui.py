"""端侧终端 UI 冒烟测试（offscreen）。

覆盖：
- 四种布局按尺寸选型，pure 模式完全不存在隐藏入口/管理台；
- hidden 模式：隐藏入口 → 口令设置 → 解锁 → 整屏管理台 → 锁定返回；
- 口令哈希、失败锁定、管理员人脸存储与 1:1 比对；
- 管理台五个页面可构建、可刷新，不依赖摄像头与模型。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np  # noqa: E402
from PySide6.QtCore import QRect  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sideUI.terminal.auth import AdminAuth, hash_pin, validate_pin, verify_pin_hash  # noqa: E402
from sideUI.terminal.chooser import LayoutChooser  # noqa: E402
from sideUI.terminal.config import TerminalConfig  # noqa: E402
from sideUI.terminal.shell import TerminalWindow  # noqa: E402
from sideUI.terminal.tokens import (layout_fits, metrics_for, pick_layout,
                                    safe_layout)  # noqa: E402
from sideUI.terminal.view import (CompactView, MinimalView, PortraitView,  # noqa: E402
                                  StageView)


class TerminalUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self._tmp.name) / 'config.ini'
        self.config = TerminalConfig(self.config_path)
        self.windows = []

    def tearDown(self):
        for window in self.windows:
            window.close()
            window.deleteLater()
        self.app.processEvents()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    def _window(self, layout: str = 'stage', exposure: str = 'pure') -> TerminalWindow:
        # 显式布局会按真实可用区域校验；测试里给每种布局一块匹配的屏幕，
        # 避免 offscreen 默认 800×800 让 stage 被安全回退。
        sizes = {'stage': (1440, 900), 'portrait': (720, 1280),
                 'compact': (1024, 600), 'minimal': (800, 480)}

        class Screen:
            def __init__(self, width, height):
                self._rect = QRect(0, 0, width, height)

            def availableGeometry(self):
                return self._rect

        width, height = sizes.get(layout, (1440, 900))
        with patch.object(QGuiApplication, 'primaryScreen',
                          return_value=Screen(width, height)):
            window = TerminalWindow(self.config, layout=layout, exposure=exposure,
                                    preview=True)
        window.resize(1280, 800)
        window.show()
        self.app.processEvents()
        self.windows.append(window)
        return window

    # ------------------------------------------------------------------
    def test_layout_metrics(self):
        self.assertEqual(pick_layout(1440, 900), 'stage')
        self.assertEqual(pick_layout(1280, 800), 'stage')
        self.assertEqual(pick_layout(1024, 600), 'compact')
        self.assertEqual(pick_layout(800, 480), 'minimal')
        self.assertEqual(pick_layout(720, 1280), 'portrait')

        # 显式布局放不下时不能硬上，必须收敛到当前屏幕可读的布局
        self.assertFalse(layout_fits('stage', 600, 1024))
        self.assertEqual(safe_layout('stage', 600, 1024), 'portrait')
        self.assertFalse(layout_fits('portrait', 1024, 600))
        self.assertEqual(safe_layout('portrait', 1024, 600), 'compact')
        self.assertFalse(layout_fits('stage', 800, 480))
        self.assertEqual(safe_layout('stage', 800, 480), 'minimal')
        self.assertEqual(safe_layout('compact', 1440, 900), 'compact')

        portrait = metrics_for(720, 1280, 'portrait')
        compact = metrics_for(1024, 600, 'compact')
        minimal = metrics_for(800, 480, 'minimal')
        self.assertGreater(portrait.name, compact.name)
        self.assertGreater(compact.name, minimal.name)
        self.assertEqual(minimal.bar_h, 0)

    def test_explicit_layout_falls_back_on_small_screen(self):
        class Screen:
            def availableGeometry(self):
                return QRect(0, 0, 600, 1024)

        with patch.object(QGuiApplication, 'primaryScreen', return_value=Screen()):
            window = TerminalWindow(self.config, layout='stage', exposure='pure',
                                    preview=True)
        self.windows.append(window)
        self.assertEqual(window.layout_key, 'portrait')
        self.assertEqual(window.layout_fallback[:2], ('stage', 'portrait'))

    def test_pure_edition_forces_pure(self):
        with patch.dict(os.environ, {'CAOS_TERMINAL_EDITION': 'pure'}):
            window = self._window('stage', 'hidden')
        self.assertEqual(window.exposure, 'pure')
        self.assertIsNone(window.console)
        self.assertIsNone(window.entry)

    def test_first_run_chooser_only_once(self):
        self.assertTrue(self.config.needs_layout_chooser)
        self.config.mark_layout_chosen('portrait')
        self.assertFalse(self.config.needs_layout_chooser)

        again = TerminalConfig(self.config_path)
        self.assertFalse(again.needs_layout_chooser)
        self.assertEqual(again.get('Terminal', 'layout'), 'portrait')

    def test_legacy_config_skips_chooser(self):
        # 已经在跑的现场升级时没有 layout_chosen，不能强塞一次选择页
        path = Path(self._tmp.name) / 'legacy.ini'
        path.write_text('[Terminal]\nlayout = stage\n', encoding='utf-8')
        legacy = TerminalConfig(path)
        self.assertFalse(legacy.needs_layout_chooser)

    def test_chooser_timeout_uses_recommended(self):
        chooser = LayoutChooser('portrait', timeout=3)
        self.assertEqual(chooser.selected_layout, 'portrait')
        chooser._choose('compact')
        self.assertEqual(chooser.selected_layout, 'compact')
        chooser._finish(chooser.selected_layout)
        self.assertEqual(chooser.selected_layout, 'compact')
        chooser.close()

    def test_four_pure_layouts_have_no_admin(self):
        cases = (('stage', StageView), ('portrait', PortraitView),
                 ('compact', CompactView), ('minimal', MinimalView))
        for layout, expected in cases:
            window = self._window(layout, 'pure')
            self.assertIsInstance(window.view, expected)
            self.assertIsNone(window.console)
            self.assertIsNone(window.entry)
            self.assertIsNone(window.sheet)
            self.assertFalse(hasattr(window, 'enter_admin') and window.console is not None)

    def test_hidden_available_for_every_layout(self):
        # exposure 与 layout 正交：同一布局既能 pure 也能 hidden
        for layout in ('stage', 'portrait', 'compact', 'minimal'):
            window = self._window(layout, 'hidden')
            self.assertIsNotNone(window.console, layout)
            self.assertIsNotNone(window.admin_pill, layout)  # 747e30e 起隐藏入口改为底部「管理员」按钮
            self.assertIsNotNone(window.sheet, layout)

    def test_pure_layout_renders_frame_and_result(self):
        from sideUI.terminal.demo import synthetic_scene
        for layout in ('stage', 'portrait', 'compact', 'minimal'):
            window = self._window(layout, 'pure')
            window.view.set_frame(synthetic_scene(960, 540))
            window.view.set_result('林知远', True, 0.87, 0.93, 46.0, '')
            self.app.processEvents()
            self.assertTrue(window.view.camera.has_frame())
            window.view.reset_result()
            window.view.set_result('访客', False, 0.31, 0.22, 52.0, '未匹配到人员')
            self.app.processEvents()

    def test_hidden_entry_and_pin_first_time_setup(self):
        window = self._window('stage', 'hidden')
        self.assertIsNotNone(window.console)
        self.assertIsNotNone(window.admin_pill)
        self.assertFalse(window.sheet.isVisible())

        window._on_entry()
        self.app.processEvents()
        self.assertTrue(window.sheet.isVisible())
        self.assertEqual(window.sheet._stage, 'setup')

        for digit in '1357':
            window.sheet._digit(digit)
        window.sheet._submit()
        self.assertEqual(window.sheet._stage, 'confirm')
        for digit in '1357':
            window.sheet._digit(digit)
        window.sheet._submit()
        self.assertFalse(window.sheet.isVisible())
        self.assertTrue(window.config.get('Terminal', 'admin_pin').startswith('pbkdf2$'))
        self.assertIs(window.stack.currentWidget(), window.console)
        self.assertEqual(window.console.pages.count(), 7)

        window.leave_admin()
        self.assertIs(window.stack.currentWidget(), window.view)
        self.assertEqual(window.console.pages.currentIndex(), 0)

    def test_wrong_pin_and_lockout(self):
        window = self._window('stage', 'hidden')
        window.auth.set_pin('2468')
        window._on_entry()
        self.assertEqual(window.sheet._stage, 'verify')
        for _ in range(4):
            for digit in '0000':
                window.sheet._digit(digit)
            window.sheet._submit()
            self.assertIsNot(window.stack.currentWidget(), window.console)
            self.assertIn('还可尝试', window.sheet.error.text())
        for digit in '0000':
            window.sheet._digit(digit)
        window.sheet._submit()
        self.assertGreater(window.auth.locked_for(), 0)
        self.assertFalse(window.sheet.keys[0].isEnabled())
        window.auth.reset_attempts()
        window.sheet._cancel()
        window._on_entry()
        for digit in '2468':
            window.sheet._digit(digit)
        window.sheet._submit()
        self.assertIs(window.stack.currentWidget(), window.console)

    def test_auth_hash_and_admin_face(self):
        auth = AdminAuth(self.config, face_path=Path(self._tmp.name) / 'admin_face.npz')
        self.assertFalse(auth.has_pin())
        self.assertEqual(validate_pin('1111'), '口令不能是同一个数字重复')
        self.assertEqual(validate_pin('12'), '口令长度需为 4–8 位数字')
        auth.set_pin('8642')
        self.assertTrue(auth.has_pin())
        self.assertTrue(auth.verify_pin('8642'))
        self.assertFalse(auth.verify_pin('8643'))

        stored = hash_pin('1357')
        self.assertTrue(verify_pin_hash('1357', stored))
        self.assertFalse(verify_pin_hash('1358', stored))

        vector = np.zeros(8, dtype=np.float32)
        vector[0] = 1.0
        auth.save_face(vector, quality=0.9)
        self.assertTrue(auth.has_face())
        same = vector.copy()
        ok, score = auth.verify_face(same)
        self.assertTrue(ok)
        self.assertAlmostEqual(score, 1.0, places=3)
        other = np.zeros(8, dtype=np.float32)
        other[0] = -1.0
        ok, _score = auth.verify_face(other)
        self.assertFalse(ok)
        auth.clear_face()
        self.assertFalse(auth.has_face())

    def test_admin_console_pages_and_refresh(self):
        window = self._window('portrait', 'hidden')
        console = window.console
        self.assertEqual(console.pages.count(), 7)
        for index in range(7):
            console._show_page(index)
            self.app.processEvents()
            self.assertEqual(console.pages.currentIndex(), index)
        console.refresh()
        self.assertEqual(console.people_table.rowCount(), len(window.repo.names()))
        self.assertTrue(console.sys_labels['版本'].text().startswith('v'))

    def test_camera_switch_preview_and_apply(self):
        """多机位切换：下拉框列出探测结果，切到非当前机位不动设备，应用后落盘并发信号。"""
        from sideUI.terminal.camera import CameraOption

        # 隔离宿主机正在运行的真机实时预览元数据（如在线树莓派 dd/live/active.json 标记 CSI），
        # 否则真机活跃 CSI 会让 _active_camera_key 忽略测试模拟的 USB 机位。
        meta_patcher = patch('sideUI.terminal.livefeed.META_PATH', Path(self._tmp.name) / 'no_live_meta.json')
        meta_patcher.start()
        self.addCleanup(meta_patcher.stop)

        window = self._window('stage', 'hidden')
        console = window.console
        # --preview 下没有真实采集线程，管理台也不该去抢设备
        self.assertFalse(console._hardware_live)
        console._show_page(3)
        self.app.processEvents()

        options = [CameraOption('usb', 0, 'USB #0', 'index 0 · 1280x720'),
                   CameraOption('usb', 1, 'USB #1', 'index 1 · 640x480')]
        console._on_cameras_probed(options)
        self.assertEqual(console.camera_combo.count(), 2)
        self.assertIn('使用中', console.camera_combo.itemText(0))
        self.assertIsNone(console._cam_preview)

        console.camera_combo.setCurrentIndex(1)
        self.app.processEvents()
        self.assertIsNone(console._cam_preview, '演示模式不应打开真实设备')

        applied = []
        console.cameraChanged.connect(lambda backend, index: applied.append((backend, index)))
        console._apply_camera()
        self.assertEqual(applied, [('usb', 1)])
        self.assertEqual(window.config.get('Camera', 'backend'), 'usb')
        self.assertEqual(window.config.get('Camera', 'index'), '1')
        self.assertEqual(window.config.get('Kiosk', 'camera_index'), '1')
        self.assertIn('使用中', console.camera_combo.itemText(1))

        console._show_page(0)
        self.app.processEvents()
        self.assertIsNone(console._cam_preview)

    def test_ipc_camera_apply_returns_receipt(self):
        """本机 IPC 调进来：派回 UI 线程执行后，调用方拿到确定回执。"""
        import threading
        import time as _time
        from unittest.mock import MagicMock

        window = self._window('stage', 'hidden')
        window.preview = False
        restart = MagicMock()
        window._restart_camera = restart
        window._camera = None
        window._camera_key = ('usb', 0)
        box = []

        worker = threading.Thread(
            target=lambda: box.append(window._ipc_camera_apply({'backend': 'usb', 'index': 2})))
        worker.start()
        deadline = _time.time() + 5
        while worker.is_alive() and _time.time() < deadline:
            self.app.processEvents()
            _time.sleep(0.01)
        worker.join(timeout=5)
        self.assertTrue(box, 'IPC 调用没有返回')
        result = box[0]
        self.assertTrue(result['ok'])
        self.assertTrue(result['applied'])
        restart.assert_called_once_with('usb', 2)
        # 终端成为唯一写配置的一方
        self.assertEqual(window.config.get('Camera', 'index'), '2')

    def test_resolution_change_keeps_backend_auto(self):
        """只改分辨率时必须保留 backend=auto，否则树莓派会从 picamera2 掉到 V4L2 打不开。"""
        from unittest.mock import MagicMock

        window = self._window('stage', 'hidden')
        window.preview = False
        restart = MagicMock()
        window._restart_camera = restart
        window._camera = None
        window._camera_key = ('usb', 0)
        window.config.set('Camera', 'backend', 'auto')
        window.config.set('Camera', 'index', '0')
        window.config.set('Camera', 'width', '1280')
        window.config.set('Camera', 'height', '720')

        result = window._apply_camera_command(
            {'backend': 'usb', 'index': 0, 'width': 960, 'height': 540})

        self.assertTrue(result['ok'])
        self.assertTrue(result['applied'])
        self.assertEqual(window.config.get('Camera', 'backend'), 'auto')
        self.assertEqual(window.config.get('Camera', 'width'), '960')
        self.assertEqual(window.config.get('Camera', 'height'), '540')
        restart.assert_called_once_with('usb', 0)

    def test_remote_camera_command_applies_once(self):
        """云端应用机位：命令只执行一次、必须回执，且回执内容带目标机位。"""
        from unittest.mock import MagicMock
        from sideUI.terminal import livefeed

        window = self._window('stage', 'hidden')
        window.preview = False  # 预览测试窗口默认不轮询命令，这里手动打开
        window._camera = None
        window._camera_key = ('usb', 0)
        restart = MagicMock()
        window._restart_camera = restart
        window.config.reload = MagicMock()
        acked = []

        cmd = {'id': 'cmd-1', 'backend': 'usb', 'index': 2}
        with patch.object(livefeed, 'poll_command',
                          side_effect=lambda last_id='': (None if last_id else cmd)), \
                patch.object(livefeed, 'write_ack',
                             side_effect=lambda *a: acked.append(a)):
            window._poll_remote_camera_cmd()
            window._poll_remote_camera_cmd()  # 同一个 id 不应再执行

        self.assertEqual(restart.call_count, 1)
        restart.assert_called_once_with('usb', 2)
        self.assertEqual(len(acked), 1)
        self.assertEqual(acked[0][0], 'cmd-1')
        self.assertTrue(acked[0][1])
        self.assertEqual(window._remote_cmd_last_id, 'cmd-1')

    def test_entry_anchor_inside_view(self):
        for layout in ('stage', 'portrait', 'compact', 'minimal'):
            window = self._window(layout, 'hidden')
            window.resize(1024, 600)
            self.app.processEvents()
            anchor = window.view.entry_anchor()
            self.assertGreaterEqual(anchor.x(), 0)
            self.assertGreaterEqual(anchor.y(), 0)
            self.assertLessEqual(anchor.right(), window.view.width() + 1)
            self.assertLessEqual(anchor.bottom(), window.view.height() + 1)


    def test_purpose_switch_updates_config_and_view(self):
        window = self._window('stage', 'hidden')
        window.set_purpose('attendance')
        self.assertEqual(window.config.get('Terminal', 'purpose'), 'attendance')
        self.assertEqual(window.view._purpose, 'attendance')
        window.set_purpose('access')
        self.assertEqual(window.view._purpose, 'access')

    def test_portrait_panel_compacts_on_7inch(self):
        window = TerminalWindow(self.config, layout='portrait', exposure='pure',
                                preview=True)
        window.resize(600, 1024)
        window.show()
        self.app.processEvents()
        self.windows.append(window)
        self.assertTrue(window.view.panel._compact)
        window.view.reset_result()
        self.app.processEvents()
        self.assertFalse(window.view.hud.guide.isVisible(),
                         '七寸紧凑面板不应再叠一枚引导胶囊')
        window.resize(720, 1280)
        self.app.processEvents()
        self.assertFalse(window.view.panel._compact)
        window.view.reset_result()
        self.app.processEvents()
        self.assertTrue(window.view.hud.guide.isVisible())


if __name__ == '__main__':
    unittest.main(verbosity=2)
