# -*- coding: utf-8 -*-
"""生物特征认证安全专项加固回归测试（v0.10.37-dev）。

覆盖本专项审计确认的攻击向量（先红后绿）：
1. 插件 ID 路径穿越 / 任意目录删除 / 非超管会话安装启用插件执行代码
2. Web 后台签名登录接受静态签名图片重放
3. Web 后台人脸登录无 PAD 活体（拿照片即可登录）
4. MFA `evaluate_factors` 人脸活体默认关闭且可被客户端 False 覆盖、签名静态图跳活体
5. 声纹挑战空 subject 匿名申领跨人使用 + 申领/核验接口无频控
6. 普通管理员策略/NFC 解绑 403（与本人/员工管理权限不一致）及超管/同级越权保护
7. 边缘现场 NFC 核验可被手输卡号冒充实体卡（键盘 HID 读卡器高速突发放行）
"""
import base64
import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from cryptography.fernet import Fernet
from flask import Flask

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

_REPO = Path(__file__).resolve().parents[1]
for _p in (str(_REPO), str(_REPO / 'web_admin')):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from biometrics import (  # noqa: E402
    BioSample,
    BioTemplateStore,
    BiometricService,
    build_biometric_registry,
)
from biometrics import mfa as mfa_mod  # noqa: E402
from biometrics.plugins.manager import PluginManager  # noqa: E402
from biometrics.plugins.manifest import PLUGIN_SCHEMA_VERSION, PluginManifest  # noqa: E402
from biometrics.plugins.package import PluginPackage  # noqa: E402
from biometrics.types import MatchResult  # noqa: E402
from tests.test_signature_flow import (  # noqa: E402
    hand_strokes,
    render_clean_stroke_image,
    signature_sample,
)


@pytest.fixture(scope='module')
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _manifest(**overrides) -> PluginManifest:
    data = {
        'schema_version': PLUGIN_SCHEMA_VERSION,
        'plugin_id': 'caos.demo.face',
        'name': '测试插件',
        'version': '1.0.0',
        'vendor': 'caos-test',
        'modalities': ['face'],
        'platforms': ['windows-x64'],
        'adapter_class': 'adapter.Adapter',
    }
    data.update(overrides)
    return PluginManifest(**data)


@pytest.fixture()
def bio_env(tmp_path, monkeypatch):
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)

    class CM:
        def __init__(self):
            self.sec = {}

        def get_web_admin_config(self):
            return {'token': 'sec-hardening-token'}

        def get_section(self, name):
            return dict(self.sec.get(name, {}))

        def set_section(self, name, values):
            self.sec.setdefault(name, {}).update(values)

        def get_encryption_key(self):
            return key

    cm = CM()
    store = BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'), config_manager=cm)
    registry = build_biometric_registry(config_manager=cm)
    service = BiometricService(registry, store, config_manager=cm)

    from web_admin.biometric_api import create_biometric_blueprint
    app = Flask(__name__)
    app.secret_key = 'sec-hardening-test-key'
    bp = create_biometric_blueprint(cm, str(tmp_path))
    app.register_blueprint(bp)
    return {
        'tmp': tmp_path, 'cm': cm, 'store': store, 'service': service,
        'app': app, 'client': app.test_client(),
    }


def _login(client, user='admin', bearer=False):
    with client.session_transaction() as s:
        s['logged_in'] = True
        s['user'] = user
        s['last_active'] = time.time()
        s.permanent = True
    return {'Authorization': 'Bearer sec-hardening-token'} if bearer else {}


def _png_b64(img: np.ndarray) -> str:
    return base64.b64encode(cv2.imencode('.png', img)[1].tobytes()).decode('ascii')


# ---------------------------------------------------------------------------
# 1. 插件 ID 路径穿越与插件管理越权
# ---------------------------------------------------------------------------

def test_plugin_id_manifest_rejects_traversal():
    for bad_id in ('../../dd', '..\\dd', '/abs/path', 'C:/x', 'a/b', '.hidden',
                   'a..b', '..', 'x' * 200, 'name;rm', ''):
        with pytest.raises(ValueError, match='plugin_id'):
            _manifest(plugin_id=bad_id).validate()

    for good_id in ('caos.demo.face', 'demo_plugin', 'Vendor.FacePad2'):
        _manifest(plugin_id=good_id).validate()


def test_plugin_manifest_rejects_unsafe_resource_paths():
    with pytest.raises(ValueError):
        _manifest(model_path='../../edge.ini').validate()
    with pytest.raises(ValueError):
        _manifest(license_path='/etc/passwd').validate()
    with pytest.raises(ValueError):
        _manifest(native_libraries={'windows-x64': '../../evil.dll'}).validate()
    with pytest.raises(ValueError):
        _manifest(adapter_class='foo-bar.Baz').validate()
    _manifest(model_path='models/pad.onnx', adapter_class='adapter.MyFace',
              native_libraries={'windows-x64': 'lib/pad.dll'}).validate()


def test_plugin_install_never_deletes_outside_plugin_root(tmp_path, monkeypatch):
    victim = tmp_path / 'outside_victim'
    victim.mkdir()
    sentinel = victim / 'keep.txt'
    sentinel.write_text('DO NOT DELETE', encoding='utf-8')

    src = tmp_path / 'pkg_src'
    src.mkdir()
    (src / 'plugin.toml').write_text('plugin_id = "caos.demo.face"\n', encoding='utf-8')
    (src / 'adapter.py').write_text('class Adapter:\n    pass\n', encoding='utf-8')

    root_dir = tmp_path / 'plugins_root'
    root_dir.mkdir()
    pm = PluginManager(str(root_dir), allow_unsigned=True)
    # 绕过静态 from_dict 直接伪造内存 manifest 对象，验证 install() 自身的路径约束双保险
    malicious_manifest = _manifest(plugin_id='../outside_victim')

    def fake_open(path, *args, **kwargs):
        return SimpleNamespace(
            root=src,
            manifest=malicious_manifest,
            manifest_path=src / 'plugin.toml',
        )

    monkeypatch.setattr(PluginPackage, 'open', staticmethod(fake_open))
    with pytest.raises((ValueError, PermissionError)):
        pm.install(str(src))

    assert sentinel.exists() and sentinel.read_text(encoding='utf-8') == 'DO NOT DELETE'


def test_plugin_write_endpoints_require_super_admin(bio_env):
    from web_admin import admin_roles
    base = str(bio_env['tmp'])
    admin_roles.set_role(base, '王管', ['face'])
    client = bio_env['client']

    _login(client, user='王管')
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, 'w') as zf:
        zf.writestr('plugin.toml', 'plugin_id = "caos.fake"\n')
    zip_bytes = zip_buf.getvalue()

    r1 = client.post('/api/biometrics/plugins/install',
                     data={'file': (io.BytesIO(zip_bytes), 'p.zip')},
                     content_type='multipart/form-data')
    r2 = client.post('/api/biometrics/plugins/enable', json={'plugin_id': 'caos.fake'})
    r3 = client.post('/api/biometrics/plugins/disable', json={'plugin_id': 'caos.fake'})
    assert (r1.status_code, r2.status_code, r3.status_code) == (403, 403, 403)
    r_health = client.get('/api/biometrics/plugins/health?plugin_id=caos.fake')
    assert r_health.status_code == 403

    _login(client, user='admin')
    r4 = client.post('/api/biometrics/plugins/enable', json={'plugin_id': 'caos.nonexistent_xyz'})
    assert r4.status_code == 400  # 超管通过守卫，仅因插件不存在而 400


# ---------------------------------------------------------------------------
# 2. Web 后台签名登录拒绝静态图片重放
# ---------------------------------------------------------------------------

def test_signature_login_rejects_static_image_replay(bio_env):
    from features_api import verify_signature_login
    service = bio_env['service']
    cm = bio_env['cm']
    r = service.enroll('admin', 'signature', [signature_sample(3, v, 'mouse') for v in range(3)],
                       device_id='admin', replace_lower_quality=True)
    assert r.ok, r.issues

    # 攻击者拿到签名截图（已录入签名渲染成 PNG）
    img = render_clean_stroke_image(hand_strokes(3, 1, 'mouse'), shape=(200, 500))
    b64 = _png_b64(img)
    static_res = verify_signature_login(cm, str(bio_env['tmp']), image_data=b64, input_type='mouse')
    assert static_res.passed is False

    # 正常现场手写动态笔迹不受影响
    pts = hand_strokes(3, 1, 'mouse')
    dyn_res = verify_signature_login(
        cm, str(bio_env['tmp']),
        strokes_raw=json.dumps(pts), input_type='mouse', t_unit='s')
    assert dyn_res.passed is True, dyn_res.details


# ---------------------------------------------------------------------------
# 3. Web 后台人脸登录必须有 PAD 活体
# ---------------------------------------------------------------------------

@pytest.fixture()
def web_login_env(tmp_path, monkeypatch):
    import app as web_app  # web_admin/app.py
    import biometrics.liveness as liveness_mod

    web_app.app.config['TESTING'] = True
    web_app._LOGIN_ATTEMPTS.clear()
    web_app._LOOPBACK_FAIL_TS.clear()
    monkeypatch.setattr(web_app.db_manager, 'add_admin_log', lambda *a, **k: True)
    monkeypatch.setattr(web_app, '_admin_role_for_login',
                       lambda name: {'is_admin': True, 'login_modalities': ['face']} if name == 'admin' else None)

    face = SimpleNamespace(
        bbox=np.array([40.0, 30.0, 180.0, 190.0], dtype=np.float32),
        kps=np.zeros((5, 2), dtype=np.float32),
        embedding=np.ones(512, dtype=np.float32),
    )
    fake_face_app = SimpleNamespace(get=lambda img: [face])
    monkeypatch.setattr(web_app.app, 'face_app', fake_face_app, raising=False)
    monkeypatch.setattr(web_app, 'load_face_model', lambda: True)
    monkeypatch.setattr(web_app.db_manager, 'find_best_match',
                       lambda emb: ('admin', 0.95, 'admin', None))
    import biometrics.pad_iic as pad_iic_mod

    web_app.app.config['TESTING'] = True
    web_app._LOGIN_ATTEMPTS.clear()
    web_app._LOOPBACK_FAIL_TS.clear()
    monkeypatch.setattr(web_app.db_manager, 'add_admin_log', lambda *a, **k: True)
    monkeypatch.setattr(web_app, '_admin_role_for_login',
                       lambda name: {'is_admin': True, 'login_modalities': ['face']} if name == 'admin' else None)

    face = SimpleNamespace(
        bbox=np.array([40.0, 30.0, 180.0, 190.0], dtype=np.float32),
        kps=np.zeros((5, 2), dtype=np.float32),
        embedding=np.ones(512, dtype=np.float32),
    )
    fake_face_app = SimpleNamespace(get=lambda img: [face])
    monkeypatch.setattr(web_app.app, 'face_app', fake_face_app, raising=False)
    monkeypatch.setattr(web_app, 'load_face_model', lambda: True)
    monkeypatch.setattr(web_app.db_manager, 'find_best_match',
                       lambda emb: ('admin', 0.95, 'admin', None))
    monkeypatch.setattr(pad_iic_mod, 'load_default_pad_model', lambda *a, **k: object())

    real_get_section = web_app.config_manager.get_section

    def _get_section(name):
        d = dict(real_get_section(name) or {})
        if name == 'Kiosk':
            d['liveness_mode'] = 'strict'
            d.setdefault('liveness_threshold', '0.60')
        return d

    monkeypatch.setattr(web_app.config_manager, 'get_section', _get_section)
    client = web_app.app.test_client()

    yield {'web_app': web_app, 'liveness_mod': liveness_mod, 'client': client}

    web_app._LOGIN_ATTEMPTS.clear()
    web_app._LOOPBACK_FAIL_TS.clear()


def test_web_face_login_blocks_photo_when_liveness_fails(web_login_env, monkeypatch):
    liveness_mod = web_login_env['liveness_mod']
    client = web_login_env['client']

    monkeypatch.setattr(
        liveness_mod.FaceLivenessDetector, 'evaluate',
        lambda self, bgr, bbox=None, kps=None: liveness_mod.LivenessReport(
            passed=False, score=0.18, mode='model', reasons=['photo'], spoof_type='print'))

    img_b64 = _png_b64(np.full((240, 240, 3), 140, np.uint8))
    resp = client.post('/login', data={'login_type': 'face', 'image_data': img_b64},
                       environ_base={'REMOTE_ADDR': '10.210.1.11'})
    assert resp.status_code in (302, 200)
    with client.session_transaction() as s:
        assert not s.get('logged_in'), 'PAD 判为翻拍的照片不应登录后台！'


def test_web_face_login_blocks_when_strict_model_missing(web_login_env, monkeypatch):
    import biometrics.pad_iic as pad_iic_mod
    liveness_mod = web_login_env['liveness_mod']
    client = web_login_env['client']
    monkeypatch.setattr(pad_iic_mod, 'load_default_pad_model', lambda *a, **k: None)
    monkeypatch.setattr(
        liveness_mod.FaceLivenessDetector, 'evaluate',
        lambda self, bgr, bbox=None, kps=None: liveness_mod.LivenessReport(
            passed=True, score=0.72, mode='heuristic', reasons=['启发式通过']))

    img_b64 = _png_b64(np.full((240, 240, 3), 140, np.uint8))
    client.post('/login', data={'login_type': 'face', 'image_data': img_b64},
                environ_base={'REMOTE_ADDR': '10.210.1.12'})
    with client.session_transaction() as s:
        assert not s.get('logged_in'), 'strict 模式下 PAD 模型缺失绝不能降级放行后台登录'


def test_web_face_login_live_person_succeeds_and_lockout_enforced(web_login_env, monkeypatch):
    web_app = web_login_env['web_app']
    liveness_mod = web_login_env['liveness_mod']
    client = web_login_env['client']

    monkeypatch.setattr(
        liveness_mod.FaceLivenessDetector, 'evaluate',
        lambda self, bgr, bbox=None, kps=None: liveness_mod.LivenessReport(
            passed=True, score=0.95, mode='model', reasons=['真人']))

    img_b64 = _png_b64(np.full((240, 240, 3), 140, np.uint8))
    resp = client.post('/login', data={'login_type': 'face', 'image_data': img_b64},
                       environ_base={'REMOTE_ADDR': '10.210.1.13'})
    assert resp.status_code == 302
    with client.session_transaction() as s:
        assert s.get('logged_in') is True and s.get('user') == 'admin'

    # 活体失败连续 5 次后第 6 次触发 429 锁定（防无限人脸喷洒）
    web_app._LOGIN_ATTEMPTS.clear()
    web_app._LOOPBACK_FAIL_TS.clear()
    monkeypatch.setattr(
        liveness_mod.FaceLivenessDetector, 'evaluate',
        lambda self, bgr, bbox=None, kps=None: liveness_mod.LivenessReport(
            passed=False, score=0.1, mode='model', reasons=['photo'], spoof_type='print'))
    max_att = int(getattr(web_app, '_LOGIN_MAX_FAILURES', 5))
    for _ in range(max_att):
        r = client.post('/login', data={'login_type': 'face', 'image_data': img_b64},
                        environ_base={'REMOTE_ADDR': '10.210.1.14'})
        assert r.status_code == 302
    r_next = client.post('/login', data={'login_type': 'face', 'image_data': img_b64},
                         environ_base={'REMOTE_ADDR': '10.210.1.14'})
    assert r_next.status_code == 429


# ---------------------------------------------------------------------------
# 4. evaluate_factors 人脸活体默认策略 + 签名强制动态活体
# ---------------------------------------------------------------------------

def test_mfa_evaluate_factors_rejects_static_signature_and_liveness_flag(bio_env, monkeypatch):
    service = bio_env['service']
    store = bio_env['store']
    cm = bio_env['cm']

    r = service.enroll('签名戊', 'signature', [signature_sample(3, v, 'mouse') for v in range(3)],
                       device_id='self', replace_lower_quality=True)
    assert r.ok, r.issues

    pts = hand_strokes(3, 1, 'mouse')
    static_img = render_clean_stroke_image(pts, shape=(200, 500))
    pol = {'factors': ['signature'], 'rule': 'all', 'enforce_enrolled': True}
    out_static = mfa_mod.evaluate_factors(
        service, store, '签名戊', {'signature': BioSample.image(static_img)},
        policy=pol, config_manager=cm)
    assert out_static['passed'] is False
    assert out_static['results']['signature']['state'] in ('fail', 'error')

    seen = {}
    orig_match_one = service.match_one

    def spy_match_one(modality, sample, *args, **kwargs):
        seen[modality] = kwargs.get('require_liveness')
        if modality == 'face':
            return MatchResult(modality='face', score=0.95, threshold=0.5, passed=True, subject='face主体')
        return orig_match_one(modality, sample, *args, **kwargs)

    monkeypatch.setattr(service, 'match_one', spy_match_one)
    dyn_pts = hand_strokes(3, 0, 'mouse')
    out_dyn = mfa_mod.evaluate_factors(
        service, store, '签名戊', {'signature': BioSample.strokes(dyn_pts, input_type='mouse')},
        policy=pol, config_manager=cm)
    assert seen.get('signature') is True, '签名核验必须开启笔迹活体'
    assert out_dyn['passed'] is True

    # 人脸：默认（require_face_liveness=None）按 Kiosk.liveness_mode 决定
    orig_entry = mfa_mod._entry_for_factor
    monkeypatch.setattr(mfa_mod, '_entry_for_factor',
                        lambda s, subj, f: ('face_tmpl' if f == 'face' else orig_entry(s, subj, f)))
    face_sample = BioSample.image(np.full((200, 200, 3), 128, np.uint8))
    face_pol = {'factors': ['face'], 'rule': 'all', 'enforce_enrolled': False}
    seen.clear()
    mfa_mod.evaluate_factors(service, store, '任何人', {'face': face_sample},
                             policy=face_pol, require_face_liveness=None, config_manager=cm)
    assert seen.get('face') is True, '默认 strict 模式下人脸核验必须开活体'

    seen.clear()
    mfa_mod.evaluate_factors(service, store, '任何人', {'face': face_sample},
                             policy=face_pol, require_face_liveness=False, config_manager=cm)
    assert seen.get('face') is False

    cm.sec['Kiosk'] = {'liveness_mode': 'off'}
    seen.clear()
    mfa_mod.evaluate_factors(service, store, '任何人', {'face': face_sample},
                             policy=face_pol, require_face_liveness=None, config_manager=cm)
    assert seen.get('face') is False

    cm.sec['Kiosk'] = {'liveness_mode': 'adaptive'}
    seen.clear()
    mfa_mod.evaluate_factors(service, store, '任何人', {'face': face_sample},
                             policy=face_pol, require_face_liveness=None, config_manager=cm)
    assert seen.get('face') is True


# ---------------------------------------------------------------------------
# 5/6. API 级：活体强制、挑战绑定主体与频控、核验频控、普通管理员范围
# ---------------------------------------------------------------------------

def test_api_mfa_verify_server_enforces_face_liveness(bio_env, monkeypatch):
    calls = {}

    def fake_eval(service, store, subject, samples, **kwargs):
        calls.update(kwargs)
        return {'passed': False, 'done': True, 'missing': [], 'results': {},
                'reason': 'spy', 'configured': True, 'rule': 'all', 'factors': ['face']}

    monkeypatch.setattr(mfa_mod, 'evaluate_factors', fake_eval)
    client = bio_env['client']
    _login(client, user='admin')
    img_b64 = _png_b64(np.full((160, 160, 3), 128, np.uint8))

    r = client.post('/api/biometrics/verify/mfa', json={
        'subject': '目标甲',
        'override_policy': {'factors': ['face'], 'rule': 'all'},
        'require_face_liveness': False,
        'samples': {'face': {'image_base64': img_b64}},
    })
    assert r.status_code == 200
    assert calls.get('require_face_liveness') is not False, 'API 不得接受客户端传 False 关闭人脸活体'


def test_api_voice_challenge_requires_subject_and_rate_limits(bio_env):
    client = bio_env['client']
    _login(client, user='admin')

    r_empty = client.post('/api/biometrics/voice/challenge', json={})
    assert r_empty.status_code == 400
    r_blank = client.post('/api/biometrics/voice/challenge', json={'subject': '   '})
    assert r_blank.status_code == 400

    codes = [client.post('/api/biometrics/voice/challenge',
                         json={'subject': '频控目标'}).status_code for _ in range(65)]
    assert 429 in codes, '声纹口令申领必须有限频，不能无限刷口令'


def test_api_verify_and_mfa_endpoints_rate_limit_probe_abuse(bio_env, monkeypatch):
    def fake_eval(service, store, subject, samples, **kwargs):
        return {'passed': False, 'done': True, 'missing': [], 'results': {},
                'reason': 'fail', 'configured': True, 'rule': 'all', 'factors': ['face']}

    monkeypatch.setattr(mfa_mod, 'evaluate_factors', fake_eval)
    img_b64 = _png_b64(np.full((160, 160, 3), 128, np.uint8))

    client = bio_env['client']
    _login(client, user='admin')
    codes = []
    for _ in range(70):
        r = client.post('/api/biometrics/verify/mfa', json={
            'subject': '爆破对象',
            'override_policy': {'factors': ['face'], 'rule': 'all'},
            'samples': {'face': {'image_base64': img_b64}},
        })
        codes.append(r.status_code)
    assert 429 in codes, '/verify/mfa 无限次调用会被用于分数/阈值探测打靶'

    def fake_verify_1n(self, *a, **k):
        return {'passed': False, 'match': None, 'results': []}

    monkeypatch.setattr(BiometricService, 'verify_1n', fake_verify_1n)
    sig_strokes = hand_strokes(3, 0, 'mouse')
    v_codes = []
    for _ in range(80):
        r = client.post('/api/biometrics/verify', json={
            'modality': 'signature', 'threshold': 0.1,
            'strokes': sig_strokes, 'input_type': 'mouse',
        })
        v_codes.append(r.status_code)
    assert 429 in v_codes, '/verify 核验接口也必须有服务端频控'


def test_ordinary_admin_policy_and_nfc_unbind_scope(bio_env):
    from web_admin import admin_roles
    base = str(bio_env['tmp'])
    admin_roles.set_role(base, '王管', ['face'])
    admin_roles.set_role(base, '赵管', ['face'])

    client = bio_env['client']
    _login(client, user='王管')

    # 本人和员工：可设置/删除策略
    for subj in ('王管', '普通员工丙'):
        r = client.post('/api/biometrics/policy', json={
            'subject': subj, 'factors': ['signature'], 'rule': 'all', 'enforce_enrolled': False})
        assert r.status_code == 200, f'普通管理员应能维护本人/普通员工 {subj} 的策略，实得 {r.status_code}'

    # 不能改超管 admin 或同级管理员赵管
    r_admin = client.post('/api/biometrics/policy', json={
        'subject': 'admin', 'factors': ['face'], 'rule': 'all', 'enforce_enrolled': False})
    assert r_admin.status_code == 403
    r_peer = client.post('/api/biometrics/policy', json={
        'subject': '赵管', 'factors': ['face'], 'rule': 'all', 'enforce_enrolled': False})
    assert r_peer.status_code == 403

    # 删除策略同理：本人可删、超管/同级不可删
    r_del_own = client.post('/api/biometrics/policy/delete', json={'subject': '王管'})
    assert r_del_own.status_code == 200
    r_del_admin = client.open('/api/biometrics/policy', method='DELETE', json={'subject': 'admin'})
    assert r_del_admin.status_code == 403

    # NFC 解绑：给王管先绑一张卡，本人可解，超管不可碰
    r_bind_self = client.post('/api/biometrics/enroll', json={
        'subject': '王管', 'modality': 'nfc', 'uid': '04:a3:12:34'})
    assert r_bind_self.status_code == 200, r_bind_self.get_json()
    from biometrics import nfc as nfc_mod
    nfc_dev_id = nfc_mod.card_slot_device_id('04a31234')
    r_nfc_admin = client.post('/api/biometrics/nfc/cards/delete', json={
        'subject': 'admin', 'device_id': 'nfc_' + 'a' * 16})
    assert r_nfc_admin.status_code == 403
    r_nfc_self = client.post('/api/biometrics/nfc/cards/delete', json={
        'subject': '王管', 'device_id': nfc_dev_id})
    assert r_nfc_self.status_code == 200, r_nfc_self.get_json()

    # 未授予管理员角色的普通会话仍然 403
    _login(client, user='路人丁')
    r_normal = client.post('/api/biometrics/policy', json={
        'subject': '普通员工丙', 'factors': ['face'], 'rule': 'all', 'enforce_enrolled': False})
    assert r_normal.status_code == 403
    r_del_other = client.delete('/api/biometrics/subjects/普通员工丙')
    assert r_del_other.status_code == 403, '非管理员会话不能删除其他普通员工的生物模板'
    r_nfc_other = client.post('/api/biometrics/nfc/cards/delete', json={
        'subject': '普通员工丙', 'device_id': 'nfc_' + 'a' * 16})
    assert r_nfc_other.status_code == 403

    # 超管不受限
    _login(client, user='admin')
    r_super = client.post('/api/biometrics/policy', json={
        'subject': '赵管', 'factors': ['face'], 'rule': 'all', 'enforce_enrolled': False})
    assert r_super.status_code == 200


# ---------------------------------------------------------------------------
# 7. 边缘现场 NFC 核验禁止手输卡号，只允许实体读卡突发输入
# ---------------------------------------------------------------------------

def _key_event(ch: str):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    return QKeyEvent(QEvent.Type.KeyPress, ord(ch.upper()), Qt.KeyboardModifier.NoModifier, ch)


def test_nfc_verify_widget_rejects_manual_input_allows_hid_reader(qapp, monkeypatch):
    from sideUI.terminal import mfa_widgets as mw

    nc = mw.NfcCaptureWidget(mode='verify')
    try:
        emitted = []
        nc.cardConfirmed.connect(lambda u: emitted.append(u))

        # 情形 A：人手逐字敲击（每次按键间隔 120ms）→ 拒绝，不发出 cardConfirmed
        fake_now = [5000.0]
        monkeypatch.setattr(mw.time, 'monotonic', lambda: fake_now[0])
        for ch in '04A31234':
            fake_now[0] += 0.12
            nc.uid_edit.keyPressEvent(_key_event(ch))
        ret = nc.confirm_from_input()
        assert ret == '' and emitted == [] and nc.uid_hex == ''

        # 情形 B：无按键轨迹直接 setText / 粘贴 → 拒绝
        nc.uid_edit.clear()
        nc.uid_edit.setText('04A31234')
        ret_b = nc.confirm_from_input()
        assert ret_b == '' and emitted == [] and nc.uid_hex == ''

        # 情形 C：USB HID 键盘读卡器突发输入（4ms/字符）→ 放行
        nc.uid_edit.clear()
        for ch in '04a31234':
            fake_now[0] += 0.004
            nc.uid_edit.keyPressEvent(_key_event(ch))
        ret_c = nc.confirm_from_input()
        assert ret_c == '04A31234' and emitted == ['04A31234']

        # 情形 D：录入面板（enroll）仍允许维护人员手动录入
        nc_enroll = mw.NfcCaptureWidget(mode='enroll')
        try:
            nc_enroll.uid_edit.setText('04:a3:12:34')
            assert nc_enroll.confirm_from_input() == '04A31234'
        finally:
            nc_enroll.close()
            nc_enroll.deleteLater()
    finally:
        nc.close()
        nc.deleteLater()
