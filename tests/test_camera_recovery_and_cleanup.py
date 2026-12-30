"""摄像头抢占后自动恢复、Picamera2 半初始化泄漏清理、管理台真预览与云端演示态回归测试。

全部离线替身，不打开任何真实摄像头/串口设备。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np  # noqa: E402
from PySide6.QtCore import QObject, QRect, Signal  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from sideUI.kiosk import camera as camera_mod  # noqa: E402
from sideUI.terminal.admin import AdminConsole  # noqa: E402
from sideUI.terminal.camera import CameraOption  # noqa: E402
from sideUI.terminal.config import TerminalConfig  # noqa: E402
from sideUI.terminal.shell import TerminalWindow  # noqa: E402


# ========================================================================
# 1. Picamera2 半初始化清理与 CSISource 释放
# ========================================================================

class _FakeCm:
    def __init__(self):
        self._lock = threading.RLock()
        self.cameras = {}
        self.running = False
        self.thread = None

    def add(self, index, cam):
        with self._lock:
            self.cameras[index] = cam
            if not self.running:
                self.running = True
                self.thread = threading.Thread(target=self._loop, daemon=True)
                self.thread.start()

    def _loop(self):
        while self.running:
            time.sleep(0.02)


class _FakeLibcam:
    def __init__(self):
        self.released = False

    def release(self):
        self.released = True


class _FakePicamera2:
    """忠实复刻上游 Picamera2 缺陷的替身：__init__ 先 _cm.add 再抛错，close 见 is_open=False 直接返回。"""

    _cm = _FakeCm()
    fail_stage = ''  # '' | 'init' | 'configure'
    fail_stop = False

    def __init__(self, camera_num=0):
        self.camera_idx = camera_num
        self._cm = type(self)._cm
        self.is_open = False
        self.started = False
        self._closed = False
        r, w = os.pipe()
        self.notifyme_r = r
        self.notifyme_w = w
        self.notifymeread = os.fdopen(r, 'rb')
        self.camera = _FakeLibcam()
        self._cm.add(camera_num, self)
        self.close_calls = 0
        if type(self).fail_stage == 'init':
            raise RuntimeError('Camera __init__ sequence did not complete.')

    def create_preview_configuration(self, main=None):
        return {'main': main}

    def configure(self, cfg):
        if type(self).fail_stage == 'configure':
            raise RuntimeError('configure failed')
        self.config = cfg

    def start(self):
        self.started = True
        self.is_open = True

    def stop(self):
        self.started = False
        if type(self).fail_stop:
            raise RuntimeError('stop boom')

    def capture_array(self, name):
        return np.zeros((480, 640, 3), dtype=np.uint8)

    def close(self):
        self.close_calls += 1
        if not self.is_open:
            return  # 上游真实行为：半成品直接 return！
        self.stop()
        if self.camera is not None:
            self.camera.release()
        if self.is_open:
            self.is_open = False
            # 注意：上游 cleanup 用 del，不做身份检查；这里模拟仅当仍存在时删
            if self.camera_idx in self._cm.cameras:
                del self._cm.cameras[self.camera_idx]
        if self.notifymeread is not None and not self.notifymeread.closed:
            self.notifymeread.close()


class PicameraCleanupTests(unittest.TestCase):
    def setUp(self):
        _FakePicamera2._cm = _FakeCm()
        _FakePicamera2.fail_stage = ''
        _FakePicamera2.fail_stop = False

    def _patch_picam(self):
        fake_mod = types.SimpleNamespace(Picamera2=_FakePicamera2)
        return patch.dict(sys.modules, {'picamera2': fake_mod})

    def test_failed_picam2_init_cleans_global_registry_and_pipes(self):
        _FakePicamera2.fail_stage = 'init'
        cm = _FakePicamera2._cm
        with self._patch_picam():
            with self.assertRaises(RuntimeError):
                camera_mod.CSISource(1280, 720, color='rgb')
            time.sleep(0.05)
            # 全局注册表必须被清干净，listen 线程也应停掉，不能一直非空泄漏
            self.assertEqual(cm.cameras, {})
            self.assertFalse(cm.running)
            if cm.thread is not None:
                cm.thread.join(timeout=2.0)
            self.assertFalse(cm.thread.is_alive())

    def test_configure_failure_disposes_opened_picam_and_isolates_neighbor(self):
        _FakePicamera2.fail_stage = 'configure'
        cm = _FakePicamera2._cm
        # 预先放一个“邻居”有效对象，确认清理只动本次新建的实例
        neighbor = SimpleNamespace(is_open=True, camera=MagicMock())
        cm.cameras[7] = neighbor
        with self._patch_picam():
            with patch.object(time, 'sleep', return_value=None):
                with self.assertRaises(RuntimeError):
                    camera_mod.CSISource(1280, 720, color='auto')
            self.assertNotIn(0, cm.cameras)
            self.assertIs(cm.cameras.get(7), neighbor)

    def test_release_idempotent_and_stop_error_still_closes(self):
        _FakePicamera2.fail_stop = True
        with self._patch_picam(), patch.object(time, 'sleep', return_value=None):
            src = camera_mod.CSISource(640, 480, color='auto')
            picam = src._picam
            # release 里 _dispose_picam 也会调用 close；把 is_open 设为 True 让 close 正常走完
            src.release()
            src.release()  # 二次 release 必须无异常、无副作用
            self.assertIsNone(src._picam)
            self.assertNotIn(0, _FakePicamera2._cm.cameras)
            self.assertIsNone(picam.camera)
            self.assertIsNone(picam.notifymeread)
            self.assertIsNone(picam.notifyme_w)

    def test_open_camera_auto_does_not_try_csi_twice_on_failure(self):
        with patch.object(camera_mod, 'IS_LINUX', True), \
                patch.object(camera_mod, '_picamera2_available', return_value=True), \
                patch.object(camera_mod, 'real_video_devices', return_value=[]), \
                patch.object(camera_mod, 'CSISource', side_effect=RuntimeError('busy')) as m_csi, \
                patch.object(camera_mod, 'CVSource', side_effect=RuntimeError('no usb')):
            with self.assertRaises(Exception):
                camera_mod.open_camera(backend='auto', index=0)
        self.assertEqual(m_csi.call_count, 1)


# ========================================================================
# 2. TerminalWindow 演示兜底状态与自动恢复
# ========================================================================

class _FakeDemoWorker(QObject):
    frameReady = Signal(object)
    statusChanged = Signal(str, bool)
    finished = Signal()

    def __init__(self, *a, **kw):
        super().__init__()
        self.running = False
        self.stopped = False

    def start(self):
        self.running = True

    def stop(self):
        self.running = False
        self.stopped = True

    def wait(self, ms=None):
        return True

    def isRunning(self):
        return self.running

    def isFinished(self):
        return not self.running


class _FakeCameraWorker(QObject):
    frameReady = Signal(object)
    statusChanged = Signal(str, bool)
    finished = Signal()

    def __init__(self, index=0, config=None, **kw):
        super().__init__()
        self.index = index
        self.config = config
        self.running = False
        self.detected = True
        self.info = None

    def start(self):
        self.running = True

    def stop(self):
        self.running = False

    def wait(self, ms=None):
        return True

    def isRunning(self):
        return self.running

    def isFinished(self):
        return not self.running


class TerminalCameraRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from PySide6.QtCore import QEvent
        self._QEvent = QEvent
        self._tmp = tempfile.TemporaryDirectory()
        self.config = TerminalConfig(Path(self._tmp.name) / 'config.ini')
        self._p_cam = patch('sideUI.terminal.shell.CameraWorker', _FakeCameraWorker)
        self._p_demo = patch('sideUI.terminal.shell.DemoStreamWorker', _FakeDemoWorker)
        self._p_cam.start()
        self._p_demo.start()
        self.windows = []

    def tearDown(self):
        for w in self.windows:
            w._shutting_down = True
            w.close()
            w._stop_demo_worker(200)
            w._stop_camera_worker(200)
            for th in list(getattr(w, '_retired_threads', set())):
                th.finished.disconnect()
            w._retired_threads.clear()
            w.deleteLater()
        self.windows.clear()
        self.app.sendPostedEvents(None, self._QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self._p_demo.stop()
        self._p_cam.stop()
        self._tmp.cleanup()

    def _window(self):
        class Screen:
            def availableGeometry(self):
                return QRect(0, 0, 1440, 900)

        with patch.object(QGuiApplication, 'primaryScreen', return_value=Screen()):
            w = TerminalWindow(self.config, layout='stage', exposure='hidden', preview=True)
        w._inference = MagicMock()
        w._live_feed = MagicMock()
        w._camera_retry_timer.stop()
        w.show()
        self.app.processEvents()
        self.windows.append(w)
        return w

    def test_demo_status_never_marks_green_and_demo_frames_skip_inference(self):
        w = self._window()
        w._start_demo()
        self.assertIsNotNone(w._demo)
        self.assertFalse(w.view._camera_ok, '演示流绝不能把摄像头状态点标绿')
        self.assertIsNone(w._last_frame, '演示帧不能写进人脸比对用 _last_frame')
        w.view.set_frame = MagicMock()
        with patch.object(w._tracker, 'push') as m_push:
            w._demo.frameReady.emit(np.zeros((480, 640, 3), dtype=np.uint8))
            m_push.assert_not_called()
        self.assertIsNone(w._last_frame)
        w._inference.submit.assert_not_called()
        w.view.set_frame.assert_called()
        self.assertEqual(w._live_feed.set_mode.call_args[0][0], 'demo')

    def test_retry_keeps_demo_until_first_real_frame_and_recovers(self):
        w = self._window()
        w.preview = False
        w._start_demo()
        demo_before = w._demo
        self.assertIsNotNone(demo_before)

        # 触发到期重试：demo 必须先继续垫场，不能先杀 demo 造成黑屏
        w._camera_next_retry_ts = 0.0
        with patch('sideUI.terminal.shell.CameraWorker', _FakeCameraWorker):
            w._tick_camera_retry()
        self.assertIsNotNone(w._camera)
        first_cam = w._camera
        self.assertTrue(first_cam.isRunning())
        self.assertIs(w._demo, demo_before, '后台重试尚未成功前不能撤掉演示画面')

        # 第一次后台尝试失败：demo 依然保留，且安排退避重试
        with patch('sideUI.terminal.shell.CameraWorker', _FakeCameraWorker):
            first_cam.statusChanged.emit('摄像头不可用: Pipeline handler in use by another process', False)
        self.assertIsNone(w._camera)
        self.assertIs(w._demo, demo_before, '重试失败时绝不能把现有演示流杀掉重来')
        self.assertFalse(w.view._camera_ok)
        self.assertGreater(w._camera_next_retry_ts, time.time() + 2.0)

        # 第二次尝试：先发出连接成功，但尚未出帧，demo 仍保留防闪黑；首帧到达后才撤 demo
        w._camera_next_retry_ts = 0.0
        with patch('sideUI.terminal.shell.CameraWorker', _FakeCameraWorker):
            w._recover_camera_step(force=True)
        second_cam = w._camera
        self.assertIsNotNone(second_cam)
        second_cam.info = SimpleNamespace(backend='csi')
        second_cam.statusChanged.emit('摄像头已连接 · csi', True)
        self.assertEqual(w._camera_key, ('csi', 0))
        self.assertIs(w._demo, demo_before)
        real_frame = np.full((480, 640, 3), 123, dtype=np.uint8)
        second_cam.frameReady.emit(real_frame)
        self.assertIsNone(w._demo, '第一帧真实画面到达后必须退出演示流')
        self.assertTrue(w.view._camera_ok)
        self.assertIs(w._last_frame, real_frame)
        w._inference.submit.assert_called()
        self.assertEqual(w._live_feed.set_mode.call_args[0][0], 'live')

    def test_recovery_respects_admin_suspended_preview_and_probe_locks(self):
        w = self._window()
        w.preview = False
        w._start_demo()
        self.assertIsNotNone(w._demo)

        # 1) 管理台挂起（_suspended=True）时不抢设备
        w._suspended = True
        w._camera_next_retry_ts = 0.0
        with patch('sideUI.terminal.shell.CameraWorker') as m_cam:
            w._recover_camera_step(force=True)
            m_cam.assert_not_called()
        w._suspended = False

        # 2) 管理台开着独立预览线程时不抢设备
        w.console._cam_preview = MagicMock()
        with patch('sideUI.terminal.shell.CameraWorker') as m_cam:
            w._recover_camera_step(force=True)
            m_cam.assert_not_called()
        w.console._cam_preview = None

        # 3) 管理台界面在前台时不抢设备
        w.stack.setCurrentWidget(w.console)
        with patch('sideUI.terminal.shell.CameraWorker') as m_cam:
            w._recover_camera_step(force=True)
            m_cam.assert_not_called()
        w.stack.setCurrentIndex(0)

    def test_leave_admin_after_demo_still_tries_real_camera(self):
        w = self._window()
        w.preview = False
        w._admin_camera_mode = 'demo'
        with patch.object(w, '_restart_camera') as m_restart, \
                patch.object(w, '_start_demo') as m_demo:
            w._resume_camera_after_admin()
        m_restart.assert_called_once()
        m_demo.assert_not_called()
        args = m_restart.call_args[0]
        self.assertIn(args[0], ('csi', 'usb'))

    def test_light_standby_wake_triggers_immediate_recovery_attempt(self):
        w = self._window()
        w.preview = False
        w._start_demo()
        self.assertIsNotNone(w._demo)
        with patch.object(w, '_recover_camera_step') as m_step:
            w._exit_standby('test wake')
        m_step.assert_called_with(force=True)


# ========================================================================
# 3. 管理台摄像头机位预览与 active key 解析
# ========================================================================

class _CfgAuto:
    def __init__(self, backend='auto', index=0):
        self._backend = backend
        self._index = str(index)

    def get(self, sec, key, default=None):
        if (sec, key) == ('Camera', 'backend'):
            return self._backend
        return default

    def get_int(self, sec, key, default=0):
        if (sec, key) == ('Camera', 'index'):
            return int(self._index)
        return default


class AdminCameraSelectionTests(unittest.TestCase):
    def test_active_camera_key_auto_resolves_csi_on_csi_only_linux(self):
        stub = SimpleNamespace(config=_CfgAuto('auto', 0))
        with patch('platform_utils.IS_LINUX', True), \
                patch('sideUI.kiosk.camera._picamera2_available', return_value=True), \
                patch('sideUI.kiosk.camera.real_video_devices', return_value=[]):
            self.assertEqual(AdminConsole._active_camera_key(stub), ('csi', 0))
        # provider 注入优先
        stub.camera_key_provider = lambda: ('csi', 0)
        self.assertEqual(AdminConsole._active_camera_key(stub), ('csi', 0))

    def test_selected_option_opens_real_preview_when_main_stream_stopped(self):
        app = QApplication.instance() or QApplication([])
        opt = CameraOption('csi', 0, 'CSI 摄像头', 'picamera2')
        calls = []

        def make_worker(option, w, h, parent=None):
            m = MagicMock()
            m.option = option
            calls.append(option.key)
            return m

        stub = SimpleNamespace(
            _cam_preview_active=False,
            _cam_preview=None,
            _hardware_live=True,
            _enroll_host=None,
            _frame=None,
            camera_combo=MagicMock(),
            cam_preview=MagicMock(),
            camera_preview_pill=MagicMock(),
            camera_hint=MagicMock(),
            _active_camera_key=lambda: ('csi', 0),
            _main_stream_running=lambda: False,
            _on_camera_frame=lambda *a: None,
            _on_camera_preview_status=lambda *a: None,
            _stop_camera_preview=lambda: setattr(stub, '_cam_preview', None),
        )
        stub.camera_combo.itemData.return_value = opt
        try:
            with patch('sideUI.terminal.admin.CameraPreviewWorker', side_effect=make_worker):
                AdminConsole._on_camera_selected(stub, 0)
            self.assertEqual(calls, [('csi', 0)],
                             '主视频流未在采集时，即使选中当前机位也应独立打开真实预览而不是借黑帧')
            self.assertIsNotNone(stub._cam_preview)
            # 对照：主视频流真在采集时才走借用主帧分支，不另开 worker
            calls.clear()
            stub._cam_preview = None
            stub._main_stream_running = lambda: True
            with patch('sideUI.terminal.admin.CameraPreviewWorker', side_effect=make_worker):
                AdminConsole._on_camera_selected(stub, 0)
            self.assertEqual(calls, [])
            self.assertIsNone(stub._cam_preview)
            self.assertTrue(stub._cam_preview_active)
        finally:
            app.processEvents()


# ========================================================================
# 4. Web 边缘机位接口在演示兜底时的行为
# ========================================================================

class EdgeCameraDemoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.secret = 'edge-secret'

    def _app(self, camera=None):
        from flask import Flask
        from web_admin.edge_camera import create_edge_camera_blueprint
        app = Flask(__name__)
        cfg = SimpleNamespace(
            get_section=lambda name: dict(camera or {'backend': 'auto', 'index': '0'})
            if name == 'Camera' else {},
            get_web_admin_config=lambda: {})
        app.register_blueprint(create_edge_camera_blueprint(cfg, self.tmp))
        return app

    def _headers(self, target):
        from biometrics.sync import sync_auth_headers
        return sync_auth_headers(self.secret, 'GET', target, b'')

    def test_demo_mode_probes_real_csi_and_serves_device_preview_snapshot(self):
        live = self.tmp / 'dd' / 'live'
        live.mkdir(parents=True)
        (live / 'active.json').write_text(json.dumps({
            'backend': 'csi', 'index': 0, 'mode': 'demo', 'ts': time.time(),
            'width': 1280, 'height': 720,
        }), encoding='utf-8')
        app = self._app({'backend': 'auto', 'index': '0'})
        client = app.test_client()
        fake_option = SimpleNamespace(backend='csi', index=0, label='CSI 摄像头', detail='picamera2')
        captured = {}

        def fake_probe(max_index=4, skip=(), skip_backends=()):
            captured['skip'] = tuple(skip)
            captured['skip_backends'] = tuple(skip_backends)
            return [fake_option]

        with patch.dict(os.environ, {'CAOS_SYNC_HMAC_SECRET': self.secret}), \
                patch('sideUI.terminal.camera.probe_camera_options', side_effect=fake_probe):
            target = '/api/edge/cameras'
            data = client.get(target, headers=self._headers(target)).get_json()

        self.assertTrue(data['demo'])
        self.assertEqual(data['mode'], 'demo')
        self.assertEqual(captured['skip'], ())
        self.assertEqual(captured['skip_backends'], (),
                         '演示兜底时摄像头空闲，绝不能跳过 CSI 导致探测为空')
        self.assertTrue(any(c['active'] and c['backend'] == 'csi' for c in data['cameras']))

        # demo 模式没有 active.jpg，但当前机位快照应回退到设备临时抓帧（200）
        fake_src = MagicMock()
        fake_src.read.return_value = np.full((480, 640, 3), 80, dtype=np.uint8)
        with patch.dict(os.environ, {'CAOS_SYNC_HMAC_SECRET': self.secret}), \
                patch('sideUI.kiosk.camera.open_camera', return_value=fake_src):
            t = '/api/edge/cameras/snapshot?key=csi:0'
            shot = client.get(t, headers=self._headers(t))
        self.assertEqual(shot.status_code, 200)
        self.assertEqual(shot.mimetype, 'image/jpeg')
        self.assertEqual(shot.headers.get('X-Camera-Source'), 'preview')

    def test_demo_mode_apply_same_params_not_short_circuited(self):
        live = self.tmp / 'dd' / 'live'
        live.mkdir(parents=True)
        (live / 'active.json').write_text(json.dumps({
            'backend': 'csi', 'index': 0, 'mode': 'demo', 'ts': time.time(),
        }), encoding='utf-8')
        app = self._app({'backend': 'csi', 'index': '0', 'width': '1280', 'height': '720'})
        client = app.test_client()
        body = json.dumps({'backend': 'csi', 'index': 0}).encode('utf-8')
        from biometrics.sync import sync_auth_headers
        headers = sync_auth_headers(self.secret, 'POST', '/api/edge/cameras/apply', body)
        with patch.dict(os.environ, {'CAOS_SYNC_HMAC_SECRET': self.secret}), \
                patch('web_admin.edge_auth.ipc_post',
                      return_value={'ok': True, 'applied': True, 'message': '已重启真实采集'}) as m_post:
            resp = client.post('/api/edge/cameras/apply', data=body,
                               content_type='application/json', headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()['applied'])
        m_post.assert_called_once()


if __name__ == '__main__':
    unittest.main(verbosity=2)
