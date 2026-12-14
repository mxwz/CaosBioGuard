"""重置脚本测试：只动目标键、保留注释、备份、哈希可被同一套算法校验。"""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_module():
    path = ROOT / 'scripts' / 'reset_admin_password.py'
    spec = importlib.util.spec_from_file_location('reset_admin_password', path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


SCRIPT = _load_module()

SAMPLE = """[General]
# 这一行注释必须保留
mode = Test

[WebAdmin]
host = 0.0.0.0
port = 6100
token = old-md5-value
salt = deadbeef
debug = 0

[Terminal]
layout = auto
admin_pin = pbkdf2$200000$aa$bb

[Kiosk]
camera_index = 0
admin_pin = legacy-plain-pin
"""


class ResetWebPasswordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ini = self.tmp / 'cloud.ini'
        self.ini.write_text(SAMPLE, encoding='utf-8')

    def _read(self) -> str:
        return self.ini.read_text(encoding='utf-8')

    def test_writes_pbkdf2_and_verifies(self):
        result = SCRIPT.reset_web_password(self.ini, password='strong-pass-123')
        self.assertTrue(result['changed'])
        stored = [line for line in self._read().splitlines() if line.startswith('token')][0]
        self.assertTrue(stored.startswith('token = pbkdf2_sha256$'))
        self.assertTrue(SCRIPT.verify_password('strong-pass-123', stored.split('=', 1)[1].strip()))

    def test_preserves_comments_and_other_sections(self):
        SCRIPT.reset_web_password(self.ini, password='another-pass-456')
        text = self._read()
        self.assertIn('# 这一行注释必须保留', text)
        self.assertIn('admin_pin = legacy-plain-pin', text)
        self.assertIn('admin_pin = pbkdf2$200000$aa$bb', text)
        self.assertIn('port = 6100', text)

    def test_creates_backup(self):
        result = SCRIPT.reset_web_password(self.ini, password='backup-pass-789')
        self.assertIsNotNone(result['backup'])
        self.assertTrue(Path(result['backup']).exists())
        self.assertIn('token = old-md5-value', Path(result['backup']).read_text(encoding='utf-8'))

    def test_dry_run_does_not_touch_file(self):
        before = self._read()
        SCRIPT.reset_web_password(self.ini, password='dry-run-pass-000', dry_run=True)
        self.assertEqual(self._read(), before)

    def test_rejects_short_password(self):
        with self.assertRaises(ValueError):
            SCRIPT.reset_web_password(self.ini, password='1234567')


class ResetTerminalPinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ini = self.tmp / 'edge.ini'
        self.ini.write_text(SAMPLE, encoding='utf-8')

    def test_clears_terminal_and_kiosk_pin(self):
        result = SCRIPT.reset_terminal_pin(self.ini)
        self.assertTrue(result['changed'])
        text = self.ini.read_text(encoding='utf-8')
        self.assertIn('[Terminal]', text)
        self.assertNotIn('admin_pin = pbkdf2$200000$aa$bb', text)
        self.assertNotIn('admin_pin = legacy-plain-pin', text)
        self.assertIn('layout = auto', text)
        self.assertIn('camera_index = 0', text)


class ResetCliTests(unittest.TestCase):
    def test_cli_dry_run_exit_code(self):
        tmp = Path(tempfile.mkdtemp())
        ini = tmp / 'cloud.ini'
        ini.write_text(SAMPLE, encoding='utf-8')
        code = SCRIPT.main(['--config', str(ini), '--random', '--dry-run'])
        self.assertEqual(code, 0)
        self.assertIn('token = old-md5-value', ini.read_text(encoding='utf-8'))

    def test_cli_missing_file(self):
        code = SCRIPT.main(['--config', str(Path(tempfile.mkdtemp()) / 'nope.ini'), '--random'])
        self.assertEqual(code, 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
