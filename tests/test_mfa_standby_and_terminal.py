"""多因子（按人策略 / pre_results 锁存 / 声纹口令轮换）+ 浅待机屏保 + 边缘端接入测试。"""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PySide6.QtCore import QEvent, QPoint, Qt  # noqa: E402
from PySide6.QtGui import QCloseEvent, QKeyEvent, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from biometrics.enroll_tx import enroll_with_capture  # noqa: E402
from biometrics.mfa import PolicyStore, evaluate_factors  # noqa: E402
from biometrics.store import BioTemplateStore  # noqa: E402
from biometrics.types import BioSample  # noqa: E402
from sideUI.kiosk.workers import FaceResult, InferenceWorker  # noqa: E402
from sideUI.terminal.config import TerminalConfig  # noqa: E402
from sideUI.terminal.mfa_widgets import (FeatureEnrollPanel, MfaSessionDialog,  # noqa: E402
                                        PolicyConfigPanel)
from sideUI.terminal.standby import StandbyOverlay, StandbyStateMachine  # noqa: E402


def _flush_qt_deletes(qapp) -> None:
    """投递 DeferredDelete 事件，立即销毁 deleteLater 的 C++ 控件（processEvents 默认不处理 DeferredDelete）。"""
    qapp.processEvents()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def temp_root(tmp_path):
    return tmp_path / f'dd_{uuid.uuid4().hex[:8]}'


@pytest.fixture()
def store_env(temp_root):
    temp_root.mkdir(parents=True, exist_ok=True)
    with patch('sideUI.kiosk.data.DD_DIR', temp_root), \
            patch('sideUI.terminal.attendance.DD_DIR', temp_root):
        from biometrics.service import BiometricService
        cfg = TerminalConfig(temp_root / 'config.ini')
        cfg.set('Paths', 'face_database', str(temp_root / 'face_database.pkl'))
        store = BioTemplateStore(str(temp_root / 'biometrics.db'), config_manager=cfg)
        from sideUI.kiosk.data import CaptureRepository
        cap_repo = CaptureRepository(str(temp_root / 'capture_versions.db'), config_manager=cfg)
        service = BiometricService(store=store, config_manager=cfg)
        yield temp_root, cfg, store, cap_repo, service


def _sig(style=2, variant=0):
    from tests.test_signature_flow import hand_strokes
    return BioSample.strokes(hand_strokes(style, variant, 'mouse'), input_type='mouse', t_unit='s')


def _enroll_sig(store, cap_repo, subject, style=2):
    from biometrics.service import BiometricService
    svc = BiometricService(store=store)
    out = enroll_with_capture(
        svc, store, cap_repo, subject, 'signature', [_sig(style, 0), _sig(style, 1), _sig(style, 2)],
        b'raw-sig-bytes', image_mime='image/png', min_quality=0.45, require_capture=True,
    )
    assert out['ok'], out.get('error') or out.get('payload')
    return True


def _enroll_fake_face(store, subject):
    from biometrics.types import BioTemplate
    t = BioTemplate(modality='face', version=1,
                    arrays={'embedding': np.ones(512, dtype=np.float32)},
                    meta={'backend': 'model'}, quality=0.92)
    store.save(subject, t, device_id='edge-test', backend='model')


# ---------------------------------------------------------------------------
# 1. 浅待机状态机
# ---------------------------------------------------------------------------
def test_standby_state_machine_light_off_and_suppressed():
    sm = StandbyStateMachine(mode='light', enter_sec=30.0, fps=2.0, now=100.0)
    assert sm.active is False
    # 未超时
    assert sm.tick(100.0 + 29.9) is False
    # 超时进入
    assert sm.tick(100.0 + 30.1) is True
    assert sm.active is True

    # 唤醒：仅第一次返回 True（用于消费唤醒事件），并重新计时
    assert sm.wake(131.0) is True
    assert sm.active is False
    assert sm.wake(131.5) is False
    assert sm.tick(131.0 + 29.0) is False
    assert sm.tick(131.0 + 31.0) is True

    # 抑制（如管理台/弹窗打开）：立即退出屏保并重置计时，抑制期间不进入
    assert sm.tick(200.0, suppressed=True) is False
    assert sm.active is False
    assert sm.tick(200.0 + 100.0, suppressed=True) is False
    assert sm.tick(200.0 + 101.0, suppressed=False) is False
    assert sm.tick(200.0 + 131.5, suppressed=False) is True

    # off 无待机：无论多久、多少次 tick 都绝不进入
    sm.configure('off', 30, 2.0)
    assert sm.active is False
    sm.touch(300.0)
    for t in (330.0, 400.0, 1000.0):
        assert sm.tick(t, suppressed=False) is False
    assert sm.active is False
    # 切回 light 重新按配置生效
    sm.configure('light', 5.0, 1.0)
    assert sm.tick(1010.0) is True


# ---------------------------------------------------------------------------
# 2. 推理线程待机限频（不改写 config.ini 用户参数）
# ---------------------------------------------------------------------------
def test_inference_worker_standby_pacing_preserves_config(temp_root):
    temp_root.mkdir(parents=True, exist_ok=True)
    cfg = TerminalConfig(temp_root / 'config.ini')
    cfg.set('Kiosk', 'idle_fps', '1.0')
    cfg.set('Kiosk', 'infer_fps', '0')
    cfg.save() if hasattr(cfg, 'save') else None

    w = InferenceWorker.__new__(InferenceWorker)
    w.config = cfg
    w._queue = queue.Queue(maxsize=1)
    w._standby_fps = 0.0
    w._standby_lock = threading.Lock()
    w._last_sb_submit_ts = 0.0
    w._last_infer_ts = 0.0
    w._last_person_ts = 0.0
    w._last_infer_start_mono = time.monotonic() - 10.0
    w._last_infer_duration = 0.1
    w._last_infer_end_mono = time.monotonic() - 1.0

    # 非待机基线：默认参数与投递行为
    before_idle = cfg.get_float('Kiosk', 'idle_fps')
    before_infer = cfg.get_float('Kiosk', 'infer_fps')
    w.set_standby_pacing(True, 2.0)
    assert cfg.get_float('Kiosk', 'idle_fps') == before_idle
    assert cfg.get_float('Kiosk', 'infer_fps') == before_infer

    # 待机投递端限频：0.1s 内连投 10 帧只进 1 帧
    w._queue.queue.clear()
    for i in range(10):
        w.submit(np.zeros((8, 8, 3), dtype=np.uint8), i, time.time())
    assert w._queue.qsize() == 1

    # 待机工作线程延迟：目标 2fps（周期 0.5s），间隔显著大于普通非待机
    w._last_infer_start_mono = time.monotonic()
    w._last_infer_end_mono = time.monotonic()
    w._last_infer_duration = 0.08
    d_sb = w._pacing_delay()
    assert 0.2 < d_sb <= 0.51

    # 关闭待机立即恢复非待机（不改写配置值）
    w.set_standby_pacing(False)
    assert w._standby_fps == 0.0
    w._queue.queue.clear()
    w._last_person_ts = time.time()
    for i in range(5):
        w.submit(np.zeros((8, 8, 3), dtype=np.uint8), i, time.time())
    assert w._queue.qsize() == 1  # 队列 1 格替换语义
    assert cfg.get_float('Kiosk', 'idle_fps') == before_idle


# ---------------------------------------------------------------------------
# 3. 策略引擎：纯非人脸、pre_results 锁存、all / any
# ---------------------------------------------------------------------------
def test_evaluate_factors_pure_nonface_and_preresults(store_env, monkeypatch):
    _, cfg, store, cap_repo, service = store_env
    _enroll_sig(store, cap_repo, '签名甲', style=3)
    ps = PolicyStore(store)
    ps.save('签名甲', ['signature'], rule='all', enforce_enrolled=True)

    pol = ps.effective('签名甲')
    # 错误签名不通过
    res_bad = evaluate_factors(service, store, '签名甲', {'signature': _sig(17, 0)}, policy=pol, config_manager=cfg)
    assert res_bad['passed'] is False

    # 正确签名：纯非人脸策略无需人脸即放行
    res_ok = evaluate_factors(service, store, '签名甲', {'signature': _sig(3, 5)}, policy=pol, config_manager=cfg)
    assert res_ok['passed'] is True
    assert res_ok['missing'] == []

    # all 组合 face + signature：pre_results 锁存 face 后只需 signature
    _enroll_fake_face(store, '签名甲')
    ps.save('签名甲', ['face', 'signature'], rule='all', enforce_enrolled=True)
    pol2 = ps.effective('签名甲')
    pre = {'face': {'factor': 'face', 'label': '人脸', 'passed': True, 'score': 0.9, 'state': 'pass'}}
    r_missing = evaluate_factors(service, store, '签名甲', {}, policy=pol2, config_manager=cfg, pre_results=pre)
    assert r_missing['passed'] is False
    assert r_missing['missing'] == ['signature']
    assert r_missing['results']['face']['passed'] is True  # 锁存项未重复评估

    r_full = evaluate_factors(service, store, '签名甲', {'signature': _sig(3, 6)}, policy=pol2,
                              config_manager=cfg, pre_results=pre)
    assert r_full['passed'] is True
    assert r_full['results']['face']['passed'] is True

    # any 组合：任一非人脸通过即可
    from biometrics.types import BioTemplate
    vt = BioTemplate(modality='voiceprint', version=2,
                     arrays={'embedding': np.ones(70, dtype=np.float32)},
                     meta={'vp_version': 2, 'feature_backend': 'mfcc-vp2', 'backend': 'model', 'dim': 70},
                     quality=0.9)
    store.save('签名甲', vt, device_id='edge-test', backend='model')
    ps.save('签名甲', ['voice_challenge', 'signature'], rule='any', enforce_enrolled=True)
    pol3 = ps.effective('签名甲')
    r_any = evaluate_factors(service, store, '签名甲', {'signature': _sig(3, 7)}, policy=pol3,
                             config_manager=cfg)
    assert r_any['passed'] is True


def test_voice_challenge_challenge_rotation_and_antireplay_in_dialog(qapp, store_env, monkeypatch):
    temp_root, cfg, store, cap_repo, service = store_env
    from biometrics.types import BioTemplate

    ps = PolicyStore(store)
    tmpl = BioTemplate(
        modality='voiceprint', version=2,
        arrays={'embedding': np.ones(70, dtype=np.float32)},
        meta={'vp_version': 2, 'feature_backend': 'mfcc-vp2', 'backend': 'model', 'dim': 70},
        quality=0.9,
    )
    store.save('声纹乙', tmpl, device_id='test', backend='model')
    ps.save('声纹乙', ['voice_challenge'], rule='all', enforce_enrolled=True)

    calls = []

    def fake_verify(service_arg, st, subject, audio_source, target_digits=None, **kw):
        calls.append((target_digits, audio_source))
        ok = target_digits == '123456'
        return {
            'passed': ok, 'voice_passed': ok, 'voice_score': 0.92 if ok else 0.3,
            'content_passed': ok, 'content': {'score': 8.5 if ok else -1.0, 'predicted': target_digits},
            'reason': '' if ok else '口令内容不匹配',
        }

    monkeypatch.setattr('biometrics.voice_challenge.verify_voice_factor', fake_verify)
    # 本测试验证「具备麦克风的边缘终端」上的口令轮换与防重放；边缘端只走麦克风实采，不允许导入 WAV
    monkeypatch.setattr('sideUI.terminal.mfa_widgets.cached_mic_probe',
                        lambda ttl=20.0: {'ok': True, 'detail': '测试麦克风', 'device': 'test-mic'})

    from PySide6.QtWidgets import QWidget
    host = QWidget()
    dlg = MfaSessionDialog(host, '声纹乙', service, store, cfg, timeout_sec=60.0)
    try:
        dlg.show()
        qapp.processEvents()
        vc = dlg._card_widgets['voice_challenge']['voice_panel']
        assert not hasattr(vc, 'file_btn') and not hasattr(vc, '_pick_wav')
        assert _mic_record_into(qapp, vc, _make_tone_wav(1.2)) is True

        # 首轮提交失败：不通过、口令立即轮换、提示换发新口令
        state = {'pass_next': False}

        def fake_verify_dyn(service_arg, st, subject, audio_source, target_digits=None, **kw):
            calls.append((target_digits, audio_source))
            ok = state['pass_next']
            return {
                'passed': ok, 'voice_passed': ok, 'voice_score': 0.92 if ok else 0.3,
                'content_passed': ok, 'content': {'score': 8.5 if ok else -1.0},
                'reason': '' if ok else '口令内容不匹配',
            }

        monkeypatch.setattr('biometrics.voice_challenge.verify_voice_factor', fake_verify_dyn)
        first_used = dlg._challenge_digits
        dlg._submit_voice('voice_challenge', vc)
        assert dlg._finished_clean is False
        assert 'voice_challenge' not in dlg._passed
        assert dlg._challenge_digits != first_used  # 提交后立即轮换，旧口令不可重放
        assert calls[-1][0] == first_used
        assert '已换发新口令' in dlg.msg_label.text()

        # 第二轮按新口令通过 → verified 信号并 accept
        emitted = []
        dlg.verified.connect(emitted.append)
        assert _mic_record_into(qapp, vc, _make_tone_wav(1.2, freq=260.0)) is True
        state['pass_next'] = True
        dlg._submit_voice('voice_challenge', vc)
        qapp.processEvents()
        assert dlg.result() == 1
        assert len(emitted) == 1 and emitted[0]['subject'] == '声纹乙'
    finally:
        dlg.reject()
        dlg.close()
        dlg.deleteLater()
        host.close()
        host.deleteLater()
        _flush_qt_deletes(qapp)


def _mic_record_into(qapp, vc, wav_bytes: bytes) -> bool:
    """模拟真实边缘麦克风录音链路：mock 系统录音接口后走 _start_record → 后台线程 → _on_record_done。"""
    from unittest.mock import patch
    import time as _t
    vc.wav_bytes = None
    with patch('biometrics.hardware.record_microphone', return_value=wav_bytes):
        vc._start_record()
        for _ in range(60):
            qapp.processEvents()
            if not vc._recording and vc.wav_bytes is not None:
                break
            _t.sleep(0.02)
        qapp.processEvents()
    return vc.wav_bytes is not None


def _make_tone_wav(seconds=1.5, sr=16000, freq=220.0) -> bytes:
    import io
    import wave
    t = np.arange(int(sr * seconds)) / float(sr)
    sig = (0.35 * np.sin(2 * np.pi * freq * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 3.0 * t))).astype(np.float32)
    pcm = (np.clip(sig, -1, 1) * 32767).astype('<i2').tobytes()
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 4. 边缘 TerminalWindow 主链路：兼容原人脸流程、浅待机唤醒与抑制、纯非人脸不凭脸放行
# ---------------------------------------------------------------------------
class _FakeHardware:
    def __init__(self):
        self.unlock_count = 0

    def unlock(self):
        self.unlock_count += 1


def _make_window(qapp, temp_root, cfg, exposure='hidden'):
    from PySide6.QtWidgets import QDialog
    from sideUI.terminal.shell import TerminalWindow
    for w in list(QApplication.topLevelWidgets()):
        if isinstance(w, QDialog):
            w.close()
            w.deleteLater()
    _flush_qt_deletes(qapp)
    win = TerminalWindow(cfg, layout='compact', exposure=exposure, preview=True)
    win.resize(1280, 800)
    win._loading = None
    win.hardware = _FakeHardware()
    win.show()
    qapp.processEvents()
    return win


def test_terminal_standby_wake_off_and_mouse_consume(qapp, store_env, monkeypatch):
    import sideUI.terminal.shell as shell_mod
    monkeypatch.setattr(shell_mod, 'run_task', lambda *a, **k: None)
    temp_root, cfg, store, cap_repo, service = store_env
    win = _make_window(qapp, temp_root, cfg, exposure='hidden')
    try:
        assert win._standby_sm.mode == 'light'
        # 初始空闲不足 30s 不进入
        win._tick_standby()
        assert win._standby_sm.active is False

        # 模拟 40s 无交互 → 进入浅待机并开启推理限频，不弹屏保以外的框
        win._standby_sm.touch(time.time() - 40.0)
        win._tick_standby()
        assert win._standby_sm.active is True
        assert win._standby_overlay.isVisible() is True

        # 屏保期间即使传来识别通过帧，也绝不解锁（前 1.2s 冷却期只忽略）
        f1 = FaceResult(name='某人', passed=True, score=0.9, liveness=0.99, faces=1, ts=time.time())
        win._on_result(f1)
        assert win.hardware.unlock_count == 0

        # 待机满 1.2s 后连续两帧检测到人脸（间隔 ≥0.35s）→ 自动唤醒
        win._standby_entered_ts = time.time() - 2.0
        r_now = FaceResult(name='', passed=False, faces=1, ts=time.time())
        win._on_result(r_now)
        assert win._standby_sm.active is True  # 第一帧还不够，防抖动
        win._standby_last_face_ts -= 0.5
        win._on_result(r_now)
        assert win._standby_sm.active is False
        assert win._standby_overlay.isVisible() is False
        assert win.hardware.unlock_count == 0

        # 再次进入待机 → 鼠标点击唤醒且事件被消费（不穿透点击底下按钮）
        win._standby_sm.touch(time.time() - 40.0)
        win._tick_standby()
        assert win._standby_sm.active is True
        me = QMouseEvent(QEvent.Type.MouseButtonPress, QPoint(10, 10), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        assert win.eventFilter(win.view, me) is True
        assert win._standby_sm.active is False

        # 键盘在待机态先唤醒并拦截（不会触发 Ctrl+Q 退出）
        win._standby_sm.touch(time.time() - 40.0)
        win._tick_standby()
        assert win._standby_sm.active is True
        ke = QKeyEvent(QEvent.Type.KeyPress, Qt.Key_Q, Qt.ControlModifier)
        win.keyPressEvent(ke)
        assert win._standby_sm.active is False
        assert win._shutting_down is False

        # 浅待机时按下指纹：采集到一帧即立即退出屏保并显示“正在核验”，不等 1:N 比对结束
        win._get_bio_service = lambda: object()
        win.preview = False
        win._standby_sm.touch(time.time() - 40.0)
        win._tick_standby()
        assert win._standby_sm.active is True
        win._on_passive_fp_capture({'width': 300, 'height': 400, 'raw': b'\x00' * (300 * 400)})
        assert win._standby_sm.active is False
        assert win._standby_overlay.isVisible() is False
        assert '检测到指纹' in str(getattr(win, '_seamless_override_text', ''))
        win._seamless_fp_busy = False
        win.preview = True

        # 管理台打开（_suspended=True / console 为当前页）→ 抑制待机
        win.enter_admin()
        win._standby_sm.touch(time.time() - 120.0)
        win._tick_standby()
        assert win._standby_sm.active is False
        win.leave_admin()

        # off 无待机模式：保存后立即退出且永不再进入
        win._standby_sm.touch(time.time() - 100.0)
        cfg.set('Terminal', 'standby_mode', 'off')
        win._reload_standby_config()
        assert win._standby_sm.mode == 'off'
        win._tick_standby()
        assert win._standby_sm.active is False
        # 切回 light 并恢复默认 30s 参数不写脏配置（测试文件在临时目录）
        cfg.set('Terminal', 'standby_mode', 'light')
        win._reload_standby_config()
        assert win._standby_sm.mode == 'light'
    finally:
        win.close()
        win.deleteLater()
        _flush_qt_deletes(qapp)


def test_terminal_mfa_routing_and_backward_compat(qapp, store_env, monkeypatch):
    temp_root, cfg, store, cap_repo, service = store_env
    _enroll_sig(store, cap_repo, '签名丙', style=4)
    _enroll_sig(store, cap_repo, '双因子丁', style=5)
    _enroll_fake_face(store, '双因子丁')
    ps = PolicyStore(store)
    ps.save('签名丙', ['signature'], rule='all', enforce_enrolled=True)
    ps.save('双因子丁', ['face', 'signature'], rule='all', enforce_enrolled=True)

    win = _make_window(qapp, temp_root, cfg, exposure='hidden')
    try:
        assert win.mfa_pill.isHidden() is False  # 存在含非人脸因子的策略人员时显示入口

        # 1) 未配置策略的普通人员：完全按原人脸流程放行并开锁
        r_plain = FaceResult(name='普通人', passed=True, score=0.88, liveness=0.98, faces=1, ts=time.time())
        win._on_result(r_plain)
        assert win.hardware.unlock_count == 1
        assert win._mfa_dialog is None

        # 2) 纯非人脸因子（仅签名）人员刷脸：绝不凭人脸开锁，不弹窗，不记放行事件
        r_pure = FaceResult(name='签名丙', passed=True, score=0.88, liveness=0.98, faces=1, ts=time.time())
        win._on_result(r_pure)
        qapp.processEvents()
        assert win.hardware.unlock_count == 1
        assert win._mfa_dialog is None

        # 3) 通过「其他核验」入口为纯签名人员核验：错签名不放行，对签名放行并写入 mfa 事件
        assert win._start_mfa_session('签名丙') is True
        dlg = win._mfa_dialog
        assert dlg is not None
        ev_bad = dlg._evaluate_one('signature', _sig(29, 0))
        assert ev_bad and ev_bad['passed'] is False
        assert dlg.result() == 0
        assert win.hardware.unlock_count == 1

        # 提交本人正确签名（走真实 evaluate_factors + verified 信号 + 主壳放行回调）
        dlg._evaluate_one('signature', _sig(4, 9))
        qapp.processEvents()
        for _ in range(8):
            qapp.processEvents()
            time.sleep(0.02)
        assert dlg.result() == 1
        assert win.hardware.unlock_count == 2
        assert win._mfa_dialog is None

        # 4) face + signature（all）人员：刷脸只锁存 face，不直接放行，需补签名后才放行
        win._last_emit.pop('双因子丁', None)
        r_face = FaceResult(name='双因子丁', passed=True, score=0.9, liveness=0.99, faces=1, ts=time.time())
        win._on_result(r_face)
        qapp.processEvents()
        assert win.hardware.unlock_count == 2  # 刷脸后未直接放行
        dlg2 = win._mfa_dialog
        assert dlg2 is not None
        assert dlg2._passed.get('face', {}).get('passed') is True
        assert 'signature' not in dlg2._passed

        # 在会话里提交正确签名（走真实 evaluate_factors，face 通过 pre_results 锁存）
        ok = dlg2._evaluate_one('signature', _sig(5, 8))
        assert ok and ok['passed'] is True
        assert dlg2.result() == 1  # all 全部满足自动 accept
        for _ in range(8):
            qapp.processEvents()
            time.sleep(0.02)
        assert win.hardware.unlock_count == 3
        assert win._mfa_dialog is None
    finally:
        win.close()
        win.deleteLater()
        _flush_qt_deletes(qapp)


def test_mfa_pill_hidden_for_passive_only_and_shown_for_interactive(qapp, store_env):
    """被动因子（人脸/指纹/NFC）策略走无感认证不显示「其他核验」；仅签名/声纹才保留兜底入口。"""
    temp_root, cfg, store, cap_repo, service = store_env
    ps = PolicyStore(store)
    ps.save('无感指纹用户', ['fingerprint'], rule='all', enforce_enrolled=False, enforce_live_drivers=False)
    ps.save('无感组合用户', ['nfc', 'fingerprint'], rule='all', enforce_enrolled=False, enforce_live_drivers=False)
    win = _make_window(qapp, temp_root, cfg, exposure='hidden')
    try:
        assert win._has_manual_verify_policies() is False
        assert win.mfa_pill.isHidden() is True
        win.preview = False
        win._refresh_mfa_pill_visibility()
        assert win.mfa_pill.isHidden() is True

        # 同一台设备若有人配置了签名/声纹口令等无法被动采集的策略，才重新显示人工核验入口
        ps.save('签名兜底用户', ['signature'], rule='all', enforce_enrolled=False, enforce_live_drivers=False)
        assert win._has_manual_verify_policies() is True
        win._refresh_mfa_pill_visibility()
        assert win.mfa_pill.isHidden() is False
    finally:
        win.close()
        win.deleteLater()
        _flush_qt_deletes(qapp)


def test_admin_modal_panels_and_standby_card_smoke(qapp, store_env):
    temp_root, cfg, store, cap_repo, service = store_env
    win = _make_window(qapp, temp_root, cfg, exposure='hidden')
    try:
        console = win.console
        assert console.factor_enroll_btn is not None
        assert console.fp_enroll_btn is not None
        assert console.policy_btn is not None

        # 管理台面板：因子配置弹窗保存策略后关闭
        console._open_policy_config()
        qapp.processEvents()
        host = console._mfa_modal_host
        assert host is not None
        panel = console._mfa_modal_panel
        assert isinstance(panel, PolicyConfigPanel)
        panel.subject_combo.setCurrentText('面板测试员')
        panel._save()  # 保存时应提示至少勾选一项或当前默认选中 face
        console._close_mfa_modal(False)
        qapp.processEvents()
        assert console._mfa_modal_host is None

        # 录入签名/声纹弹窗可正常打开与关闭清理
        console._open_feature_enroll()
        qapp.processEvents()
        assert isinstance(console._mfa_modal_panel, FeatureEnrollPanel)
        console._close_mfa_modal(True)
        qapp.processEvents()
        assert console._mfa_modal_host is None

        # 「＋ 录入指纹」入口直接打开指纹模态
        console._open_fingerprint_enroll()
        qapp.processEvents()
        fp_panel = console._mfa_modal_panel
        assert isinstance(fp_panel, FeatureEnrollPanel)
        assert fp_panel.mod_combo.currentData() == 'fingerprint'
        console._close_mfa_modal(True)
        qapp.processEvents()
        assert console._mfa_modal_host is None

        # 待机设置卡片保存 → standbyChanged 通知主壳热更新
        idx = console.standby_mode_combo.findData('off')
        console.standby_mode_combo.setCurrentIndex(idx)
        console.standby_sec_spin.setValue(45)
        console.standby_fps_spin.setValue(1.5)
        console._save_standby()
        assert cfg.get('Terminal', 'standby_mode') == 'off'
        assert win._standby_sm.mode == 'off'
        # 恢复默认 light 30s / 2fps 以免后续同进程测试受影响（配置为临时文件）
        console.standby_mode_combo.setCurrentIndex(console.standby_mode_combo.findData('light'))
        console.standby_sec_spin.setValue(30)
        console.standby_fps_spin.setValue(2.0)
        console._save_standby()
        assert win._standby_sm.mode == 'light'
    finally:
        win.close()
        win.deleteLater()
        _flush_qt_deletes(qapp)


def test_terminal_reenroll_overwrites_regardless_of_fingerprint_quality(qapp, store_env, monkeypatch):
    """边缘管理台明确重新录入同一手指时，必须传 replace_lower_quality=False 覆盖旧模板。"""
    import sideUI.terminal.mfa_widgets as mw
    temp_root, cfg, store, cap_repo, service = store_env
    win = _make_window(qapp, temp_root, cfg, exposure='hidden')
    try:
        console = win.console
        console._open_fingerprint_enroll()
        panel = console._mfa_modal_panel
        assert isinstance(panel, FeatureEnrollPanel)
        panel.subject_combo.setCurrentText('张三')
        panel.fp_picker.set_slot('right_index')
        panel.fp_panel.image = np.zeros((400, 300), dtype=np.uint8)
        panel.fp_panel.raw_bytes = b'raw-fp'
        panel.fp_panel.sdk_template_b64 = ''

        import biometrics.hardware as hw_mod
        monkeypatch.setattr(hw_mod, 'fingerprint_live_status',
                            lambda *a, **k: (True, 'ok'))
        captured = {}

        def fake_enroll(*args, **kwargs):
            captured.update(kwargs)
            captured['args'] = args
            return {'ok': False, 'error': '', 'result': None, 'rolled_back': False}

        monkeypatch.setattr(mw, 'enroll_with_capture', fake_enroll)
        panel._submit()
        assert captured.get('replace_lower_quality') is False
        assert captured['args'][4] == 'fingerprint'
    finally:
        try:
            console._close_mfa_modal(True)
        except Exception:
            pass
        win.close()
        win.deleteLater()
        _flush_qt_deletes(qapp)
