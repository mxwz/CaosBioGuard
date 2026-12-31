"""ZKTeco Live 20R 指纹采集器接入回归测试。

覆盖：
1. Linux sysfs 解析熵基 USB 指纹采集器（VID 1b55 / PID 0120 Live20R、0124 Live10R）与权限提示；
2. ``probe_fingerprint`` 能识别纯 USB 的 Live 20R（不依赖串口，也不被通用串口干扰）；
3. ``fingerprint_capture.fingerprint_live_support`` 的三重门禁：驱动就绪 + ZKTeco 设备在线 + 节点可读写；
4. 能力矩阵只在「实时可用」时把指纹标为现场实时录入/核验，其余厂商模态仍保持不可实时；
5. 策略校验：未接实时采集器时仍拒绝把指纹写入门禁策略，接了就放行；
6. ``factor_catalog`` 在实时可用时把指纹标为可选。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from biometrics import BioTemplateStore
from biometrics import fingerprint_capture as fp_capture
from biometrics import hardware as hw
from biometrics import mfa as mfa_mod


class _CM:
    def __init__(self):
        self.sec = {}

    def get_section(self, name):
        return dict(self.sec.get(name, {}))

    def set_section(self, name, values):
        self.sec.setdefault(name, {}).update(values)

    def get(self, section, k, default=None):
        return self.sec.get(section, {}).get(k, default)

    def get_encryption_key(self):
        return self._key


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)
    cm = _CM()
    cm._key = key
    store = BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'), config_manager=cm)
    return {'tmp': tmp_path, 'cm': cm, 'store': store}


@pytest.fixture(autouse=True)
def _clear_hw_cache():
    hw.clear_probe_cache()
    yield
    hw.clear_probe_cache()


def _fake_sysfs_dev(root: Path, name: str, vid: str, pid: str, **extra: str) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    files = {'idVendor': vid, 'idProduct': pid, 'product': 'Live20R', 'manufacturer': 'ZKTeco Inc.',
             'serial': '1972264802971', 'busnum': '1', 'devnum': '2', 'speed': '480'}
    files.update(extra)
    for k, v in files.items():
        (d / k).write_text(v + '\n', encoding='utf-8')
    return d


def test_zkteco_sysfs_parse(tmp_path):
    dev = _fake_sysfs_dev(tmp_path, '1-2', '1b55', '0120')
    parsed = hw._zkteco_fp_from_sysfs(str(dev))
    assert parsed is not None
    assert parsed['vendor'] == 'zkteco' and parsed['model'] == 'Live20R'
    assert parsed['serial'] == '1972264802971' and parsed['pid'] == '0120'
    assert parsed['node'] == '/dev/bus/usb/001/002'
    # 测试机上该设备节点不存在 → 视为当前用户不可读写（提示装 udev 规则）
    assert parsed['node_accessible'] is False

    # Live 10R（0x0124）也能认出来
    dev10 = _fake_sysfs_dev(tmp_path, '1-4', '1b55', '0124', product='Live10R')
    assert hw._zkteco_fp_from_sysfs(str(dev10))['model'] == 'Live10R'

    # 其他厂商 USB 设备一律忽略
    other = _fake_sysfs_dev(tmp_path, '1-3', '1234', '5678')
    assert hw._zkteco_fp_from_sysfs(str(other)) is None


def test_probe_fingerprint_live20r(monkeypatch):
    fake = {
        'vendor': 'zkteco', 'model': 'Live20R', 'vid': '1b55', 'pid': '0120',
        'serial': '1972264802971', 'node': '/dev/bus/usb/001/002', 'node_accessible': True,
    }
    monkeypatch.setattr(hw, '_zkteco_fingerprint_devices', lambda: [fake])
    monkeypatch.setattr(hw, '_serial_ports', lambda: [])
    hp = hw.probe_fingerprint(None)
    assert hp['ok'] is True and hp['vendor'] == 'zkteco'
    assert 'Live20R' in hp['device'] and '1b55:0120' in hp['device']
    assert hp['usb_node'] == '/dev/bus/usb/001/002'
    assert '可读写' in hp['detail']

    # 节点无权限：硬件仍算在位，但详情明确提示 udev 规则
    monkeypatch.setattr(hw, '_zkteco_fingerprint_devices', lambda: [dict(fake, node_accessible=False)])
    hp2 = hw.probe_fingerprint(None)
    assert hp2['ok'] is True
    assert '无读写权限' in hp2['detail'] and '90-zkfinger.rules' in hp2['detail']


def test_fingerprint_live_support_gates(monkeypatch):
    # 1) 驱动库不齐全 → 直接不可用
    monkeypatch.setattr(fp_capture, 'driver_status', lambda: (False, 'SDK 库目录不存在'))
    ok, why = fp_capture.fingerprint_live_support(None)
    assert ok is False and 'SDK 库目录不存在' in why

    monkeypatch.setattr(fp_capture, 'driver_status', lambda: (True, '驱动就绪'))
    # 2) 驱动就绪但节点无权限 → 不可用
    monkeypatch.setattr(hw, 'probe_fingerprint', lambda cm=None: {
        'ok': True, 'vendor': 'zkteco', 'device': 'ZKTeco Live20R（USB 1b55:0120）',
        'detail': 'x', 'node_accessible': False})
    ok, why = fp_capture.fingerprint_live_support(None)
    assert ok is False and 'udev' in why
    # 3) 驱动就绪 + 设备在线可读写 → 可用
    monkeypatch.setattr(hw, 'probe_fingerprint', lambda cm=None: {
        'ok': True, 'vendor': 'zkteco', 'device': 'ZKTeco Live20R（USB 1b55:0120）',
        'detail': 'x', 'node_accessible': True})
    ok, why = fp_capture.fingerprint_live_support(None)
    assert ok is True and 'Live20R' in why
    # 4) 串口指纹模组（非 ZKTeco USB）不算实时可用
    monkeypatch.setattr(hw, 'probe_fingerprint', lambda cm=None: {
        'ok': True, 'device': '/dev/ttyUSB1', 'detail': '串口指纹设备'})
    ok, why = fp_capture.fingerprint_live_support(None)
    assert ok is False and 'Live 20R' in why
    # 5) 设备不在线 → 不可用
    monkeypatch.setattr(hw, 'probe_fingerprint', lambda cm=None: {
        'ok': False, 'detail': '没有发现指纹采集器'})
    ok, why = fp_capture.fingerprint_live_support(None)
    assert ok is False and '没有发现' in why


def test_driver_status_without_libs(tmp_path, monkeypatch):
    # 指向一个空目录：driver_status 应返回不可用且提示缺库
    from live20r import default_lib_dir
    empty = tmp_path / 'empty_libs'
    empty.mkdir()
    if Path(default_lib_dir()).is_dir():
        pytest.skip('本机已放置 SDK 库，跳过空库目录测试')
    ok, why = fp_capture.driver_status()
    assert ok is False and ('不存在' in why or '不完整' in why)


def _stub_capability_probes(monkeypatch):
    monkeypatch.setattr(hw, 'probe_microphone', lambda: {'ok': False, 'detail': '无麦'})
    monkeypatch.setattr(hw, 'probe_pointer_inputs', lambda: {
        'mouse': {'ok': False, 'detail': ''}, 'touchpad': {'ok': False, 'detail': ''},
        'touch': {'ok': False, 'detail': ''}, 'pen': {'ok': False, 'detail': ''}})
    monkeypatch.setattr(hw, 'probe_touch_panel', lambda: {'ok': False, 'detail': ''})
    monkeypatch.setattr(hw, 'probe_ir_camera', lambda: {'ok': False, 'detail': ''})
    monkeypatch.setattr(hw, 'probe_nfc_summary', lambda cm=None: {'ok': False, 'summary': ''})
    monkeypatch.setattr(hw, '_camera_devices', lambda: [])


def test_capability_matrix_fingerprint_follows_live_status(monkeypatch):
    _stub_capability_probes(monkeypatch)
    monkeypatch.setattr(hw, 'probe_fingerprint', lambda cm=None: {
        'ok': True, 'vendor': 'zkteco', 'device': 'ZKTeco Live20R（USB 1b55:0120）',
        'detail': 'ZKTeco Live20R 指纹采集器已连接', 'node_accessible': True})

    # 未接驱动/未实时就绪：硬件在位但实时录入与核验都不支持
    monkeypatch.setattr(hw, 'fingerprint_live_status', lambda cm=None, force=False: (False, 'SDK 库目录不存在'))
    caps = {c['modality']: c for c in hw.modality_capability_report(None, None)}
    fp = caps['fingerprint']
    assert fp['hardware_ok'] is True
    assert fp['edge_live_enroll']['supported'] is False
    assert fp['edge_live_verify']['supported'] is False
    for m in ('palmprint', 'vein', 'iris', 'retina', 'gait'):
        assert caps[m]['edge_live_verify']['supported'] is False
        assert caps[m]['edge_live_enroll']['supported'] is False
    for m in ('fingerprint', 'palmprint', 'vein', 'iris', 'gait'):
        assert caps[m]['edge_live_verify']['supported'] is False
        assert caps[m]['edge_live_enroll']['supported'] is False
        assert 'reason' in caps[m]['edge_live_verify']

    # 驱动 + 设备就绪：指纹放行实时录入与核验，其他厂商模态不受影响
    monkeypatch.setattr(hw, 'fingerprint_live_status', lambda cm=None, force=False: (True, 'Live 20R 在线可采集'))
    caps = {c['modality']: c for c in hw.modality_capability_report(None, None)}
    fp = caps['fingerprint']
    assert fp['edge_live_enroll']['supported'] is True
    assert fp['edge_live_verify']['supported'] is True
    for m in ('palmprint', 'vein', 'iris', 'retina', 'gait'):
        assert caps[m]['edge_live_verify']['supported'] is False


def test_live_modality_status_fingerprint(monkeypatch):
    monkeypatch.setattr(hw, 'probe_fingerprint', lambda cm=None: {
        'ok': True, 'vendor': 'zkteco', 'device': 'ZKTeco Live20R（USB 1b55:0120）', 'detail': ''})
    monkeypatch.setattr(hw, 'fingerprint_live_status', lambda cm=None, force=False: (True, 'Live 20R 在线可采集'))
    st = hw.live_modality_status('fingerprint', None)
    assert st['hardware_ok'] is True
    assert st['live_enroll_supported'] is True and st['live_verify_supported'] is True
    monkeypatch.setattr(hw, 'fingerprint_live_status', lambda cm=None, force=False: (False, 'SDK 库目录不存在'))
    st = hw.live_modality_status('fingerprint', None)
    assert st['hardware_ok'] is True
    assert st['live_enroll_supported'] is False and st['live_verify_supported'] is False


def test_policy_and_catalog_fingerprint_gated_by_live_reader(env, monkeypatch):
    pm = monkeypatch.setattr
    pm(mfa_mod, 'probe_mic_cached', lambda ttl=20.0: {'ok': False, 'detail': '无麦测试', 'device': ''})
    pm(hw, 'probe_fingerprint', lambda cm=None: {
        'ok': True, 'vendor': 'zkteco', 'device': 'ZKTeco Live20R（USB 1b55:0120）',
        'detail': 'ZKTeco Live20R 指纹采集器已连接', 'node_accessible': True})

    ps = mfa_mod.PolicyStore(env['store'])
    # 1) 无实时采集器（驱动未就绪）：指纹依然不可写入策略
    pm(mfa_mod, 'fingerprint_live_status', lambda cm=None, force=False: (False, 'SDK 库目录不存在'))
    with pytest.raises(ValueError):
        ps.save('张三', ['face', 'fingerprint'], rule='all', enforce_enrolled=False)
    cat = {x['key']: x for x in mfa_mod.factor_catalog(env['store'], None, context='edge',
                                                       config_manager=env['cm'])}
    assert cat['fingerprint']['selectable'] is False
    assert cat['fingerprint']['live_verify_supported'] is False

    # 2) Live 20R 在线可采集：指纹可选、可写入门禁策略
    pm(mfa_mod, 'fingerprint_live_status', lambda cm=None, force=False: (True, 'Live 20R 在线可采集'))
    pol = ps.save('张三', ['face', 'fingerprint'], rule='all', enforce_enrolled=False)
    assert 'fingerprint' in pol['factors']
    cat = {x['key']: x for x in mfa_mod.factor_catalog(env['store'], None, context='edge',
                                                       config_manager=env['cm'])}
    fp = cat['fingerprint']
    assert fp['selectable'] is True and fp['live_verify_supported'] is True and fp['hardware_ok'] is True
    assert 'Live 20R' in (fp['note'] + fp['hardware_detail'])
    # 其他厂商模态仍不可选
    for m in ('palmprint', 'vein', 'iris', 'retina', 'gait'):
        assert cat[m]['selectable'] is False


def test_qt_fingerprint_capture_panel(monkeypatch):
    import time

    import numpy as np
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    from sideUI.terminal import mfa_widgets as mw

    # 不支持实时采集：按钮禁用、状态写明原因
    monkeypatch.setattr('biometrics.hardware.fingerprint_live_status',
                        lambda cm=None, force=False: (False, 'SDK 库目录不存在'))
    panel = mw.FingerprintCapturePanel()
    try:
        assert panel.cap_btn.isEnabled() is False
        assert '不可用' in panel.status_label.text()

        # 采集器可用 + 模拟子进程采集成功 → 面板保存 300x400 灰度图与 PNG 原始字节，刷新缩略图
        monkeypatch.setattr('biometrics.hardware.fingerprint_live_status',
                            lambda cm=None, force=False: (True, 'ZKTeco Live20R（USB 1b55:0120） 在线可采集'))

        def fake_capture(timeout=15.0, index=0, raw_out=None):
            return {'ok': True, 'image': np.full((400, 300), 120, np.uint8),
                    'quality': 88, 'width': 300, 'height': 400,
                    'error': ''}

        monkeypatch.setattr('biometrics.fingerprint_capture.capture_fingerprint', fake_capture)
        panel.refresh_state(force=True)
        assert panel.cap_btn.isEnabled() is True
        panel._start_capture()
        for _ in range(200):
            app.processEvents()
            if panel.image is not None:
                break
            time.sleep(0.02)
        assert panel.image is not None and panel.image.shape == (400, 300)
        assert panel.raw_bytes[:8] == b'\x89PNG\r\n\x1a\n'
        assert '已采集指纹' in panel.status_label.text()
        assert panel.preview_label.pixmap() is not None and not panel.preview_label.pixmap().isNull()
        panel.clear()
        assert panel.image is None and panel.raw_bytes == b''

        # 采集失败：给出失败原因
        monkeypatch.setattr('biometrics.fingerprint_capture.capture_fingerprint',
                            lambda timeout=15.0, index=0, raw_out=None: {'ok': False, 'error': '等待 1 秒未检测到手指'})
        panel._start_capture()
        for _ in range(200):
            app.processEvents()
            if '失败' in panel.status_label.text():
                break
            time.sleep(0.02)
        assert '采集失败' in panel.status_label.text() and '未检测到手指' in panel.status_label.text()
    finally:
        panel.cleanup()
        panel.close()
        panel.deleteLater()
        app.processEvents()
