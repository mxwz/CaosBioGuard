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
        self.written: dict = {}

    def get_section(self, name):
        if name == 'Camera':
            return dict(self._camera)
        return {}

    def set_section(self, name, values):
        self.written[name] = dict(values)

    def get_web_admin_config(self):
        return {}


def _make_app(base_dir: Path, camera: dict) -> Flask:
    from web_admin.edge_camera import create_edge_camera_blueprint
    app = Flask(__name__)
    cfg = _Cfg(camera)
    app.register_blueprint(create_edge_camera_blueprint(cfg, base_dir))
    app.extensions['caos_test_cfg'] = cfg
    return app


def _sign(secret: str, body: bytes = b'', method: str = 'GET',
          target: str = '/api/edge/cameras'):
    from biometrics.sync import sync_auth_headers
    return sync_auth_headers(secret, method, target, body)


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
        self.assertFalse(data['ipc'])

    def test_list_marks_probed_active(self):
        options = [
            type('O', (), {'backend': 'usb', 'index': 0, 'label': 'USB #0', 'detail': 'AUTO'}),
            type('O', (), {'backend': 'usb', 'index': 1, 'label': 'USB #1', 'detail': 'AUTO'}),
        ]
        with self._auth_env(), patch(
                'sideUI.terminal.camera.probe_camera_options', return_value=options):
            resp = self.client.get('/api/edge/cameras?refresh=1',
                                   headers=_sign(self.secret, target='/api/edge/cameras?refresh=1'))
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
                                   headers=_sign(self.secret, target='/api/edge/cameras/snapshot?key=usb:1'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, 'image/jpeg')
        self.assertEqual(resp.headers.get('X-Camera-Source'), 'live')
        self.assertEqual(resp.data, b'\xff\xd8fakejpeg')

    def test_snapshot_503_when_terminal_not_publishing(self):
        with self._auth_env():
            resp = self.client.get('/api/edge/cameras/snapshot?key=usb:1',
                                   headers=_sign(self.secret, target='/api/edge/cameras/snapshot?key=usb:1'))
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json()['ok'], False)

    def test_demo_mode_reported_and_has_no_snapshot(self):
        """演示版默认播内置动画：云端要知道"这是演示"，不能补一条假的"使用中"。"""
        live = self.tmp / 'dd' / 'live'
        live.mkdir(parents=True, exist_ok=True)
        (live / 'active.json').write_text(json.dumps(
            {'backend': 'demo', 'index': 0, 'mode': 'demo', 'ts': time.time()}),
            encoding='utf-8')
        with self._auth_env(), patch(
                'sideUI.terminal.camera.probe_camera_options', return_value=[]):
            resp = self.client.get('/api/edge/cameras', headers=_sign(self.secret))
            shot = self.client.get('/api/edge/cameras/snapshot?key=demo:0',
                                   headers=_sign(self.secret, target='/api/edge/cameras/snapshot?key=demo:0'))
        data = resp.get_json()
        self.assertEqual(data['mode'], 'demo')
        self.assertTrue(data['demo'])
        self.assertEqual(data['active'], {'backend': 'demo', 'index': 0})
        self.assertEqual(data['cameras'], [])
        self.assertEqual(shot.status_code, 503)

    # ------------------------------------------------------------ 远程应用机位
    def _apply(self, payload: dict, secret: str = None):
        body = json.dumps(payload).encode('utf-8')
        return self.client.post('/api/edge/cameras/apply', data=body,
                                content_type='application/json',
                                headers=_sign(secret or self.secret, body,
                                              method='POST', target='/api/edge/cameras/apply'))

    def test_apply_same_camera_is_idempotent(self):
        with self._auth_env():
            resp = self._apply({'backend': 'usb', 'index': 1})
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data['ok'])
        self.assertFalse(data['applied'])
        self.assertEqual(self.app.extensions['caos_test_cfg'].written, {})

    def test_apply_rejected_when_endpoint_offline(self):
        """端侧界面不在线：直接拒绝，配置一个字节都不改，也不再下发命令文件。"""
        with self._auth_env():
            resp = self._apply({'backend': 'usb', 'index': 0})
        data = resp.get_json()
        self.assertEqual(resp.status_code, 409)
        self.assertFalse(data['ok'])
        self.assertFalse(data['pending'])
        self.assertEqual(data['transport'], 'none')
        cfg = self.app.extensions['caos_test_cfg']
        self.assertEqual(cfg.written, {})
        live = self.tmp / 'dd' / 'live'
        self.assertFalse((live / 'camera_command.json').exists())

    def test_apply_prefers_terminal_ipc_without_writing_config(self):
        """终端起了本机 IPC 时：一次请求拿到确定回执，配置由终端写，后台不再落盘。"""
        from sideUI.terminal import ipc as terminal_ipc
        live = self.tmp / 'dd' / 'live'
        live.mkdir(parents=True, exist_ok=True)
        applied = []

        def handler(payload):
            applied.append(payload)
            return {'ok': True, 'applied': True, 'message': '已切换到 usb #2'}

        server = terminal_ipc.CameraIpcServer(handler)
        with patch.object(terminal_ipc, 'IPC_PATH', live / 'ipc.json'):
            server.start()
            try:
                with self._auth_env():
                    resp = self._apply({'backend': 'usb', 'index': 2})
            finally:
                server.stop()
        data = resp.get_json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['transport'], 'ipc')
        self.assertTrue(data['applied'])
        self.assertFalse(data['pending'])
        self.assertEqual(applied, [{'backend': 'usb', 'index': 2,
                                    'width': 1280, 'height': 720}])
        self.assertEqual(self.app.extensions['caos_test_cfg'].written, {})

    def test_apply_resolution_change_restarts_even_same_camera(self):
        """只改分辨率也要让端侧重启采集；默认沿用当前 1280x720。"""
        from sideUI.terminal import ipc as terminal_ipc
        live = self.tmp / 'dd' / 'live'
        live.mkdir(parents=True, exist_ok=True)
        applied = []

        def handler(payload):
            applied.append(payload)
            return {'ok': True, 'applied': True, 'message': '已应用 960x540'}

        server = terminal_ipc.CameraIpcServer(handler)
        with patch.object(terminal_ipc, 'IPC_PATH', live / 'ipc.json'):
            server.start()
            try:
                with self._auth_env():
                    resp = self._apply({'backend': 'usb', 'index': 1,
                                        'width': 960, 'height': 540})
            finally:
                server.stop()
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data['ok'])
        self.assertTrue(data['applied'])
        self.assertEqual(applied, [{'backend': 'usb', 'index': 1,
                                    'width': 960, 'height': 540}])
        self.assertEqual(data['camera']['width'], 960)
        self.assertEqual(data['camera']['height'], 540)

    def test_apply_rejects_unsupported_resolution(self):
        with self._auth_env():
            resp = self._apply({'backend': 'usb', 'index': 1,
                                'width': 1024, 'height': 768})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()['ok'])

    def test_list_reports_resolution(self):
        with self._auth_env(), patch(
                'sideUI.terminal.camera.probe_camera_options', return_value=[]):
            resp = self.client.get('/api/edge/cameras', headers=_sign(self.secret))
        data = resp.get_json()
        self.assertEqual(data['resolution'], {'width': 1280, 'height': 720})
        self.assertIn({'width': 640, 'height': 480}, data['resolutions'])

    def test_list_reports_ipc_transport_when_terminal_alive(self):
        """终端起了 IPC 时，机位列表会带 ipc=true，界面据此显示"本机直连"。"""
        from sideUI.terminal import ipc as terminal_ipc
        live = self.tmp / 'dd' / 'live'
        live.mkdir(parents=True, exist_ok=True)
        server = terminal_ipc.CameraIpcServer(lambda payload: {'ok': True})
        with patch.object(terminal_ipc, 'IPC_PATH', live / 'ipc.json'), \
                patch('sideUI.terminal.camera.probe_camera_options', return_value=[]):
            server.start()
            try:
                with self._auth_env():
                    data = self.client.get('/api/edge/cameras',
                                           headers=_sign(self.secret)).get_json()
            finally:
                server.stop()
        self.assertTrue(data['ipc'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
