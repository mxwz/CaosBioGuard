"""边缘安全服务测试：鉴权、显式确认、端侧离线时拒绝且不改任何东西。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from sideUI.terminal import ipc
from web_admin.edge_security import create_edge_security_blueprint


class _Config:
    """只回答边缘服务用到的两个问题。"""

    def __init__(self, token: str = 'sync-token'):
        self.token = token

    def get_section(self, name):
        return {}

    def get_web_admin_config(self):
        return {'token': self.token}


class EdgeSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / 'dd' / 'live').mkdir(parents=True)
        self.iopath = self.tmp / 'dd' / 'live' / 'ipc.json'
        self._patch = patch.object(ipc, 'IPC_PATH', self.iopath)
        self._patch.start()

        app = Flask(__name__)
        app.register_blueprint(create_edge_security_blueprint(_Config(), self.tmp))
        self.client = app.test_client()
        self.headers = {'Authorization': 'Bearer sync-token'}

    def tearDown(self):
        self._patch.stop()

    def _post(self, body, headers=None):
        return self.client.post('/api/edge/security/pin-reset',
                                data=json.dumps(body),
                                headers=self.headers if headers is None else headers,
                                content_type='application/json')

    def test_unauthorized(self):
        resp = self._post({'confirm': True}, headers={})
        self.assertEqual(resp.status_code, 401)

    def test_confirm_required(self):
        resp = self._post({})
        self.assertEqual(resp.status_code, 400)

    def test_offline_terminal_is_rejected(self):
        resp = self._post({'confirm': True})
        self.assertEqual(resp.status_code, 409)
        self.assertFalse(resp.get_json()['ok'])

    def test_executes_when_terminal_ipc_alive(self):
        calls = []

        def pin_handler(payload):
            calls.append(payload)
            return {'ok': True, 'applied': True, 'message': '端侧管理员 PIN 已清空'}

        server = ipc.CameraIpcServer(lambda payload: {'ok': True},
                                     routes={'/admin/pin/reset': pin_handler})
        server.start()
        try:
            resp = self._post({'confirm': True})
            self.assertEqual(resp.status_code, 200)
            payload = resp.get_json()
            self.assertTrue(payload['ok'])
            self.assertIn('PIN', payload['message'])
            self.assertEqual(calls, [{'confirm': True}])
        finally:
            server.stop()


if __name__ == '__main__':
    unittest.main(verbosity=2)
