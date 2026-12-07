"""终端本机 IPC 测试：token 校验、回执内容、ipc.json 发布与清理。

不起 Qt，只测 IPC 服务本身——它跑在终端进程里的一个后台线程，与 UI 无关。
"""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from sideUI.terminal import ipc


class TerminalIpcTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / 'ipc.json'
        self._patch = patch.object(ipc, 'IPC_PATH', self.path)
        self._patch.start()
        self.calls = []

        def handler(payload):
            self.calls.append(payload)
            return {'ok': True, 'applied': True, 'message': '已切换到 usb #1',
                    'backend': payload.get('backend'), 'index': payload.get('index')}

        self.server = ipc.CameraIpcServer(handler)
        self.server.start()

    def tearDown(self):
        self.server.stop()
        self._patch.stop()

    def _post(self, token: str, payload: dict):
        body = json.dumps(payload).encode('utf-8')
        req = urllib.request.Request(
            f'http://127.0.0.1:{self.server.port}/camera/apply', data=body,
            headers={'Content-Type': 'application/json', 'X-Caos-Ipc': token})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())

    def test_publishes_discovery_file(self):
        data = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(data['port'], self.server.port)
        self.assertEqual(data['token'], self.server.token)
        self.assertGreater(data['port'], 0)

    def test_ping(self):
        with urllib.request.urlopen(
                f'http://127.0.0.1:{self.server.port}/ping', timeout=5) as resp:
            data = json.loads(resp.read())
        self.assertEqual(data['service'], 'caos-terminal-ipc')

    def test_apply_returns_receipt_synchronously(self):
        status, data = self._post(self.server.token, {'backend': 'usb', 'index': 1})
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])
        self.assertTrue(data['applied'])
        self.assertEqual(self.calls, [{'backend': 'usb', 'index': 1}])

    def test_rejects_bad_token(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post('wrong-token', {'backend': 'usb', 'index': 1})
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(self.calls, [])

    def test_stop_removes_discovery_file(self):
        self.server.stop()
        self.assertFalse(self.path.exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
