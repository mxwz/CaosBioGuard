"""云端人脸库选择：边缘打开 Cloud.enabled 不能误切 MySQL。"""

from __future__ import annotations

import os
import tempfile
import unittest

from managers import ConfigManager

BASE = """[Cloud]
Enabled={en}
FaceStore={fs}
[MySQL]
Password={pw}
"""


class CloudFaceStoreSelectTests(unittest.TestCase):
    def _check(self, enabled, face_store, password, expected):
        fd, path = tempfile.mkstemp(suffix=".ini")
        os.close(fd)
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(BASE.format(en=enabled, fs=face_store, pw=password))
            self.assertIs(ConfigManager(path).use_cloud_face_store(), expected)
        finally:
            os.remove(path)

    def test_edge_enabled_without_mysql_stays_local(self):
        self._check("true", "auto", "", False)

    def test_cloud_enabled_with_mysql_uses_cloud_store(self):
        self._check("true", "auto", "secret", True)

    def test_disabled_never_uses_cloud_store(self):
        self._check("false", "auto", "secret", False)

    def test_explicit_local_wins(self):
        self._check("true", "local", "secret", False)

    def test_explicit_cloud_wins(self):
        self._check("true", "cloud", "", True)

    def test_cloud_endpoint_prefers_sync_endpoint(self):
        fd, path = tempfile.mkstemp(suffix=".ini")
        os.close(fd)
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    "[Sync]\nendpoint=http://10.0.0.5:6100/api/sync/events\n"
                    "[WebAdmin]\nHost=127.0.0.1\nPort=6100\nProtocol=http\n"
                )
            self.assertEqual(
                ConfigManager(path).get_cloud_endpoint(), "http://10.0.0.5:6100"
            )
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()
