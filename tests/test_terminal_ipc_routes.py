"""IPC 多路由测试：机位应用之外，「清空端侧 PIN」走同一条带 token 的回环通道。"""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from sideUI.terminal import ipc


class TerminalIpcRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / 'ipc.json'
        self._patch = patch.object(ipc, 'IPC_PATH', self.path)
        self._patch.start()
        self.pin_calls = []

        def camera_handler(payload):
            return {'ok': True, 'applied': True, 'backend': payload.get('backend')}

        def pin_handler(payload):
            self.pin_calls.append(payload)
            return {'ok': True, 'applied': True, 'message': 'PIN 已清空'}

        self.server = ipc.CameraIpcServer(
            camera_handler, routes={'/admin/pin/reset': pin_handler})
        self.server.start()

    def tearDown(self):
        self.server.stop()
        self._patch.stop()

    def _post(self, path: str, token: str, payload: dict):
        body = json.dumps(payload).encode('utf-8')
        req = urllib.request.Request(
            f'http://127.0.0.1:{self.server.port}{path}', data=body,
            headers={'Content-Type': 'application/json', 'X-Caos-Ipc': token})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())

    def test_pin_route_returns_receipt(self):
        status, data = self._post('/admin/pin/reset', self.server.token, {'confirm': True})
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])
        self.assertEqual(self.pin_calls, [{'confirm': True}])

    def test_pin_route_still_requires_token(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post('/admin/pin/reset', 'wrong-token', {'confirm': True})
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(self.pin_calls, [])

    def test_unknown_route_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post('/admin/pin/reset/extra', self.server.token, {})
        self.assertEqual(ctx.exception.code, 404)

    def test_camera_route_still_works(self):
        status, data = self._post('/camera/apply', self.server.token,
                                  {'backend': 'usb', 'index': 1})
        self.assertEqual(status, 200)
        self.assertEqual(data['backend'], 'usb')


if __name__ == '__main__':
    unittest.main(verbosity=2)
