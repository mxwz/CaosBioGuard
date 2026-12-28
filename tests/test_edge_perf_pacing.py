# -*- coding: utf-8 -*-
"""边缘端推理资源治理回归测试（v0.10.19-dev 树莓派实测驱动）：
1. FaceEngine 默认只加载 detection + recognition（不再陪跑 genderage/2d106/3d68），支持 CAOS_FACE_MODULES 覆盖与老版本回退；
2. InferenceWorker 工作线程侧节流：队列长度 1 时慢推理也不背靠背 100% 占空比；空闲有真实休息窗口；stop() 立即打断休眠。
"""
from __future__ import annotations

import os
import sys
import threading
import time
import types
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QCoreApplication  # noqa: E402

from biometrics.engines import face as face_mod  # noqa: E402
from sideUI.kiosk.workers import FaceResult, InferenceWorker  # noqa: E402


@pytest.fixture(scope='module', autouse=True)
def _qapp():
    app = QCoreApplication.instance() or QCoreApplication([])
    yield app


# ----------------------------------------------------------------------
# FaceEngine allowed_modules
# ----------------------------------------------------------------------
def _patch_fake_face_analysis(monkeypatch, kwargs_log, raise_typeerror=False):
    fake_app_pkg = types.ModuleType('insightface.app')
    fake_root = types.ModuleType('insightface')
    fake_root.app = fake_app_pkg

    class FakeFaceAnalysis:
        def __init__(self, name='buffalo_l', allowed_modules=None, **kw):
            kwargs_log.append({'name': name, 'allowed_modules': allowed_modules, 'extra': kw})
            if raise_typeerror and allowed_modules is not None:
                raise TypeError('unexpected keyword argument allowed_modules')
            self.models = {}
            self.prepared = None

        def prepare(self, ctx_id=0, det_size=(640, 640)):
            self.prepared = (ctx_id, det_size)

    fake_app_pkg.FaceAnalysis = FakeFaceAnalysis
    monkeypatch.setitem(sys.modules, 'insightface', fake_root)
    monkeypatch.setitem(sys.modules, 'insightface.app', fake_app_pkg)
    monkeypatch.setattr(face_mod, 'tune_onnxruntime_threads', lambda: None)


def test_face_engine_defaults_to_detection_and_recognition(monkeypatch):
    log = []
    _patch_fake_face_analysis(monkeypatch, log)
    monkeypatch.delenv('CAOS_FACE_MODULES', raising=False)
    monkeypatch.setattr(face_mod.FaceEngine, '_model_name_or_path', lambda self: '/tmp/fake_models')
    eng = face_mod.FaceEngine(ctx_id=-1)
    app = eng.get_face_app()
    assert log and log[0]['allowed_modules'] == ['detection', 'recognition']
    assert app.prepared == (-1, (640, 640))


def test_face_engine_env_all_restores_legacy_full_modules(monkeypatch):
    log = []
    _patch_fake_face_analysis(monkeypatch, log)
    monkeypatch.setenv('CAOS_FACE_MODULES', 'all')
    monkeypatch.setattr(face_mod.FaceEngine, '_model_name_or_path', lambda self: '/tmp/fake_models')
    face_mod.FaceEngine(ctx_id=-1).get_face_app()
    assert log[0]['allowed_modules'] is None


def test_face_engine_legacy_typeerror_falls_back_cleanly(monkeypatch):
    log = []
    _patch_fake_face_analysis(monkeypatch, log, raise_typeerror=True)
    monkeypatch.delenv('CAOS_FACE_MODULES', raising=False)
    monkeypatch.setattr(face_mod.FaceEngine, '_model_name_or_path', lambda self: '/tmp/fake_models')
    # 不抛 TypeError，第二次尝试不带 allowed_modules 成功
    app = face_mod.FaceEngine(ctx_id=-1).get_face_app()
    assert app is not None
    assert len(log) == 2 and log[1]['allowed_modules'] is None


# ----------------------------------------------------------------------
# InferenceWorker worker-thread pacing
# ----------------------------------------------------------------------
class _StubConfig:
    def __init__(self, values):
        self._v = dict(values)

    def get(self, section, key, default=''):
        return self._v.get(f'{section}.{key}', default)

    def get_float(self, section, key, default=0.0):
        return float(self._v.get(f'{section}.{key}', default))


class _StubRepo:
    def gallery(self):
        return [], None


def _make_worker(config_values, process_fn):
    cfg = _StubConfig(config_values)
    w = InferenceWorker(_StubRepo(), cfg)
    w._model = object()
    w._load_model = lambda: None  # 跳过真实模型加载
    w._process = process_fn
    w.start()
    # 等线程进入循环
    for _ in range(50):
        if w._running:
            break
        time.sleep(0.01)
    return w


def _feed_for(worker, duration_s, seq_start=0):
    end = time.monotonic() + duration_s
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    seq = seq_start
    while time.monotonic() < end:
        try:
            worker._queue.put_nowait((frame, seq, time.time()))
        except Exception:
            pass
        seq += 1
        time.sleep(0.015)


def test_idle_slow_inference_keeps_real_rest_instead_of_100_percent_duty():
    starts = []

    def fake_process(frame):
        starts.append(time.monotonic())
        time.sleep(0.10)  # 单帧推理 0.10s
        return FaceResult(faces=0)

    # idle_fps=20 → target_period=0.05s（小于单帧耗时 0.10s），若只看投递间隔就会背靠背 0 休息
    w = _make_worker({
        'Kiosk.idle_after_sec': 0.0,
        'Kiosk.idle_fps': 20.0,
        'Kiosk.idle_rest_ratio': 0.5,  # min_rest = min(0.05, 0.10*0.5) = 0.05s
        'Kiosk.infer_fps': 30.0,
    }, fake_process)
    try:
        _feed_for(w, 0.55)
    finally:
        w.stop()
        assert w.wait(1500), 'InferenceWorker 未能在超时内退出'
    assert len(starts) >= 3, f'期望至少完成 3 次推理，实际 {len(starts)}'
    for a, b in zip(starts, starts[1:]):
        dt = b - a
        # 无保底休息时背靠背间隔 ≈0.10s；有保底休息后间隔应 ≥ 0.10 + 0.05 ≈ 0.15s
        assert dt >= 0.13, f'空闲慢推理仍在背靠背空转：相邻推理起点间隔仅 {dt:.3f}s'


def test_stop_interrupts_long_idle_sleep_immediately():
    done_count = [0]

    def slow_idle_frame(frame):
        done_count[0] += 1
        time.sleep(0.03)
        return FaceResult(faces=0)

    w = _make_worker({
        'Kiosk.idle_after_sec': 0.0,
        'Kiosk.idle_fps': 0.5,  # target_period = 2s → 推理完要休眠近 2 秒
        'Kiosk.idle_rest_ratio': 0.5,
        'Kiosk.infer_fps': 30.0,
    }, slow_idle_frame)
    try:
        w._queue.put_nowait((np.zeros((64, 64, 3), np.uint8), 1, time.time()))
        for _ in range(50):
            if done_count[0] >= 1:
                break
            time.sleep(0.01)
        time.sleep(0.05)  # 确保已经进入 _wake_event.wait() 长休眠
        t0 = time.monotonic()
        w.stop()
        ok = w.wait(1000)
        elapsed = time.monotonic() - t0
        assert ok and not w.isRunning()
        assert elapsed < 0.4, f'stop() 未能立即打断空闲长休眠，耗时 {elapsed:.3f}s'
    finally:
        w.stop()
        w.wait(500)


def test_active_infer_fps_limits_worker_execution_rate():
    starts = []

    def fake_process(frame):
        starts.append(time.monotonic())
        time.sleep(0.005)
        return FaceResult(faces=1)  # 持续看到人脸，保持活跃

    w = _make_worker({
        'Kiosk.idle_after_sec': 999.0,
        'Kiosk.infer_fps': 25.0,  # 周期 0.04s
        'Kiosk.idle_fps': 1.0,
    }, fake_process)
    try:
        _feed_for(w, 0.30)
    finally:
        w.stop()
        assert w.wait(1500)
    assert len(starts) >= 3
    for a, b in zip(starts, starts[1:]):
        assert (b - a) >= 0.032, f'活跃期工作线程未按 infer_fps 限速：间隔 {b - a:.4f}s'


def test_inference_worker_uses_configurable_infer_det_size(monkeypatch):
    from biometrics.engines import face as face_mod
    seen = []

    class _FakeFE:
        def __init__(self, det_size=(640, 640)):
            seen.append(det_size)

        def get_face_app(self):
            return object()

    monkeypatch.setattr(face_mod, 'FaceEngine', _FakeFE)
    # 默认 416
    w1 = InferenceWorker(_StubRepo(), _StubConfig({}))
    w1._load_model()
    # 显式配 640 恢复原行为；配 0 也回退 640；非法值兜底 416
    w2 = InferenceWorker(_StubRepo(), _StubConfig({'Kiosk.infer_det_size': 640}))
    w2._load_model()
    w3 = InferenceWorker(_StubRepo(), _StubConfig({'Kiosk.infer_det_size': 0}))
    w3._load_model()
    w4 = InferenceWorker(_StubRepo(), _StubConfig({'Kiosk.infer_det_size': 384}))
    w4._load_model()
    assert seen == [(416, 416), (640, 640), (640, 640), (384, 384)], seen
    # FaceEngine 自身默认 det_size 不受视频流配置影响（录入/登录仍 640）
    import inspect
    sig = inspect.signature(face_mod.FaceEngine.__init__)
    assert sig.parameters['det_size'].default == (640, 640)
