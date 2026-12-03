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

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sideUI.terminal.auth import AdminAuth, hash_pin, validate_pin, verify_pin_hash  # noqa: E402
from sideUI.terminal.config import TerminalConfig  # noqa: E402
from sideUI.terminal.shell import TerminalWindow  # noqa: E402
from sideUI.terminal.tokens import metrics_for, pick_layout  # noqa: E402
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
        window = TerminalWindow(self.config, layout=layout, exposure=exposure, preview=True)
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

        portrait = metrics_for(720, 1280, 'portrait')
        compact = metrics_for(1024, 600, 'compact')
        minimal = metrics_for(800, 480, 'minimal')
        self.assertGreater(portrait.name, compact.name)
        self.assertGreater(compact.name, minimal.name)
        self.assertEqual(minimal.bar_h, 0)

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
            self.assertIsNotNone(window.entry, layout)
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
        self.assertIsNotNone(window.entry)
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
        self.assertEqual(window.console.pages.count(), 6)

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
        self.assertEqual(console.pages.count(), 6)
        for index in range(6):
            console._show_page(index)
            self.app.processEvents()
            self.assertEqual(console.pages.currentIndex(), index)
        console.refresh()
        self.assertEqual(console.people_table.rowCount(), len(window.repo.names()))
        self.assertTrue(console.sys_labels['版本'].text().startswith('v'))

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
