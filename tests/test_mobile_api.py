"""手机端聚合 API 冒烟测试。"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import unittest
from datetime import datetime

from flask import Flask

from web_admin.mobile_api import create_mobile_blueprint

_PASSWORD = 'admin-secret'
_SALT = '00112233445566778899aabbccddeeff'
_ITERATIONS = 200_000
_DIGEST = hashlib.pbkdf2_hmac(
    'sha256', _PASSWORD.encode('utf-8'), bytes.fromhex(_SALT), _ITERATIONS
).hex()
_ADMIN_TOKEN = f'pbkdf2_sha256${_ITERATIONS}${_SALT}${_DIGEST}'


class _Config:
    def get_web_admin_config(self):
        return {'token': _ADMIN_TOKEN}

    def get_section(self, name):
        return {}

    def get_encryption_key(self):
        from cryptography.fernet import Fernet
        return Fernet.generate_key().decode()


class _DB:
    def get_statistics(self):
        return {'user': {'total': 3}, 'attendance': {}, 'access': {}, 'system': {}}

    def get_all_devices(self):
        return [{'device_id': 'edge-1', 'is_online': True, 'last_seen': '2026-11-18 10:00:00'}]

    def get_local_device_info(self):
        return {'device_id': 'local-1', 'ip': '127.0.0.1'}

    def get_attendance_records(self, limit=100, offset=0, start_date=None,
                                end_date=None, search='', device_id=''):
        today = datetime.now().strftime('%Y-%m-%d')
        return [(1, search or '张三', f'{today} 09:01:00', '正常', '', 'edge-1', 'synced', None)]

    def get_all_names(self):
        return ['张三']


class _LegacyConfig(_Config):
    """模拟旧部署：Token 是 MD5(password + salt)，而不是 PBKDF2。"""

    password = 'legacy-pass'
    salt = 'abcd1234'

    def get_web_admin_config(self):
        digest = hashlib.md5((self.password + self.salt).encode('utf-8')).hexdigest()
        return {'token': digest, 'salt': self.salt}


class MobileApiLegacyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='caos_mobile_legacy_')
        os.makedirs(os.path.join(self.tmp, 'dd'), exist_ok=True)
        self.app = Flask(__name__)
        self.app.secret_key = 'test'
        self.app.register_blueprint(create_mobile_blueprint(_LegacyConfig(), _DB(), self.tmp))
        self.client = self.app.test_client()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_legacy_md5_password_login(self):
        r = self.client.post('/api/mobile/login', json={'password': 'legacy-pass'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()['data']['role'], 'admin')
        r = self.client.post('/api/mobile/login', json={'password': 'wrong'})
        self.assertEqual(r.status_code, 401)


class MobileApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='caos_mobile_')
        os.makedirs(os.path.join(self.tmp, 'dd'), exist_ok=True)
        self.app = Flask(__name__)
        self.app.secret_key = 'test'
        self.app.register_blueprint(create_mobile_blueprint(_Config(), _DB(), self.tmp))
        self.client = self.app.test_client()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_login_with_token_and_overview(self):
        r = self.client.post('/api/mobile/login', json={'token': _ADMIN_TOKEN})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()['data']
        self.assertEqual(data['role'], 'admin')
        self.assertEqual(data['token'], _ADMIN_TOKEN)
        r = self.client.get('/api/mobile/overview',
                            headers={'Authorization': f'Bearer {_ADMIN_TOKEN}'})
        self.assertEqual(r.status_code, 200)
        d = r.get_json()['data']
        self.assertEqual(d['stats']['user']['total'], 3)
        self.assertEqual(d['today_attendance'], 1)

    def test_login_with_password(self):
        """Web 后台登录密码可直接登录，服务端回传 Token 供后续 Bearer 使用。"""
        r = self.client.post('/api/mobile/login', json={'password': _PASSWORD})
        self.assertEqual(r.status_code, 200)
        token = r.get_json()['data']['token']
        self.assertEqual(token, _ADMIN_TOKEN)
        r = self.client.get('/api/mobile/records',
                            headers={'Authorization': f'Bearer {token}'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()['data']), 1)

    def test_login_wrong_secret(self):
        r = self.client.post('/api/mobile/login', json={'token': 'wrong-password'})
        self.assertEqual(r.status_code, 401)
        self.assertIn('不正确', r.get_json()['error'])

    def test_employee_login_removed(self):
        r = self.client.post('/api/mobile/login', json={'subject': '张三', 'pin': '1234'})
        self.assertEqual(r.status_code, 410)
        self.assertIn('已停用', r.get_json()['error'])
        r = self.client.post('/api/mobile/login', json={})
        self.assertEqual(r.status_code, 400)
        self.assertIn('管理员密码', r.get_json()['error'])

    def test_enroll_request(self):
        r = self.client.post('/api/mobile/enroll-request',
                             json={'subject': '张三', 'modality': 'voiceprint'},
                             headers={'Authorization': f'Bearer {_ADMIN_TOKEN}'})
        self.assertEqual(r.status_code, 200)
        r = self.client.get('/api/mobile/enroll-requests',
                            headers={'Authorization': f'Bearer {_ADMIN_TOKEN}'})
        self.assertEqual(len(r.get_json()['data']), 1)

    def test_modalities_public(self):
        r = self.client.get('/api/mobile/modalities')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()['data']), 9)


if __name__ == '__main__':
    unittest.main(verbosity=2)
