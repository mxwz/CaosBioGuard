# -*- coding: utf-8 -*-
"""深待机（LD2410B 驱动）三档状态机、背光联动、硬件准入与故障降级接线测试（无真实硬件）。"""
from __future__ import annotations

import os
import time
from datetime import datetime
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest  # noqa: E402
from PySide6.QtCore import QEvent  # noqa: E402
from PySide6.QtGui import QImage, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

import biometrics.hardware as hw_mod  # noqa: E402
import sideUI.terminal.shell as shell_mod  # noqa: E402
from sideUI.terminal.config import TerminalConfig  # noqa: E402
from sideUI.terminal.standby import StandbyOverlay, StandbyStateMachine, standby_texts  # noqa: E402


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _flush_qt_deletes(qapp) -> None:
    qapp.processEvents()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


class _FakeHardware:
    def __init__(self):
        self.unlock_count = 0

    def unlock(self):
        self.unlock_count += 1


class _FakeBacklight:
    def __init__(self):
        self.calls = []
        self.dimmed = None

    def dim_for_standby(self, mode):
        self.calls.append(('dim', mode))
        self.dimmed = mode

    def restore(self):
        self.calls.append(('restore',))
        self.dimmed = None


class _FakePresenceMonitor:
    def __init__(self, online=False, present=False):
        self.online = bool(online)
        self.present = bool(present)
        self.port = 'COM_TEST'
        self.stopped = 0

    def hardware_ready(self):
        return self.online

    def is_present(self):
        return bool(self.online and self.present)

    def snapshot(self):
        return {
            'configured': True, 'online': self.online, 'supported': self.online,
            'present': self.is_present(), 'distance_cm': 120 if self.present else 0,
            'port': self.port, 'firmware': 'v2.01' if self.online else '',
            'detail': 'LD2410B 在线' if self.online else 'LD2410B 离线：未收到数据帧',
        }

    def start(self):
        return True

    def stop(self, timeout=2.0):
        self.stopped += 1


@pytest.fixture()
def cfg(tmp_path):
    with patch('sideUI.kiosk.data.DD_DIR', tmp_path), \
            patch('sideUI.terminal.attendance.DD_DIR', tmp_path):
        c = TerminalConfig(tmp_path / 'edge_test.ini')
        yield c


def _make_win(qapp, tmp_path, cfg):
    from sideUI.terminal.shell import TerminalWindow
    for w in list(QApplication.topLevelWidgets()):
        if isinstance(w, QDialog):
            w.close()
            w.deleteLater()
    _flush_qt_deletes(qapp)
    with patch('sideUI.kiosk.data.DD_DIR', tmp_path), \
            patch('sideUI.terminal.attendance.DD_DIR', tmp_path):
        win = TerminalWindow(cfg, layout='compact', exposure='hidden', preview=True)
    win.resize(1024, 768)
    win._loading = None
    win.hardware = _FakeHardware()
    win.show()
    qapp.processEvents()
    return win


def _close_win(qapp, win):
    win._presence_monitor = None
    win._standby_timer.stop() if win._standby_timer is not None else None
    win.close()
    win.deleteLater()
    _flush_qt_deletes(qapp)


def test_standby_state_machine_three_modes():
    sm = StandbyStateMachine(mode='standby', enter_sec=10.0)
    assert StandbyStateMachine.normalize_mode('standby') == 'standby'
    assert StandbyStateMachine.normalize_mode('deep') == 'standby'
    assert StandbyStateMachine.normalize_mode('深待机') == 'standby'
    assert StandbyStateMachine.normalize_mode('off') == 'off'
    assert StandbyStateMachine.normalize_mode('unknown_xyz') == 'light'

    now = time.time()
    sm.touch(now)
    assert sm.tick(now + 5.0, suppressed=False) is False
    assert sm.tick(now + 10.5, suppressed=False) is True
    assert sm.wake(now + 11.0) is True
    assert sm.active is False

    sm.configure(mode='off', enter_sec=5.0)
    sm.touch(now - 100.0)
    assert sm.tick(now, suppressed=False) is False
    assert sm.active is False


def test_standby_overlay_deep_mode_static_low_power_and_no_hint_words(qapp):
    ov = StandbyOverlay()
    try:
        ov.resize(800, 480)
        ov.set_animation(True, 20.0)
        assert ov._target_interval_ms() <= 50  # 浅待机开 20fps 动效
        ov.set_deep_mode(True)
        assert ov._target_interval_ms() == 2000  # 深待机强制 2 秒一刷
        ov._ensure_clock_pix('03:14')
        ov._ensure_clock_pix('03:14')
        assert ov._clock_key.startswith('D:')
        img = QImage(800, 480, QImage.Format_RGB32)
        ov.render(img)
        # 四角背景纯黑 #000000
        assert img.pixelColor(5, 5).red() <= 2
        for s in standby_texts(datetime.now()):
            for bad in ('触摸屏幕', '点击鼠标', '按任意键', '触屏唤醒'):
                assert bad not in s
        ov.set_deep_mode(False)
        assert ov._target_interval_ms() <= 50
    finally:
        ov.hide()
        ov.close()
        ov.deleteLater()
        _flush_qt_deletes(qapp)


def test_shell_deep_standby_releases_camera_never_unlocks_and_radar_wakes(qapp, tmp_path, cfg):
    mon = _FakePresenceMonitor(online=True, present=False)
    win = _make_win(qapp, tmp_path, cfg)
    try:
        bl = _FakeBacklight()
        win._backlight = bl
        win._presence_monitor = mon
        cfg.set('Terminal', 'standby_mode', 'standby')
        cfg.set('Terminal', 'standby_enter_sec', '5')
        cfg.set('Terminal', 'standby_fps', '2.0')
        win._reload_standby_config()

        # 有人在场：持续刷新活跃时间，绝不进入深待机（防站着不动振荡）
        mon.present = True
        win._standby_sm.touch(time.time() - 20.0)
        for _ in range(3):
            win._tick_standby()
        assert win._standby_sm.active is False
        assert win._deep_standby_camera_stopped is False

        # 持续无人超时 → 进入深待机：释放摄像头，保持 _suspended=False，背光关断
        mon.present = False
        win._standby_sm.touch(time.time() - 20.0)
        win._tick_standby()
        assert win._standby_sm.active is True
        assert win._deep_standby_camera_stopped is True
        assert win._suspended is False
        assert win._standby_overlay.isVisible() is True
        assert win._standby_overlay._deep_mode is True
        assert bl.dimmed == 'standby'
        assert win.hardware.unlock_count == 0

        # 深待机中即便收到迟到的人脸结果也不打卡/不开锁
        from sideUI.kiosk.workers import FaceResult
        fr = FaceResult(bbox=None, name='测试者', score=0.99, liveness=1.0, passed=True, reason='', latency_ms=1.0)
        win._on_result(fr)
        win._start_demo()
        assert win._demo is None
        assert win.hardware.unlock_count == 0

        # 雷达检测到有人靠近 → 退出深待机恢复摄像头与背光，绝不自动 unlock()
        mon.present = True
        win._tick_standby()
        assert win._standby_sm.active is False
        assert win._deep_standby_camera_stopped is False
        assert win._standby_overlay.isVisible() is False
        assert bl.dimmed is None
        assert win.hardware.unlock_count == 0

        # 浅待机背光调暗与唤醒恢复
        cfg.set('Terminal', 'standby_mode', 'light')
        win._reload_standby_config()
        win._standby_sm.touch(time.time() - 40.0)
        win._tick_standby()
        assert win._standby_sm.active is True and bl.dimmed == 'light'
        assert win._deep_standby_camera_stopped is False
        win._exit_standby('测试唤醒')
        assert bl.dimmed is None
    finally:
        _close_win(qapp, win)


def test_shell_deep_standby_degrades_when_hardware_missing_or_offline(qapp, tmp_path, cfg):
    # 1) ini 写了 standby 但无硬件在线 → 内存自动降级 light 且不写坏 ini
    mon = _FakePresenceMonitor(online=False, present=False)
    win = _make_win(qapp, tmp_path, cfg)
    try:
        win._backlight = _FakeBacklight()
        win._presence_monitor = mon
        cfg.set('Terminal', 'standby_mode', 'standby')
        cfg.set('Terminal', 'standby_enter_sec', '5')
        win._reload_standby_config()
        assert win._standby_sm.mode == 'light'
        assert win._deep_standby_camera_stopped is False
        assert cfg.get('Terminal', 'standby_mode') == 'standby'
        assert '降级' in win._standby_runtime_note

        # 2) 硬件上线握手通过 → 恢复深待机模式；随后运行中掉线 → 立即恢复并降级 light
        mon.online = True
        cfg.set('Terminal', 'standby_mode', 'standby')
        win._reload_standby_config()
        assert win._standby_sm.mode == 'standby'
        win._standby_sm.touch(time.time() - 20.0)
        win._tick_standby()
        assert win._deep_standby_camera_stopped is True

        mon.online = False  # 轮询兜底发现传感器掉线
        win._tick_standby()
        assert win._deep_standby_camera_stopped is False
        assert win._standby_sm.mode == 'light'
        assert win._sb_forced_light is True
        assert cfg.get('Terminal', 'standby_mode') == 'standby'

        # 3) 线程回调经信号到主线程（直接调 UI 槽模拟）→ 立即恢复摄像头
        mon.online = True
        win._standby_sm.configure(mode='standby')
        win._sb_forced_light = False
        win._standby_sm.touch(time.time() - 20.0)
        win._tick_standby()
        assert win._deep_standby_camera_stopped is True
        mon.online = False
        win._on_presence_offline_ui('超过 3.0 秒未收到 LD2410 合法数据帧')
        assert win._deep_standby_camera_stopped is False
        assert win._standby_sm.mode == 'light'
        assert win._sb_forced_light is True
        assert win.hardware.unlock_count == 0

        # 4) 关机清理：停雷达监测、恢复背光，绝不重启摄像头
        before_resume = win._deep_resume_count
        win._cleanup_standby_on_shutdown()
        assert mon.stopped >= 1
        assert win._deep_resume_count == before_resume
        assert win._backlight.dimmed is None
    finally:
        _close_win(qapp, win)


def test_admin_standby_card_gating_and_reprobe(qapp, tmp_path, cfg):
    mon = _FakePresenceMonitor(online=False, present=False)
    win = _make_win(qapp, tmp_path, cfg)
    try:
        win._backlight = _FakeBacklight()
        win._presence_monitor = mon
        console = win.console
        combo = console.standby_mode_combo
        msgs = []
        console.message.connect(lambda text, level: msgs.append((text, level)))

        console.refresh_standby_sensor_ui()
        sb_item = combo.model().item(combo.findData('standby'), 0)
        assert sb_item.isEnabled() is False
        # off 与 light 始终可选可保存
        assert combo.model().item(combo.findData('off'), 0).isEnabled() is True
        assert combo.model().item(combo.findData('light'), 0).isEnabled() is True

        before_ini = cfg.get('Terminal', 'standby_mode')
        combo.setCurrentIndex(combo.findData('standby'))
        console._save_standby()
        assert cfg.get('Terminal', 'standby_mode') == before_ini  # 未写 ini
        assert msgs and msgs[-1][1] == 'warn'

        combo.setCurrentIndex(combo.findData('off'))
        console._save_standby()
        assert cfg.get('Terminal', 'standby_mode') == 'off'
        assert win._standby_sm.mode == 'off'

        # 传感器握手在线后深待机可选且能保存生效
        mon.online = True
        console.refresh_standby_sensor_ui()
        assert sb_item.isEnabled() is True
        combo.setCurrentIndex(combo.findData('standby'))
        console.standby_sec_spin.setValue(30)
        console._save_standby()
        assert cfg.get('Terminal', 'standby_mode') == 'standby'
        assert win._standby_sm.mode == 'standby'
        assert win._suspended is False

        # 手动「重新检测」后台握手 → Signal 回到主线程清重入锁并刷新 UI
        def fake_probe(cm, probe_handshake=True):
            assert probe_handshake is True
            return {'ok': True, 'supported': True, 'online': True, 'present': False, 'detail': 'LD2410B 握手成功'}

        with patch.object(shell_mod.presence_mod, 'probe_presence', fake_probe):
            assert win.redetect_presence_sensor() is True
            assert win.redetect_presence_sensor() is False  # 防重入
            deadline = time.time() + 3.0
            while time.time() < deadline and win._presence_probe_running:
                qapp.processEvents()
                time.sleep(0.02)
            assert win._presence_probe_running is False
        win._standby_sm.configure(mode='light')
    finally:
        _close_win(qapp, win)


def test_edge_hardware_bundle_exposes_presence_and_backlight_without_camera_open(monkeypatch):
    def boom():
        raise AssertionError('不应打开摄像头')

    monkeypatch.setattr(hw_mod, 'probe_camera', boom)
    hw_mod.clear_probe_cache()
    bundle = hw_mod.edge_hardware_capability_bundle(None, None, include_camera_open_probe=False)
    h = bundle['hardware']
    assert 'presence_sensor' in h and 'backlight' in h
    assert h['presence_sensor']['supported'] is False or 'supported' in h['presence_sensor']
    assert 'controllable' in h['backlight'] and 'supported' in h['backlight']
