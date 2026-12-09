"""云端人脸库选择：默认 SQLite，只有云端显式选 MySQL 才切库。"""

from __future__ import annotations

import os
import tempfile
import unittest

from managers import ConfigManager

BASE = """[Database]
Backend={backend}
[Cloud]
Enabled={en}
FaceStore={fs}
[MySQL]
Host={host}
Password={pw}
Database=face_recognition
"""


class CloudFaceStoreSelectTests(unittest.TestCase):
    def _check(self, enabled, face_store, password, expected, backend='sqlite',
               host='127.0.0.1'):
        fd, path = tempfile.mkstemp(suffix=".ini")
        os.close(fd)
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(BASE.format(en=enabled, fs=face_store, pw=password,
                                     backend=backend, host=host))
            self.assertIs(ConfigManager(path).use_cloud_face_store(), expected)
        finally:
            os.remove(path)

    def test_default_sqlite_stays_local(self):
        self._check("true", "auto", "secret", False)

    def test_explicit_mysql_uses_cloud_store(self):
        self._check("true", "auto", "secret", True, backend='mysql')

    def test_mysql_without_host_stays_local(self):
        self._check("true", "auto", "secret", False, backend='mysql', host='')

    def test_sqlite_never_uses_cloud_store(self):
        self._check("false", "auto", "secret", False, backend='sqlite')

    def test_explicit_local_wins(self):
        self._check("true", "local", "secret", False, backend='mysql')

    def test_legacy_explicit_cloud_without_database_section(self):
        fd, path = tempfile.mkstemp(suffix=".ini")
        os.close(fd)
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[Cloud]\nEnabled=true\nFaceStore=cloud\n")
            self.assertIs(ConfigManager(path).use_cloud_face_store(), True)
        finally:
            os.remove(path)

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
