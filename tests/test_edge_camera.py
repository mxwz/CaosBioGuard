"""边缘机位只读服务测试：鉴权、机位列表、当前机位快照。

不碰真实摄像头：探测器被替换成空实现，"当前机位"快照走终端写出的
``dd/live/active.jpg``，正好验证云端拿到的是识别正在用的那一路画面。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask


class _Cfg:
    def __init__(self, camera: dict):
        self._camera = camera

    def get_section(self, name):
        if name == 'Camera':
            return dict(self._camera)
        return {}

    def get_web_admin_config(self):
        return {}


def _make_app(base_dir: Path, camera: dict) -> Flask:
    from web_admin.edge_camera import create_edge_camera_blueprint
    app = Flask(__name__)
    app.register_blueprint(create_edge_camera_blueprint(_Cfg(camera), base_dir))
    return app


def _sign(secret: str, body: bytes = b''):
    ts = str(int(time.time()))
    digest = hmac.new(secret.encode(), ts.encode() + b'.' + body, hashlib.sha256).hexdigest()
    return {'X-Sync-Timestamp': ts, 'X-Sync-Signature': digest}


class EdgeCameraTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.app = _make_app(self.tmp, {'backend': 'usb', 'index': '1'})
        self.client = self.app.test_client()
        self.secret = 'edge-secret'

    def _auth_env(self):
        return patch.dict(os.environ, {'CAOS_SYNC_HMAC_SECRET': self.secret})

    def test_requires_auth(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CAOS_SYNC_HMAC_SECRET', None)
            os.environ.pop('CAOS_SYNC_TOKEN', None)
            resp = self.client.get('/api/edge/cameras')
        self.assertEqual(resp.status_code, 401)

    def test_list_includes_active_even_when_probe_empty(self):
        with self._auth_env(), patch(
                'sideUI.terminal.camera.probe_camera_options', return_value=[]):
            resp = self.client.get('/api/edge/cameras', headers=_sign(self.secret))
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['active'], {'backend': 'usb', 'index': 1})
        # 正在用的那台被终端独占、探测不到时也要补一条，云端才不会以为设备丢了
        self.assertEqual(len(data['cameras']), 1)
        self.assertTrue(data['cameras'][0]['active'])
        self.assertTrue(data['cameras'][0]['inferred'])

    def test_list_marks_probed_active(self):
        options = [
            type('O', (), {'backend': 'usb', 'index': 0, 'label': 'USB #0', 'detail': 'AUTO'}),
            type('O', (), {'backend': 'usb', 'index': 1, 'label': 'USB #1', 'detail': 'AUTO'}),
        ]
        with self._auth_env(), patch(
                'sideUI.terminal.camera.probe_camera_options', return_value=options):
            resp = self.client.get('/api/edge/cameras?refresh=1', headers=_sign(self.secret))
        data = resp.get_json()
        self.assertEqual(len(data['cameras']), 2)
        self.assertFalse(data['cameras'][0]['active'])
        self.assertTrue(data['cameras'][1]['active'])

    def test_snapshot_serves_terminal_frame_for_active_camera(self):
        live = self.tmp / 'dd' / 'live'
        live.mkdir(parents=True)
        (live / 'active.jpg').write_bytes(b'\xff\xd8fakejpeg')
        (live / 'active.json').write_text(json.dumps({'backend': 'usb', 'index': 1,
                                                     'ts': time.time()}), encoding='utf-8')
        with self._auth_env():
            resp = self.client.get('/api/edge/cameras/snapshot?key=usb:1',
                                   headers=_sign(self.secret))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, 'image/jpeg')
        self.assertEqual(resp.headers.get('X-Camera-Source'), 'live')
        self.assertEqual(resp.data, b'\xff\xd8fakejpeg')

    def test_snapshot_503_when_terminal_not_publishing(self):
        with self._auth_env():
            resp = self.client.get('/api/edge/cameras/snapshot?key=usb:1',
                                   headers=_sign(self.secret))
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json()['ok'], False)


if __name__ == '__main__':
    unittest.main(verbosity=2)
