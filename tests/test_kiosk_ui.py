"""Kiosk UI 冒烟测试（offscreen，无需摄像头/模型）。

验证：主壳可构建、5 个页面可切换、主题热切换、管理员导航默认隐藏。
"""

from __future__ import annotations

import os
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication  # noqa: E402

from ui_kit import THEME_MANAGER, theme_names  # noqa: E402
from sideUI.kiosk.app import KioskWindow  # noqa: E402


class _HeadlessWindow(KioskWindow):
    def _start_threads(self) -> None:  # 测试不启动采集/推理线程
        self._camera = None
        self._demo = None
        self._inference = None


class KioskUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        THEME_MANAGER.apply(self.app, 'obsidian')
        self.win = _HeadlessWindow()
        self.win.resize(1280, 800)
        self.win.show()

    def tearDown(self):
        self.win.close()
        self.win.deleteLater()
        self.app.processEvents()

    def test_pages_and_nav(self):
        self.assertEqual(self.win.pages.count(), 5)
        self.assertFalse(self.win.nav._buttons[4].isVisible())
        self.win._on_unlocked()
        for idx in (1, 2, 3):
            self.win.nav.set_current(idx)
            self.win._switch_page(idx)
            self.app.processEvents()
            self.assertEqual(self.win.pages.currentIndex(), idx)

    def test_admin_gate(self):
        self.win._on_unlocked()
        self.assertTrue(self.win._admin_unlocked)
        self.assertTrue(self.win.nav._buttons[4].isVisible())
        self.assertEqual(self.win.pages.currentIndex(), 4)
        self.win._lock_admin()
        self.assertFalse(self.win._admin_unlocked)
        self.assertFalse(self.win.nav._buttons[4].isVisible())
        self.assertEqual(self.win.pages.currentIndex(), 0)

    def test_theme_switch(self):
        for key, _name in theme_names():
            THEME_MANAGER.apply(self.app, key)
            self.app.processEvents()
            self.assertTrue(self.app.styleSheet())
            self.assertEqual(THEME_MANAGER.current.key, key)

    def test_multimodal_modalities(self):
        page = self.win.multimodal
        self.assertEqual(len(page.registry.specs()), 9)
        page._select_modality(4)  # palmprint
        self.assertEqual(page._current, 'palmprint')
        self.assertFalse(page.enroll_btn.isEnabled())

    def test_admin_camera_is_read_only(self):
        """旧 kiosk 界面不再提供机位写入口：只读展示 [Camera]，且保存不回写旧键。"""
        import tempfile
        from pathlib import Path

        from sideUI.kiosk.data import KioskConfig
        from sideUI.kiosk.pages.admin import AdminPage

        cfg = KioskConfig(Path(tempfile.mkdtemp()) / 'config.ini')
        cfg.set('Kiosk', 'camera_index', '3')
        cfg.set('Camera', 'backend', 'usb')
        cfg.set('Camera', 'index', '1')

        class _Repo:
            bio_store = None

            def names(self):
                return []

            def bio_summary(self):
                return {}

            def embedding(self, name):
                return None

        page = AdminPage(cfg, _Repo())
        try:
            self.assertFalse(hasattr(page, 'camera_spin'))
            self.assertIn('USB #1', page.camera_label.text())
            self.assertEqual(page.camera_combo.count(), 8)
            self.assertEqual(page.camera_combo.currentData(), 1)

            # 演示页允许“仅本次运行”换机位：只发信号，绝不落盘
            emitted = []
            page.cameraSelected.connect(lambda b, i: emitted.append((b, i)))
            page.camera_combo.setCurrentIndex(2)
            page._request_camera_switch()
            self.assertEqual(emitted, [('usb', 2)])
            cfg.reload()
            self.assertEqual(cfg.get('Camera', 'index'), '1')
            self.assertEqual(cfg.get('Kiosk', 'camera_index'), '3')
            self.assertIn('未写入配置', page.camera_label.text())

            page._save_params()
            cfg.reload()
            self.assertEqual(cfg.get('Kiosk', 'camera_index'), '3')  # 旧键不再被覆盖
            self.assertEqual(cfg.get('Camera', 'index'), '1')
        finally:
            page.deleteLater()
            self.app.processEvents()


if __name__ == '__main__':
    unittest.main(verbosity=2)
