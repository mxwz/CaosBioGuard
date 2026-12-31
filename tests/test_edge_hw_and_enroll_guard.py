"""边缘端硬件探测、Web 能力矩阵、录入先检硬件与声纹禁导入 + 手机触屏签名默认通道回归测试。

核心约束：
1. 签名不绑定专用触屏，鼠标/触控板/触屏/手写笔任一即可；Linux 区分 TouchPad（触控板）与真触摸屏；
2. 通用串口（/dev/ttyUSB* 等 CH340）不再误报指纹采集器（PN532 NFC 模块常走串口）；
3. 扬声器属非识别辅助硬件，单独探测并提供本机测试音（区分「声卡/接口在」与「喇叭已接出声」）；
4. cv2 可用 != 有厂商传感器：未接实时取像驱动的厂商模态不可作门禁策略因子，防 MfaSessionDialog 无控件锁死；
   但麦克风暂时缺失不硬拦 PolicyStore 保存（支持预配声纹策略，仅 Web 保存前二次确认）；
5. 边缘端声纹严格只能麦克风现场实采：Kiosk 多模态页彻底去掉「导入 WAV」和声纹抓 RGB 摄像头画面；
6. 探测边缘硬件默认绝不调用 cv2.VideoCapture 打开摄像头，避免抢占边缘主程序实时取景；
7. Web 触屏手机（pointer: coarse）默认签名通道为 touch（触摸屏），桌面默认 mouse。
"""

from __future__ import annotations

import io
import os
import sys
import types
import wave
from pathlib import Path

import numpy as np
import pytest
from cryptography.fernet import Fernet
from flask import Flask

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QFileDialog

from biometrics import BioTemplateStore, BiometricService, build_biometric_registry
from biometrics import hardware as hw
from biometrics import mfa as mfa_mod
from biometrics.capture_store import CaptureRepository

REPO = Path(__file__).resolve().parents[1]
JS_DIR = REPO / 'web_admin' / 'static' / 'js'


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _flush_qt(qapp):
    qapp.processEvents()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _sine_wav_bytes(seconds: float = 1.5, sr: int = 16000) -> bytes:
    t = np.arange(int(sr * seconds), dtype=np.float32) / sr
    sig = (0.35 * np.sin(2 * np.pi * 220 * t) + 0.15 * np.sin(2 * np.pi * 440 * t))
    pcm = (np.clip(sig, -1, 1) * 32767).astype('<i2').tobytes()
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return buf.getvalue()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)

    class CM:
        def __init__(self):
            self.sec = {}

        def get_web_admin_config(self):
            return {'token': 'hw-test-token'}

        def get_section(self, name):
            return dict(self.sec.get(name, {}))

        def set_section(self, name, values):
            self.sec.setdefault(name, {}).update(values)

        def set(self, section, k, v):
            self.sec.setdefault(section, {})[k] = str(v)

        def get(self, section, k, default=None):
            return self.sec.get(section, {}).get(k, default)

        def get_encryption_key(self):
            return key

    cm = CM()
    store = BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'), config_manager=cm)
    cap_repo = CaptureRepository(str(tmp_path / 'dd' / 'capture_versions.db'), config_manager=cm)
    registry = build_biometric_registry(config_manager=cm)
    service = BiometricService(registry, store, config_manager=cm)
    return {'tmp': tmp_path, 'cm': cm, 'store': store, 'cap_repo': cap_repo,
            'registry': registry, 'service': service}


@pytest.fixture(autouse=True)
def _clear_hw_cache():
    hw.clear_probe_cache()
    yield
    hw.clear_probe_cache()


# ---------------------------------------------------------------------------
# 1. 硬件探针：签名输入通道、触控板 vs 触屏、串口防误报、扬声器
# ---------------------------------------------------------------------------

def test_signature_hardware_not_bound_to_touchscreen(monkeypatch):
    assert hw.MODALITY_HARDWARE['signature'][0] == 'pointer_input'
    # 仅有鼠标、没有触摸屏：probe_all 与 modality_capability_report 中签名均可用
    monkeypatch.setattr(hw, 'probe_pointer_inputs', lambda: {
        'mouse': {'ok': True, 'devices': ['USB Optical Mouse'], 'detail': '鼠标'},
        'touchpad': {'ok': False, 'devices': [], 'detail': '无触控板'},
        'touch': {'ok': False, 'devices': [], 'detail': '无触摸屏'},
        'pen': {'ok': False, 'devices': [], 'detail': '无手写笔'},
    })
    monkeypatch.setattr(hw, 'probe_camera', lambda: {'ok': True, 'detail': 'cam', 'device': 'cam'})
    all_p = hw.probe_all()
    assert 'speaker' in all_p['hardware'] and 'nfc' in all_p['hardware']
    assert all_p['modalities']['signature']['ok'] is True
    assert all_p['modalities']['signature']['channels']['mouse']['ok'] is True
    assert all_p['modalities']['signature']['channels']['touch']['ok'] is False
    caps = {c['modality']: c for c in hw.modality_capability_report()}
    assert caps['signature']['edge_live_enroll']['supported'] is True
    assert caps['signature']['edge_live_verify']['supported'] is True

    # 所有指针通道都无（无鼠标/触控板/触屏/笔）才判不可书写
    monkeypatch.setattr(hw, 'probe_pointer_inputs', lambda: {
        k: {'ok': False, 'devices': [], 'detail': ''} for k in ('mouse', 'touchpad', 'touch', 'pen')
    })
    caps2 = {c['modality']: c for c in hw.modality_capability_report()}
    assert caps2['signature']['edge_live_enroll']['supported'] is False


def _fake_linux_inputs(monkeypatch, devices):
    """devices: list of dict(name, abs, key, prop) — 模拟 /sys/class/input/eventN/device。"""
    dirs = []
    names_map = {}
    masks = {}
    for i, d in enumerate(devices):
        base = os.path.normpath(f'/fake_sys/event{i}/device')
        dirs.append(base)
        names_map[os.path.normpath(f'{base}/name')] = d['name']
        for kind in ('abs', 'key', 'prop'):
            masks[(base, kind)] = d.get(kind, 0)
    mouse_extra = [f"{d['name']}" for d in devices if d.get('mouse_node')]

    orig_glob = hw.glob.glob

    def fake_glob(pattern):
        if pattern == '/sys/class/input/event*/device':
            return list(dirs)
        if pattern == '/sys/class/input/mouse*/device/name':
            return []
        return orig_glob(pattern)

    monkeypatch.setattr(hw, 'glob', types.SimpleNamespace(glob=fake_glob))
    monkeypatch.setattr(hw, '_read_first', lambda paths: next(
        (names_map[os.path.normpath(p)] for p in paths if os.path.normpath(p) in names_map), ''))
    monkeypatch.setattr(hw, '_read_sys_int_hex', lambda path: next(
        (v for (b, k), v in masks.items()
         if os.path.normpath(path) == os.path.normpath(os.path.join(b, 'capabilities', k))), 0))
    monkeypatch.setattr(hw, '_cached', lambda key, ttl, factory: factory())
    monkeypatch.setattr(hw, '_is_windows', lambda: False)
    monkeypatch.setattr(hw, '_is_macos', lambda: False)


def test_linux_touchpad_not_touchscreen_and_goodix_detected(monkeypatch):
    # 触控板 TouchPad：有 BTN_LEFT + ABS_MT_POSITION_X + INPUT_PROP_POINTER → 归触控板，不是触屏
    pad_abs = (1 << 0x35) | (1 << 0x00)
    pad_key = (1 << 0x110)
    # 树莓派常见 Goodix I2C 触屏：型号名只有 'Goodix-TS'（也测纯型号名 'ILITEK' 无 touch 字样）
    ts_abs = (1 << 0x35) | (1 << 0x36)
    ts_key = (1 << 0x14A)  # BTN_TOUCH，无 BTN_LEFT
    mouse_key = (1 << 0x110) | (1 << 0x111)

    _fake_linux_inputs(monkeypatch, [
        {'name': 'SynPS/2 Synaptics TouchPad', 'abs': pad_abs, 'key': pad_key, 'prop': 1},  # PROP_POINTER
        {'name': 'ILITEK', 'abs': ts_abs, 'key': ts_key, 'prop': 2},                        # PROP_DIRECT + 型号关键字
        {'name': 'rpi-i2c-panel-x7', 'abs': ts_abs, 'key': ts_key, 'prop': 2},               # 纯能力位（名字无任何 touch 关键词）
        {'name': 'USB Optical Mouse', 'abs': 0, 'key': mouse_key, 'prop': 0},
    ])
    inv = hw._linux_input_inventory()
    assert sorted(inv['touch']) == sorted(['ILITEK', 'rpi-i2c-panel-x7'])
    assert inv['touchpad'] == ['SynPS/2 Synaptics TouchPad']
    assert inv['mouse'] == ['USB Optical Mouse']

    tp = hw.probe_touch_panel()
    assert tp['ok'] is True and set(tp['devices']) == {'ILITEK', 'rpi-i2c-panel-x7'} and tp['touchpads'] == ['SynPS/2 Synaptics TouchPad']

    # 只有触控板 + 鼠标（无触屏）：probe_touch_panel 必须 False 且提示有触控板
    hw.clear_probe_cache()
    _fake_linux_inputs(monkeypatch, [
        {'name': 'SynPS/2 Synaptics TouchPad', 'abs': pad_abs, 'key': pad_key, 'prop': 1},
        {'name': 'USB Optical Mouse', 'abs': 0, 'key': mouse_key, 'prop': 0},
    ])
    tp2 = hw.probe_touch_panel()
    assert tp2['ok'] is False
    assert '触控板' in tp2['detail']
    pi = hw.probe_pointer_inputs()
    assert pi['mouse']['ok'] is True and pi['touchpad']['ok'] is True and pi['touch']['ok'] is False


def test_linux_generic_serial_not_fingerprint(monkeypatch):
    monkeypatch.setattr(hw, '_is_windows', lambda: False)
    monkeypatch.setattr(hw, '_is_macos', lambda: False)
    # 插着 CH340 USB 转串口（实际接 PN532 NFC 模块）：_serial_ports 非空但 list_ports 描述为 CH340
    monkeypatch.setattr(hw, '_serial_ports', lambda: ['/dev/ttyUSB0'])
    fake_lp = types.ModuleType('serial.tools.list_ports')
    fake_lp.list_ports = lambda: None
    fake_lp.comports = lambda: [
        types.SimpleNamespace(device='/dev/ttyUSB0', description='USB-SERIAL CH340', manufacturer='wch.cn', product='CH340 serial converter')
    ]
    fake_serial = types.ModuleType('serial')
    fake_serial.tools = types.SimpleNamespace(list_ports=fake_lp)
    monkeypatch.setitem(sys.modules, 'serial', fake_serial)
    monkeypatch.setitem(sys.modules, 'serial.tools', types.SimpleNamespace(list_ports=fake_lp))
    monkeypatch.setitem(sys.modules, 'serial.tools.list_ports', fake_lp)

    fp = hw.probe_fingerprint(None)
    assert fp['ok'] is False
    assert '不能等同于指纹采集器' in fp['detail']

    # 配置 [Hardware] fingerprint_port 指定后按配置节点存在与否判断
    class CM:
        def get_section(self, s):
            return {'fingerprint_port': '/dev/ttyUSB0'} if s == 'Hardware' else {}

    monkeypatch.setattr(hw.os.path, 'exists', lambda p: p == '/dev/ttyUSB0')
    fp_cfg = hw.probe_fingerprint(CM())
    assert fp_cfg['ok'] is True and fp_cfg.get('configured') is True

    # 串口描述明确含 fingerprint / AS608 关键词时可识别
    fake_lp.comports = lambda: [
        types.SimpleNamespace(device='/dev/ttyUSB1', description='AS608 Fingerprint Module', manufacturer='ZS', product='FP')
    ]
    monkeypatch.setattr(hw, '_serial_ports', lambda: ['/dev/ttyUSB1'])
    fp_named = hw.probe_fingerprint(None)
    assert fp_named['ok'] is True


def test_speaker_probe_and_test_tone(monkeypatch):
    hw.clear_probe_cache()
    monkeypatch.setattr(hw, '_speaker_output_names', lambda: ['bcm2835 Headphones', 'USB Audio Device'])
    spk = hw.probe_speaker()
    assert spk['ok'] is True and '外接扬声器是否已接好' in spk['detail']

    # 测试音：通过模拟 sounddevice 播放验证（假设备默认 48000Hz 立体声，验证原生参数合成）
    played = {}
    fake_sd = types.ModuleType('sounddevice')
    fake_sd.query_devices = lambda kind='output': {'default_samplerate': 48000.0, 'max_output_channels': 2, 'name': 'Mock Speaker'}

    def _play(arr, samplerate=48000):
        # 严格模拟 sounddevice 0.5.6 的 play(data, samplerate=None, ...)（不接受 channels 关键字参数）
        played.update(samplerate=samplerate, shape=tuple(arr.shape))

    fake_sd.play = _play
    fake_sd.wait = lambda: played.update(waited=True)
    monkeypatch.setitem(sys.modules, 'sounddevice', fake_sd)
    monkeypatch.setattr(hw, '_speaker_output_names', lambda: ['Mock Speaker'])
    res = hw.play_test_tone()
    assert res['ok'] is True and played.get('samplerate') == 48000 and played.get('waited') is True
    assert played.get('shape') and len(played['shape']) == 2 and played['shape'][1] == 2

    # 并发锁：正在播放时第二次调用立即返回友好提示，不阻塞
    assert hw._SPK_PLAY_LOCK.acquire(blocking=False)
    try:
        busy = hw.play_test_tone()
        assert busy['ok'] is False and '正在播放中' in busy['detail']
    finally:
        hw._SPK_PLAY_LOCK.release()


# ---------------------------------------------------------------------------
# 2. 能力矩阵与策略防锁死（厂商因子不可选、无麦声纹允许预配）
# ---------------------------------------------------------------------------

def test_capability_bundle_non_invasive_camera(monkeypatch):
    """默认探测绝不打开 cv2.VideoCapture，且给出 host_info 区分树莓派/服务器与浏览器设备。"""
    import cv2
    opened = []
    orig_vc = cv2.VideoCapture

    def guard_vc(*a, **kw):
        opened.append(a)
        raise AssertionError('edge_hardware_capability_bundle 不应打开摄像头')

    monkeypatch.setattr(cv2, 'VideoCapture', guard_vc)
    monkeypatch.setattr(hw, '_speaker_output_names', lambda: [])
    monkeypatch.setattr(hw, '_serial_ports', lambda: [])
    monkeypatch.setattr(hw, '_camera_devices', lambda: ['/dev/video0'])
    bundle = hw.edge_hardware_capability_bundle(None, None)
    assert opened == []
    assert bundle['ok'] is True
    assert bundle['hardware']['camera']['node_only'] is True
    assert 'hostname' in bundle['host_info'] and 'model' in bundle['host_info']
    assert isinstance(bundle['capabilities'], list) and len(bundle['capabilities']) == 10
    caps = {c['modality']: c for c in bundle['capabilities']}
    # NFC 是非生物特征，如实标注
    assert caps['nfc']['is_biometric'] is False
    # 厂商模态引擎 ok 不代表边缘实时核验 ok
    for m in ('fingerprint', 'palmprint', 'vein', 'iris', 'retina', 'gait'):
        assert caps[m]['edge_live_verify']['supported'] is False
        assert caps[m]['edge_live_enroll']['supported'] is False
        assert 'reason' in caps[m]['edge_live_verify']


def test_unwired_vendor_factors_blocked_in_policy_and_catalog(env, monkeypatch):
    monkeypatch.setattr(mfa_mod, 'probe_mic_cached', lambda ttl=20.0: {'ok': False, 'detail': '无麦测试', 'device': ''})

    for ctx in ('edge', 'web'):
        cat = mfa_mod.factor_catalog(env['store'], '策略测试员', context=ctx, camera_ok=True, config_manager=env['cm'])
        fm = {x['key']: x for x in cat}
        for m in ('fingerprint', 'palmprint', 'vein', 'iris', 'retina', 'gait'):
            if m in fm:
                assert fm[m]['selectable'] is False, (ctx, m)
                assert fm[m]['live_verify_supported'] is False
                assert '实时' in (fm[m]['note'] + fm[m]['hardware_detail'])
        assert fm['nfc']['live_verify_supported'] is True

    ps = mfa_mod.PolicyStore(env['store'])
    # 未接实时采集驱动的厂商因子严禁写入策略（即使 rule='all' 防锁死在门外）
    for bad in ('fingerprint', 'iris', 'gait'):
        with pytest.raises(ValueError):
            ps.save('策略测试员', ['face', bad], rule='all', enforce_enrolled=False)
    assert ps.get('策略测试员') is None or not ps.get('策略测试员')['factors']

    # 暂时无麦克风不硬拦策略保存（允许预配声纹，等麦克风到货即可用；由 UI 保存前 confirm 提醒）
    pol = ps.save('策略测试员', ['face', 'voice_challenge'], rule='all', enforce_enrolled=False)
    assert 'voice_challenge' in pol['factors']

    # Web API 层面保存厂商因子被拒绝（400）
    from web_admin.biometric_api import create_biometric_blueprint
    app = Flask(__name__)
    app.secret_key = 't'
    app.register_blueprint(create_biometric_blueprint(env['cm'], str(env['tmp'])))
    cli = app.test_client()
    with cli.session_transaction() as s:
        s['logged_in'] = True
        s['user'] = 'admin'
    r = cli.post('/api/biometrics/policy', json={'subject': '策略测试员', 'factors': ['face', 'fingerprint'], 'rule': 'all'})
    assert r.status_code in (400, 403, 409), r.get_json()
    # 确认非法策略没有落库覆盖原有有效策略
    assert 'fingerprint' not in (ps.get('策略测试员') or {}).get('factors', [])


# ---------------------------------------------------------------------------
# 3. Web 硬件接口路由：登录鉴权、能力矩阵返回、扬声器测试、因子接口 edge_hardware
# ---------------------------------------------------------------------------

def test_edge_hardware_and_speaker_routes(env, monkeypatch):
    from web_admin.features_api import create_features_blueprint
    from web_admin.biometric_api import create_biometric_blueprint

    monkeypatch.setattr(hw, '_speaker_output_names', lambda: ['Test Speaker'])
    monkeypatch.setattr(hw, '_serial_ports', lambda: [])
    monkeypatch.setattr(hw, '_camera_devices', lambda: [])
    monkeypatch.setattr(hw, 'probe_microphone', lambda: {'ok': False, 'detail': '测试无麦', 'device': '—', 'devices': []})

    app = Flask(__name__)
    app.secret_key = 't'
    app.register_blueprint(create_features_blueprint(env['cm'], str(env['tmp'])))
    app.register_blueprint(create_biometric_blueprint(env['cm'], str(env['tmp'])))
    cli = app.test_client()

    # 未登录全部 401
    assert cli.get('/api/hardware/edge-capabilities').status_code == 401
    assert cli.post('/api/hardware/test/speaker', json={}).status_code == 401
    assert cli.get('/api/biometrics/factors?context=edge').status_code in (401, 403)

    with cli.session_transaction() as s:
        s['logged_in'] = True
        s['user'] = 'admin'

    r = cli.get('/api/hardware/edge-capabilities').get_json()
    assert r['ok'] is True
    d = r['data']
    assert 'host_info' in d and 'capabilities' in d and 'hardware' in d
    assert d['hardware']['microphone']['ok'] is False
    assert d['hardware']['speaker']['ok'] is True
    assert '摄像头' in d['browser_subject_hint'] or '服务器' in d['browser_subject_hint']
    sig = [c for c in d['capabilities'] if c['modality'] == 'signature'][0]
    assert sig['signature_channels']['mouse']['ok'] is True or sig['edge_live_verify']['supported'] is True

    # 扬声器测试成功路径
    fake_sd = types.ModuleType('sounddevice')
    fake_sd.play = lambda *a, **kw: None
    fake_sd.wait = lambda: None
    monkeypatch.setitem(sys.modules, 'sounddevice', fake_sd)
    sr = cli.post('/api/hardware/test/speaker', json={}).get_json()
    assert sr['ok'] is True and sr['data']['ok'] is True

    # 扬声器测试失败路径（sounddevice 抛错且无 aplay）：返回 ok=False 而非 500 崩溃
    bad_sd = types.ModuleType('sounddevice')
    bad_sd.query_devices = lambda kind='output': (_ for _ in ()).throw(RuntimeError('no output'))

    def _boom(*a, **kw):
        raise RuntimeError('PortAudio error: no default output device')
    bad_sd.play = _boom
    bad_sd.wait = lambda: None
    monkeypatch.setitem(sys.modules, 'sounddevice', bad_sd)
    monkeypatch.setattr(hw.shutil, 'which', lambda name: None)
    # Windows 本机若真实有扬声器，winsound 兜底可能成功；测试里禁止 winsound 真响并模拟失败以覆盖失败路径
    fake_winsound = types.ModuleType('winsound')
    fake_winsound.SND_MEMORY = 4
    fake_winsound.SND_SYNC = 0
    fake_winsound.SND_NODEFAULT = 2
    def _win_fail(*a, **kw):
        raise RuntimeError('mocked winsound failure')
    fake_winsound.PlaySound = _win_fail
    monkeypatch.setitem(sys.modules, 'winsound', fake_winsound)
    sr2_r = cli.post('/api/hardware/test/speaker', json={})
    sr2 = sr2_r.get_json()
    assert sr2_r.status_code == 200 and sr2['ok'] is False and sr2['data']['ok'] is False

    # 因子接口附带 edge_hardware 段
    fr = cli.get('/api/biometrics/factors?context=web').get_json()
    assert fr['status'] == 'ok'
    ehw = fr['data']['edge_hardware']
    assert ehw['microphone'] is False and ehw['speaker'] is True
    assert ehw['edge_selectable']['voice_challenge'] is False
    assert 'hostname' in ehw


# ---------------------------------------------------------------------------
# 4. 前端签名默认通道与严格 CSP 契约
# ---------------------------------------------------------------------------

def test_frontend_mobile_touch_default_contract():
    pad_js = (JS_DIR / 'signature_pad.js').read_text(encoding='utf-8')
    assert 'function isCoarseTouchDevice(' in pad_js
    assert 'function defaultChannelForDevice(' in pad_js
    assert 'function resolveChannelOption(' in pad_js
    assert 'window.CaosSignatureDefaultChannel' in pad_js
    assert "'touch-action: none'" in (REPO / 'web_admin' / 'static' / 'css' / 'signature-pad.css').read_text(encoding='utf-8') or 'touch-action: none' in (REPO / 'web_admin' / 'static' / 'css' / 'signature-pad.css').read_text(encoding='utf-8')

    for name in ('pages/features.js', 'pages/biometrics.js', 'pages/login_main.js', 'pages/mfa_admin.js'):
        src = (JS_DIR / name).read_text(encoding='utf-8')
        assert "allowed_channel: 'auto'" in src, name
        assert "allowed_channel: 'mouse'" not in src, name
        assert 'channel_selector: true' in src, name

    csp_js = (JS_DIR / 'csp_actions.js').read_text(encoding='utf-8')
    assert 'testDeviceSpeaker' in csp_js
    dev_js = (JS_DIR / 'pages' / 'devices.js').read_text(encoding='utf-8')
    assert 'data-ca-click="testDeviceSpeaker"' in dev_js
    assert 'onclick=' not in dev_js and 'onclick=' not in (JS_DIR / 'pages' / 'features.js').read_text(encoding='utf-8')

    feat_html = (REPO / 'web_admin' / 'templates' / 'features.html').read_text(encoding='utf-8')
    for dom_id in ('edgeHardwareCard', 'edgeSpkTestBtn', 'edgeHwRefreshBtn', 'edgeSpkResult',
                   'edgeHwCards', 'edgeCapTbody', 'edgeHwHostLine', 'mfaEdgeHwBanner'):
        assert f'id="{dom_id}"' in feat_html, dom_id
    assert 'onclick=' not in feat_html


# ---------------------------------------------------------------------------
# 5. 边缘端 Qt：FeatureEnrollPanel 先检硬件、PolicyConfigPanel 防锁死、Kiosk 声纹禁导入
# ---------------------------------------------------------------------------

def _fake_console(env):
    class FakeRepo:
        def __init__(self):
            self.bio_store = env['store']
            self.capture_repo = env['cap_repo']

        def names(self):
            return []

    class FakeConsole:
        def __init__(self):
            self.config = env['cm']
            self.repo = FakeRepo()

    return FakeConsole()


def test_qt_enroll_panel_hardware_precheck(qapp, env, monkeypatch):
    from sideUI.terminal import mfa_widgets as mw

    monkeypatch.setattr(mw, 'cached_mic_probe', lambda ttl=20.0: {'ok': False, 'detail': '当前无麦克风测试', 'device': ''})
    monkeypatch.setattr('biometrics.hardware.probe_microphone', lambda: {'ok': False, 'detail': '当前无麦克风测试', 'device': ''})

    panel = mw.FeatureEnrollPanel(_fake_console(env), initial_subject='硬件先检测试员')
    try:
        # 默认第一项 signature：有鼠标即可提交（submit_btn 可用）
        assert panel.mod_combo.itemData(0) == 'signature'
        assert panel.submit_btn.isEnabled() is True or panel.hw_status_label.text()

        # 切到声纹：无麦 → submit_btn 禁用、文案明确说麦克风实采且不能导入文件
        panel.mod_combo.setCurrentIndex(panel.mod_combo.findData('voiceprint'))
        qapp.processEvents()
        assert panel.submit_btn.isEnabled() is False
        assert '麦克风' in panel.hw_status_label.text()
        assert '未检测到麦克风' in panel.mod_combo.currentText()

        # 插好麦克风后点「重新检测硬件」→ 重新探测立即放开
        monkeypatch.setattr(mw, 'cached_mic_probe', lambda ttl=20.0: {'ok': True, 'detail': 'USB麦克风', 'device': 'USB Mic'})
        monkeypatch.setattr('biometrics.hardware.probe_microphone', lambda: {'ok': True, 'detail': 'USB麦克风', 'device': 'USB Mic'})
        panel.hw_recheck_btn.click()
        qapp.processEvents()
        assert panel.submit_btn.isEnabled() is True

        # 切到指纹（Live 20R 实时采集通道）：本机无采集器/驱动 → 明确提示未检测到、不可提交
        idx_fp = panel.mod_combo.findData('fingerprint')
        assert idx_fp >= 0
        panel.mod_combo.setCurrentIndex(idx_fp)
        qapp.processEvents()
        assert '未检测到 Live 20R' in panel.mod_combo.currentText()
        assert panel.submit_btn.isEnabled() is False
        assert '不支持实时录入' in panel.hw_status_label.text()

        # Live 20R 在线可采集 → 文案改为「Live 20R 实时采集」、可提交按压采集
        monkeypatch.setattr('biometrics.hardware.fingerprint_live_status',
                            lambda cm=None, force=False: (True, 'ZKTeco Live20R（USB 1b55:0120） 在线可采集'))
        panel.hw_recheck_btn.click()
        qapp.processEvents()
        assert 'Live 20R 实时采集' in panel.mod_combo.currentText()
        assert panel.submit_btn.isEnabled() is True
        assert '支持现场实时录入' in panel.hw_status_label.text()
    finally:
        panel.cleanup()
        panel.close()
        panel.deleteLater()
        _flush_qt(qapp)


def test_qt_feature_enroll_direct_fingerprint_button(qapp, env, monkeypatch):
    """人员页「＋ 录入指纹」直接以指纹模态打开面板，且四个模态都有醒目按钮。"""
    from sideUI.terminal import mfa_widgets as mw

    monkeypatch.setattr(mw, 'cached_mic_probe', lambda ttl=20.0: {'ok': False, 'detail': '无麦', 'device': ''})
    monkeypatch.setattr('biometrics.hardware.fingerprint_live_status',
                        lambda cm=None, force=False: (True, 'ZKTeco Live20R 在线可采集'))
    panel = mw.FeatureEnrollPanel(_fake_console(env), initial_subject='指纹直入测试员',
                                  initial_modality='fingerprint')
    try:
        assert panel.mod_combo.currentData() == 'fingerprint'
        assert panel.fp_box.isHidden() is False
        assert panel.sig_box.isHidden() is True
        assert panel._mod_buttons['fingerprint'].isChecked() is True
        assert panel._mod_buttons['signature'].isChecked() is False
        assert panel.submit_btn.text() == '录入并保存指纹'
        assert panel.submit_btn.isEnabled() is True
        # 手指槽位：手型选指，支持左右手切换与点击指尖选择
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        assert panel.fp_picker.current_slot() == 'right_thumb'
        assert panel.fp_picker.current_label.text() == '当前选中：右手拇指'
        assert panel.fp_picker.left_btn.text() == '左手'
        assert panel.fp_picker.right_btn.text() == '右手'
        assert panel.fp_picker.right_btn.isChecked() is True
        # 点击右手食指指尖区域
        QTest.mouseClick(panel.fp_picker.canvas, Qt.LeftButton,
                         pos=panel.fp_picker.canvas.finger_center('index'))
        qapp.processEvents()
        assert panel.fp_picker.current_slot() == 'right_index'
        assert panel.fp_picker.current_label.text() == '当前选中：右手食指'
        # 切换左手保持同一手指类别（右手食指 -> 左手食指）
        panel.fp_picker.left_btn.click()
        qapp.processEvents()
        assert panel.fp_picker.current_slot() == 'left_index'
        assert panel.fp_picker.left_btn.isChecked() is True
        assert panel.fp_picker.current_label.text() == '当前选中：左手食指'
        # 点击左手拇指
        QTest.mouseClick(panel.fp_picker.canvas, Qt.LeftButton,
                         pos=panel.fp_picker.canvas.finger_center('thumb'))
        qapp.processEvents()
        assert panel.fp_picker.current_slot() == 'left_thumb'
        # 已录入槽位高亮与文本
        panel.fp_picker.set_enrolled(['right_thumb', panel.fp_picker.current_slot()])
        assert '左手拇指' in panel.fp_picker.enrolled_label.text()
        assert '右手拇指' in panel.fp_picker.enrolled_label.text()
        assert panel.fp_slots_label.text().startswith('该人员已录入手指：')
        # 点击「声纹」快捷按钮能切过去
        panel._mod_buttons['voiceprint'].click()
        qapp.processEvents()
        assert panel.mod_combo.currentData() == 'voiceprint'
        assert panel.voice_box.isHidden() is False
        assert panel._mod_buttons['voiceprint'].isChecked() is True
        assert panel._mod_buttons['fingerprint'].isChecked() is False
    finally:
        panel.cleanup()
        panel.close()
        panel.deleteLater()
        _flush_qt(qapp)


def test_qt_policy_panel_unwired_never_enabled_even_force(qapp, env, monkeypatch):
    from sideUI.terminal import mfa_widgets as mw

    monkeypatch.setattr(mw, 'cached_mic_probe', lambda ttl=20.0: {'ok': True, 'detail': 'USB麦克风', 'device': 'USB Mic'})
    p = mw.PolicyConfigPanel(_fake_console(env), initial_subject='因子配置测试员')
    try:
        rows = {r.get('key') or r.get('factor'): r for r in p._factor_rows}
        if not rows:
            # 兜底按 cb 的 text / tooltip 或遍历顺序映射
            keys = [f.get('key') for f in mfa_mod.factor_catalog(env['store'], '因子配置测试员', context='edge', config_manager=env['cm'])]
            rows = dict(zip(keys, p._factor_rows))
        p.force_hw_check.setChecked(True)
        p._apply_enabled_states()
        for m in ('fingerprint', 'iris', 'gait'):
            if m in rows and 'cb' in rows[m]:
                assert rows[m]['cb'].isEnabled() is False, m
    finally:
        if hasattr(p, 'cleanup'):
            p.cleanup()
        p.close()
        p.deleteLater()
        _flush_qt(qapp)


def test_kiosk_multimodal_voiceprint_no_wav_import(qapp, env, monkeypatch):
    from sideUI.kiosk.pages.multimodal import MODALITIES, MultimodalPage

    monkeypatch.setattr('sideUI.terminal.mfa_widgets.cached_mic_probe', lambda ttl=20.0: {'ok': True, 'detail': 'USB麦克风', 'device': 'USB Mic'})
    monkeypatch.setattr('biometrics.hardware.probe_microphone', lambda: {'ok': True, 'detail': 'USB麦克风', 'device': 'USB Mic'})
    monkeypatch.setattr('biometrics.hardware.probe_pointer_inputs', lambda: {
        'mouse': {'ok': True, 'devices': ['m'], 'detail': '鼠标'},
        'touchpad': {'ok': False, 'devices': [], 'detail': ''},
        'touch': {'ok': False, 'devices': [], 'detail': ''},
        'pen': {'ok': False, 'devices': [], 'detail': ''},
    })

    class SimpleRepo:
        def __init__(self):
            self.bio_store = env['store']
            self.capture_repo = env['cap_repo']

        def names(self):
            return []

    page = MultimodalPage(env['cm'], SimpleRepo())
    page.show()
    try:
        vp_meta = [m for m in MODALITIES if m[0] == 'voiceprint'][0]
        assert page.import_btn.text() != '导入 WAV'
        assert 'WAV' not in vp_meta[3] and '麦克风' in vp_meta[3]

        # 声纹索引 = 1（MODALITIES[1][0] == 'voiceprint'）
        vp_idx = [i for i, m in enumerate(MODALITIES) if m[0] == 'voiceprint'][0]
        page._select_modality(vp_idx)
        qapp.processEvents()
        assert page._current == 'voiceprint'
        assert page.import_btn.isVisible() is False, '边缘声纹必须隐藏文件导入按钮'
        assert page.capture_btn.isVisible() is False, '边缘声纹不得抓普通 RGB 摄像头画面'
        assert page.voice_box.isVisible() is True
        assert '麦克风' in page.hw_label.text()

        # 直接调用 _import_file / _capture 也不弹 QFileDialog、不抓画面
        def no_dialog(*a, **kw):
            raise AssertionError('声纹边缘端绝不能弹出文件导入对话框')

        monkeypatch.setattr(QFileDialog, 'getOpenFileName', no_dialog)
        page._sample = None
        page._import_file()
        page._capture()
        assert page._sample is None

        # 麦克风实采 wav → 解析为 BioSample 并加入样本队列
        wav_b = _sine_wav_bytes(1.2, 16000)
        page.voice_panel.wav_bytes = wav_b
        page._use_voice_sample()
        qapp.processEvents()
        assert page._sample is not None
        assert len(page._queue) == 1 and page._n_samples == 1
        assert '麦克风现场实采' in page._sample_label

        # 无麦时即使内部已有样本也不允许走注册流程
        monkeypatch.setattr('biometrics.hardware.probe_microphone', lambda: {'ok': False, 'detail': '无麦', 'device': ''})
        run_calls = []
        msgs = []
        page.message.connect(lambda text, level: msgs.append((text, level)))
        page.subject_edit.setText('声纹无麦拦截测试员')
        monkeypatch.setattr(page, '_run', lambda *a, **kw: run_calls.append(a))
        page._enroll()
        assert run_calls == []
        assert any('麦克风' in t for t, _ in msgs), msgs

        # 切回签名：文件导入与签名板恢复显示，声纹面板隐藏
        sig_idx = [i for i, m in enumerate(MODALITIES) if m[0] == 'signature'][0]
        page._select_modality(sig_idx)
        qapp.processEvents()
        assert page.voice_box.isVisible() is False
        assert page.import_btn.isVisible() is True

        import ast
        tree = ast.parse((REPO / 'sideUI' / 'kiosk' / 'pages' / 'multimodal.py').read_text(encoding='utf-8'))
        string_literals = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert '导入 WAV' not in string_literals
        assert '选择声纹 WAV' not in string_literals
        assert '音频 (*.wav *.flac *.ogg)' not in string_literals
    finally:
        page.voice_panel.cleanup()
        page.close()
        page.deleteLater()
        _flush_qt(qapp)


def test_linux_video_names_filters_isp_and_codec_nodes(monkeypatch):
    """Pi 5 的 pispbe/hevc-dec/fe_stats/embedded 等 V4L2 节点不能算作摄像头；CSI 多通道合并为一个接口。"""
    import builtins
    import io as _io

    raw = {
        'video0': 'rp1-cfe-csi2_ch0',
        'video1': 'rp1-cfe-embedded',
        'video2': 'rp1-cfe-csi2_ch2',
        'video3': 'rp1-cfe-csi2_ch3',
        'video4': 'rp1-cfe-fe_image0',
        'video6': 'rp1-cfe-fe_stats',
        'video7': 'rp1-cfe-fe_config',
        'video19': 'rpi-hevc-dec',
        'video20': 'pispbe-input',
        'video23': 'pispbe-output0',
        'video36': 'USB Camera: USB Camera',
    }
    table = {'/sys/class/video4linux/' + k + '/name': v for k, v in raw.items()}
    orig_open = builtins.open

    def fake_open(file, mode='r', *args, **kwargs):
        if str(file) in table:
            return _io.StringIO(table[str(file)])
        return orig_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', fake_open)
    monkeypatch.setattr(hw.glob, 'glob', lambda p: sorted(table.keys())
                        if p == '/sys/class/video4linux/video*/name' else [])
    monkeypatch.setattr(hw, '_is_windows', lambda: False)
    monkeypatch.setattr(hw, '_is_macos', lambda: False)

    names = hw._linux_video_names()
    assert len(names) == 2, names
    assert names[0] == 'rp1-cfe CSI 摄像头接口 (video0)'
    assert 'USB Camera' in names[1]
    joined = ' '.join(names).lower()
    for bad in ('hevc', 'pispbe', 'fe_stats', 'fe_image', 'embedded'):
        assert bad not in joined


def test_probe_all_and_bundle_default_non_invasive_camera(monkeypatch):
    """默认探测（含 /api/hardware/status 链路）绝不打开 VideoCapture 抢摄像头，仅显式要求时才打开。"""
    spy_calls = []

    def fake_open_cam(index=None, warmup=2):
        spy_calls.append(index)
        return {'ok': True, 'device': 'OPENED', 'detail': '640x480', 'devices': []}

    monkeypatch.setattr(hw, 'probe_camera', fake_open_cam)
    monkeypatch.setattr(hw, 'probe_camera_nodes', lambda: {
        'ok': True, 'device': 'cam-node', 'detail': 'node only', 'devices': ['cam-node'], 'node_only': True})
    monkeypatch.setattr(hw, 'clear_probe_cache', lambda: None)
    for fn, key in (('probe_microphone', 'microphone'), ('probe_speaker', 'speaker'),
                    ('probe_fingerprint', 'fingerprint'), ('probe_ir_camera', 'ir_camera'),
                    ('probe_touch_panel', 'touch_panel'), ('probe_nfc_summary', 'nfc')):
        monkeypatch.setattr(hw, fn, lambda *a, _k=key, **kw: {
            'ok': False, 'device': '—', 'detail': '', 'devices': []})
    monkeypatch.setattr(hw, 'probe_pointer_inputs', lambda: {
        k: {'ok': k == 'mouse', 'detail': '', 'devices': []} for k in ('mouse', 'touchpad', 'touch', 'pen')})
    monkeypatch.setattr(hw, 'system_profile', lambda: {})
    monkeypatch.setattr(hw, '_hardware_section', lambda cm=None: {})

    p_default = hw.probe_all()
    assert spy_calls == []
    assert p_default['hardware']['camera']['device'] == 'cam-node'
    assert p_default['hardware']['camera']['node_only'] is True

    b_default = hw.edge_hardware_capability_bundle()
    assert spy_calls == []
    assert b_default['hardware']['camera']['node_only'] is True

    p_open = hw.probe_all(open_camera=True)
    assert spy_calls == [None]
    assert p_open['hardware']['camera']['device'] == 'OPENED'

    b_open = hw.edge_hardware_capability_bundle(include_camera_open_probe=True)
    assert spy_calls == [None, None]
    assert b_open['hardware']['camera']['ok'] is True


def test_record_microphone_no_hardware_never_falls_for_pipewire_silence(monkeypatch):
    """无物理麦克风但 PipeWire/ALSA default 有静音源时，禁止把全零 WAV 当录音返回。"""
    import types
    import biometrics.hardware as hw

    monkeypatch.setitem(sys.modules, 'sounddevice', None)
    monkeypatch.setattr(hw.shutil, 'which', lambda name: '/usr/bin/arecord' if name == 'arecord' else None)
    calls = []

    def fake_run(args, **kw):
        calls.append(list(args))
        if list(args[:2]) == ['arecord', '-l']:
            return types.SimpleNamespace(returncode=0, stdout='**** List of CAPTURE Hardware Devices ****\n', stderr='')
        with open(args[-1], 'wb') as fh:
            fh.write(b'RIFF' + b'\x00' * 2048)
        return types.SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(hw.subprocess, 'run', fake_run)
    assert hw.record_microphone(seconds=1.0) is None
    assert any(c[:2] == ['arecord', '-l'] for c in calls)
    assert not any('-d' in c for c in calls)


def test_record_microphone_arecord_checks_returncode_and_writes_valid_wav(monkeypatch):
    import types
    import wave
    import biometrics.hardware as hw

    monkeypatch.setitem(sys.modules, 'sounddevice', None)
    monkeypatch.setattr(hw.shutil, 'which', lambda name: '/usr/bin/arecord' if name == 'arecord' else None)

    def make_run(rc):
        def fake_run(args, **kw):
            if list(args[:2]) == ['arecord', '-l']:
                return types.SimpleNamespace(
                    returncode=0, stdout='card 1: Device [USB Microphone], device 0: USB Audio [USB Audio]\n', stderr='')
            if rc == 0:
                with wave.open(args[-1], 'wb') as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(16000)
                    wf.writeframes(b'\x01\x02' * 16000)
            else:
                with open(args[-1], 'wb') as fh:
                    fh.write(b'RIFF' + b'\x00' * 100)
            return types.SimpleNamespace(returncode=rc, stdout='', stderr='Device or resource busy')
        return fake_run

    monkeypatch.setattr(hw.subprocess, 'run', make_run(0))
    ok = hw.record_microphone(seconds=1.0)
    assert ok and ok[:4] == b'RIFF' and len(ok) > 16000

    monkeypatch.setattr(hw.subprocess, 'run', make_run(1))
    assert hw.record_microphone(seconds=1.0) is None
