"""启动器检测云边人脸库模式，用于切换后自动重启后台。"""
import configparser
import unittest
from unittest.mock import patch

from deploy import launch


class FaceStoreModeSignatureTest(unittest.TestCase):
    def _signature(self, enabled='true', mode='auto', password=''):
        parser = configparser.ConfigParser()
        parser.read_dict({
            'Cloud': {'enabled': enabled, 'FaceStore': mode},
            'MySQL': {'Password': password},
        })
        with patch.object(launch, '_read_cloud_config', return_value=parser):
            return launch._face_store_mode_signature()

    def test_edge_enabled_without_mysql_stays_local(self):
        self.assertEqual(self._signature(enabled='true', password=''), (True, False))

    def test_cloud_mode_forces_cloud_store(self):
        self.assertEqual(self._signature(enabled='true', mode='cloud'), (True, True))

    def test_auto_mode_uses_mysql_password(self):
        self.assertEqual(self._signature(enabled='true', mode='auto', password='pw'),
                         (True, True))

    def test_explicit_local_overrides_mysql(self):
        self.assertEqual(self._signature(enabled='true', mode='local', password='pw'),
                         (True, False))

    def test_disabled_stays_local(self):
        self.assertEqual(self._signature(enabled='false', mode='cloud', password='pw'),
                         (False, False))


if __name__ == '__main__':
    unittest.main()
