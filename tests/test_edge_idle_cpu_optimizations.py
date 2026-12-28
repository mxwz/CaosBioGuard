"""树莓派实机 profiling 驱动的边缘空闲 CPU 优化回归测试。

覆盖：
1. OpenCV 内部线程数限制（cv_threads 默认 1，0 保持原状，环境变量优先）。
2. FaceTracker 无目标时轻量检测按时间间隔节流，stop()/clear() 不重置冷却，跟踪态不受影响。
3. TrackingWorker 非跟踪态低频唤醒，收到 reseed 种子立即放行。
4. CameraStage.set_frame SIMD 颜色转换与免 copy QImage 像素颜色完全正确，预览节流生效。
"""
from __future__ import annotations

import time

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from sideUI.kiosk.workers import apply_cv_thread_limit
from sideUI.terminal.tracking import FaceTracker, TrackingWorker
from sideUI.terminal.widgets import CameraStage


@pytest.fixture(scope='module')
def qapp():
    import os
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    app = QApplication.instance() or QApplication([])
    yield app


def _noise_frame(seed: int = 7, h: int = 720, w: int = 1280) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(0, 255, (h, w, 3), dtype=np.uint8)


def test_apply_cv_thread_limit(monkeypatch):
    import cv2
    orig = cv2.getNumThreads()
    try:
        monkeypatch.delenv('CAOS_CV_THREADS', raising=False)
        # 默认限制为 1
        assert apply_cv_thread_limit(None) == 1
        # 配 0 表示保持当前值不变
        before = cv2.getNumThreads()
        assert apply_cv_thread_limit(type('C', (), {'get': lambda s, *a: '0'})()) == before
        # 环境变量优先
        monkeypatch.setenv('CAOS_CV_THREADS', '2')
        assert apply_cv_thread_limit(None) == 2
    finally:
        cv2.setNumThreads(orig)


def test_face_tracker_idle_detect_time_throttled_and_stop_preserves_cooldown(monkeypatch):
    tr = FaceTracker(scale=0.25, idle_detect_interval=1.0)
    calls = []
    monkeypatch.setattr(tr, '_detect', lambda gray: calls.append(1) or [])
    gray = np.ones((90, 160), dtype=np.uint8)

    t0 = time.monotonic()
    monkeypatch.setattr('sideUI.terminal.tracking.time.monotonic', lambda: t0)
    for _ in range(30):
        tr.track(gray, _noise_frame(3, 360, 640))
    assert len(calls) == 1, f'同一秒内不应重复跑轻量检测: {len(calls)}'

    # stop() / clear() 不得重置冷却时间戳（否则 faces=0 clear 后会绕过节流）
    tr.stop()
    monkeypatch.setattr('sideUI.terminal.tracking.time.monotonic', lambda: t0 + 0.5)
    for _ in range(10):
        tr.track(gray, _noise_frame(4, 360, 640))
    assert len(calls) == 1, 'stop() 后冷却期内的 track 不应触发新检测'

    # 跨过 1s 冷却后允许下一次检测
    monkeypatch.setattr('sideUI.terminal.tracking.time.monotonic', lambda: t0 + 1.05)
    tr.track(gray, _noise_frame(5, 360, 640))
    assert len(calls) == 2


def test_face_tracker_active_mode_not_throttled():
    tr = FaceTracker(scale=0.25, idle_detect_interval=10.0)
    frame = _noise_frame(9, 360, 640)
    gray = tr._prep(frame)
    assert tr._grab_template(gray, [80, 80, 120, 120])
    # 模拟无位移目标：连续 8 帧跟踪态都应执行模板匹配返回框，不受 idle_detect_interval=10 限制
    boxes = [tr.track(gray, frame) for _ in range(8)]
    assert all(b is not None for b in boxes)


def test_tracking_worker_idle_loop_gated_and_reseed_immediate():
    tw = TrackingWorker(scale=0.25, idle_loop_interval=0.5)
    prep_calls = []
    orig_prep = tw._tracker._prep
    tw._tracker._prep = lambda f: (prep_calls.append(1) or orig_prep(f))
    tw._tracker._detect = lambda gray: []  # 不触发真实 ONNX/Haar 模型
    tw.start(lambda box, seq, ts: None)
    try:
        frame = _noise_frame(11, 240, 320)
        for i in range(10):
            tw.push(frame, i, time.time())
        time.sleep(0.25)
        # 0.5s 空闲窗口内 _prep 只应跑 1 次（首次立即跑）
        assert len(prep_calls) == 1, f'空闲态 _prep 次数过多: {len(prep_calls)}'

        # 收到 reseed 种子立即放行处理，不等 idle_loop_interval
        before = len(prep_calls)
        tw.reseed([60, 60, 120, 120])
        tw.push(frame, 99, time.time())
        deadline = time.time() + 1.0
        while time.time() < deadline and len(prep_calls) == before:
            time.sleep(0.02)
        assert len(prep_calls) > before, 'reseed 后应立即处理帧而不是继续空闲节流'
    finally:
        tw.stop()
        if tw._thread is not None:
            tw._thread.join(timeout=2.0)


def test_camera_stage_set_frame_color_and_throttle(qapp):
    w = CameraStage()
    w.resize(400, 300)
    try:
        # 纯蓝 BGR (255, 0, 0) → 显示到屏幕应为纯蓝 RGB (0, 0, 255)
        blue_bgr = np.zeros((240, 320, 3), dtype=np.uint8)
        blue_bgr[:, :, 0] = 255
        w.set_frame(blue_bgr)
        assert w._pixmap is not None and not w._pixmap.isNull()
        px = w._pixmap.toImage().pixelColor(160, 120)
        assert (px.blue(), px.red(), px.green()) == (255, 0, 0), (px.red(), px.green(), px.blue())

        # 24fps 预览节流：无框无闪光且在间隔内第二次调用不重建 QPixmap
        pm1 = w._pixmap
        red_bgr = np.zeros((240, 320, 3), dtype=np.uint8)
        red_bgr[:, :, 2] = 255
        w.set_frame(red_bgr)
        assert w._pixmap is pm1, '节流窗口内的重复帧不应重复生成 QPixmap'

        # 有检测框时不被预览节流拦截（框即时跟随）
        w.set_detection([10, 10, 100, 100])
        w.set_frame(red_bgr)
        assert w._pixmap is not pm1, '有检测框时 set_frame 不应被节流'
        px2 = w._pixmap.toImage().pixelColor(160, 120)
        assert (px2.red(), px2.blue()) == (255, 0), (px2.red(), px2.blue())
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()
