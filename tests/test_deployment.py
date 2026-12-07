"""部署服务解析与校验测试。"""

from __future__ import annotations

import unittest

from deployment import DeploymentProfile


class DictConfig:
    def __init__(self, sections):
        self._sections = sections

    def get_section(self, section):
        return dict(self._sections.get(section, {}))


def base_sections(**overrides):
    sections = {
        'General': {'mode': 'standalone', 'networkmode': 'offline'},
        'Deployment': {'operation_mode': 'offline', 'network_scope': 'lan',
                       'services': 'cloud,edge'},
        'WebAdmin': {'protocol': 'http', 'host': '0.0.0.0', 'port': '6100', 'token': '', 'salt': ''},
        'Cloud': {'enabled': 'false'},
        'Sync': {'endpoint': '', 'secret': ''},
    }
    sections.update(overrides)
    return sections


class DeploymentTests(unittest.TestCase):
    def test_same_host_both_services(self):
        profile = DeploymentProfile.from_config(DictConfig(base_sections()))
        self.assertTrue(profile.ok, profile.errors)
        self.assertEqual(profile.services, ['cloud', 'edge'])
        self.assertEqual(profile.topology, 'both')
        self.assertTrue(profile.has_edge and profile.has_cloud)
        self.assertIn('offline_identify', profile.capabilities)
        self.assertIn('local_web', profile.capabilities)

    def test_cloud_only(self):
        sections = base_sections(
            General={'networkmode': 'online'},
            Deployment={'operation_mode': 'online', 'network_scope': 'lan', 'services': 'cloud'},
            Cloud={'enabled': 'false'},
        )
        profile = DeploymentProfile.from_config(DictConfig(sections))
        self.assertTrue(profile.ok, profile.errors)
        self.assertEqual(profile.services, ['cloud'])
        self.assertNotIn('local_ui', profile.capabilities)
        self.assertIn('cloud_authority', profile.capabilities)
        self.assertTrue(any('纯云端' in w for w in profile.warnings))

    def test_edge_only_without_cloud_is_offline_standalone(self):
        sections = base_sections(
            Deployment={'operation_mode': 'offline', 'network_scope': 'lan', 'services': 'edge'},
            Cloud={'enabled': 'false'},
        )
        profile = DeploymentProfile.from_config(DictConfig(sections))
        self.assertTrue(profile.ok, profile.errors)
        self.assertEqual(profile.services, ['edge'])
        self.assertIn('local_ui', profile.capabilities)
        self.assertNotIn('cloud_authority', profile.capabilities)

    def test_public_requires_https_and_sync_secret(self):
        sections = base_sections(
            General={'networkmode': 'online'},
            Deployment={'operation_mode': 'online', 'network_scope': 'public',
                        'services': 'cloud,edge'},
            WebAdmin={'protocol': 'http', 'token': 'strong-token', 'salt': 'salt'},
            Cloud={'enabled': 'true'},
            Sync={'endpoint': 'http://guard.example.com/api/sync', 'secret': ''},
        )
        profile = DeploymentProfile.from_config(DictConfig(sections))
        self.assertFalse(profile.ok)
        messages = '\n'.join(profile.errors)
        self.assertIn('https', messages)
        self.assertIn('public_base_url', messages)
        self.assertIn('secret', messages)

    def test_backward_compatible_cloud_flag(self):
        sections = {
            'General': {},
            'WebAdmin': {'protocol': 'http', 'token': '', 'salt': ''},
            'Cloud': {'enabled': 'true'},
            'Sync': {'endpoint': 'https://cloud.example.com/sync', 'secret': 'secret'},
        }
        profile = DeploymentProfile.from_config(DictConfig(sections))
        self.assertTrue(profile.ok, profile.errors)
        self.assertEqual(profile.services, ['edge'])
        self.assertEqual(profile.topology, 'edge')

    def test_unknown_service_rejected(self):
        sections = base_sections(
            Deployment={'operation_mode': 'online', 'network_scope': 'lan',
                        'services': 'cloud,gateway'},
        )
        profile = DeploymentProfile.from_config(DictConfig(sections))
        self.assertFalse(profile.ok)
        self.assertIn('gateway', '\n'.join(profile.errors))


if __name__ == '__main__':
    unittest.main(verbosity=2)
