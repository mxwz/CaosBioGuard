# -*- coding: utf-8 -*-
"""v0.10.47-dev：浅待机「仅人脸存在性巡检」性能优化与安全边界测试。

核心不变量：
1. 浅待机下只调用 SCRFD 检测器，绝不调用 ArcFace 特征提取（model.get）、
   1:N 比对（_recognize）或 PAD 活体（_gate.check）。
2. 浅待机巡检输出永远 passed=False、liveness=0、name=''、无 embedding。
3. 浅待机仍保留尺寸/长宽比过滤与唤醒所需的人脸计数。
4. 退出浅待机 set_standby_pacing(False) 后，立即恢复完整识别 + 活体链路。
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import numpy as np
import pytest

from sideUI.kiosk.workers import FaceResult, InferenceWorker


class _Cfg:
    def __init__(self, size=256):
        self.size = size

    def get_int(self, section, key, fallback=0):
        if key == 'standby_det_size':
            return int(self.size)
        return fallback

    def get_float(self, section, key, fallback=0.0):
        return float(fallback)

    def get(self, section, key, fallback=''):
        return fallback


class _Det:
    def __init__(self, boxes):
        self.boxes = boxes
        self.calls = []

    def detect(self, img, input_size=None, **kw):
        self.calls.append(input_size)
        arr = np.array(self.boxes, dtype=np.float32).reshape(-1, 5)
        return arr, None


class _FakeFullModel:
    """模拟 InsightFace FaceAnalysis：.get() 跑检测+ArcFace（在浅待机绝不能被调用）。"""

    def __init__(self, det, faces_from_get):
        self.det_model = det
        self.models = {'detection': det}
        self.faces_from_get = faces_from_get
        self.get_calls = 0

    def get(self, frame):
        self.get_calls += 1
        return list(self.faces_from_get)


class _Gate:
    def __init__(self):
        self.calls = 0

    def check(self, frame, bbox, kps=None):
        self.calls += 1
        return SimpleNamespace(passed=True, score=0.99, mode='strict', reasons=[])


def _make_worker(boxes=(), full_faces=(), det_size=256, with_det=True):
    det = _Det(boxes)
    model = _FakeFullModel(det, full_faces) if with_det else _FakeFullModel(None, full_faces)
    if not with_det:
        model.models = {}
    w = InferenceWorker.__new__(InferenceWorker)
    w.config = _Cfg(det_size)
    w._model = model
    w._gate = _Gate()
    w._standby_lock = threading.Lock()
    w._standby_fps = 0.0
    w._standby_presence_only = False
    w._last_infer_ts = 0.0
    w._last_person_ts = 0.0
    w._recognize = lambda emb: ('杨海琦', 0.85, 0.20)
    return w, model, det


def _standby_frame() -> np.ndarray:
    return np.full((720, 1280, 3), 100, dtype=np.uint8)


def test_standby_pacing_toggles_presence_mode_and_off_restores_full():
    w, model, det = _make_worker(
        boxes=[[580, 285, 700, 435, 0.99]],   # 120x150 有效正脸
        full_faces=[],
        det_size=256,
    )
    w.set_standby_pacing(True, 2.0)
    assert w._standby_presence_only is True

    def _forbid_recognize(emb):
        raise AssertionError('浅待机绝不允许做 1:N 身份比对')

    w._recognize = _forbid_recognize
    frame = _standby_frame()

    for _ in range(3):
        res = w._process(frame)
        assert res.faces == 1
        assert res.bbox == pytest.approx([580, 285, 700, 435])
        assert res.passed is False
        assert res.liveness == 0.0
        assert res.name == ''
        assert res.embedding is None

    assert model.get_calls == 0, '浅待机绝不允许调用 model.get（含 ArcFace 特征）'
    assert w._gate.calls == 0, '浅待机绝不允许调用 PAD 活体模型'
    assert det.calls and all(c == (256, 256) for c in det.calls)

    # 退出浅待机：恢复完整 model.get + _recognize + _gate.check
    w.set_standby_pacing(False)
    assert w._standby_presence_only is False
    w._recognize = lambda emb: ('杨海琦', 0.85, 0.20)

    class _FaceObj:
        bbox = np.array([580, 285, 700, 435], dtype=np.float32)
        embedding = np.ones(512, dtype=np.float32)
        kps = np.zeros((5, 2), dtype=np.float32)

    model.faces_from_get = [_FaceObj()]
    res2 = w._process(frame)
    assert model.get_calls == 1
    assert w._gate.calls == 1
    assert res2.passed is True and res2.name == '杨海琦'


def test_presence_filters_small_and_non_frontal_boxes_same_as_full():
    # 720p 短边=720，阈值 0.12*720 = 86.4px
    boxes = [
        [10, 10, 50, 50, 0.95],              # 40x40 太小（背景海报/挂钩）
        [100, 100, 400, 120, 0.95],          # 300x20 细长非正脸比例
        [500, 200, 700, 220, 0.95],          # 200x20 细长非正脸比例
        [580, 285, 700, 435, 0.99],          # 120x150 有效
        [300, 200, 440, 380, 0.98],          # 140x180 更大有效
    ]
    w, model, det = _make_worker(boxes=boxes)
    w.set_standby_pacing(True, 2.0)
    res = w._process(_standby_frame())
    assert res.faces == 2
    assert res.bbox == pytest.approx([300, 200, 440, 380])  # 面积最大有效框
    assert res.passed is False
    assert model.get_calls == 0


def test_presence_no_valid_face_returns_zero():
    w, model, det = _make_worker(boxes=[[10, 10, 40, 40, 0.9]])
    w.set_standby_pacing(True, 2.0)
    res = w._process(_standby_frame())
    assert res.faces == 0 and res.passed is False
    assert model.get_calls == 0


def test_presence_det_size_clamped_and_configurable():
    boxes = [[580, 285, 700, 435, 0.99]]
    w_small, _, det_small = _make_worker(boxes=boxes, det_size=40)
    w_small.set_standby_pacing(True, 2.0)
    w_small._process(_standby_frame())
    assert det_small.calls[-1] == (160, 160)

    w_big, _, det_big = _make_worker(boxes=boxes, det_size=999)
    w_big.set_standby_pacing(True, 2.0)
    w_big._process(_standby_frame())
    assert det_big.calls[-1] == (640, 640)


def test_presence_falls_back_to_full_when_det_model_missing():
    class _FaceObj:
        bbox = np.array([580, 285, 700, 435], dtype=np.float32)
        embedding = np.ones(512, dtype=np.float32)
        kps = np.zeros((5, 2), dtype=np.float32)

    w, model, det = _make_worker(full_faces=[_FaceObj()], with_det=False)
    w.set_standby_pacing(True, 2.0)
    res = w._process(_standby_frame())
    # det_model 缺失时回退完整识别，绝不返回假阳性或崩溃
    assert model.get_calls == 1
    assert res.passed is True


# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 删特征后的会话精确清退（不误踢密码/其他模态会话，内置超管也不漏杀）
# ---------------------------------------------------------------------------
import sys  # noqa: E402
import time  # noqa: E402

from cryptography.fernet import Fernet  # noqa: E402

from biometrics.types import BioTemplate  # noqa: E402


def _load_h046_helpers():
    try:
        from test_hardening_046 import _CM, _FakeDb
    except Exception:
        from tests.test_hardening_046 import _CM, _FakeDb  # type: ignore
    return _CM, _FakeDb


def _make_ctx(tmp_path, monkeypatch, name='s047'):
    _CM, _FakeDb = _load_h046_helpers()
    from web_admin import feature_ops as fops
    from web_admin import app as web_app

    base = tmp_path / name
    base.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)
    monkeypatch.setenv('CAOS_CLOUD_DEVICES_FILE', str(base / 'dd' / 'cloud_devices.json'))
    monkeypatch.setenv('CAOS_FEATURE_SYNC_DISABLE_BG', '1')
    cm = _CM(key)
    cm.sec.setdefault('Kiosk', {})['liveness_mode'] = 'off'
    ctx = fops.FeatureContext(str(base), cm)
    fake_db = _FakeDb()
    monkeypatch.setattr(web_app, 'db_manager', fake_db, raising=False)
    for mod_name, mod in list(sys.modules.items()):
        if mod_name == 'app' and mod is not None and mod is not web_app:
            monkeypatch.setattr(mod, 'db_manager', fake_db, raising=False)
    from biometrics.device_scope import clear_scope_caches
    clear_scope_caches()
    return ctx


def _face_t(val=0.1):
    return BioTemplate(modality='face', arrays={'embedding': np.full(512, val, dtype=np.float32)},
                       meta={'device_scope': 'global'}, quality=0.9)


def _voice_v2_t():
    return BioTemplate(
        modality='voiceprint',
        arrays={'embedding': np.full(192, 0.2, dtype=np.float32)},
        meta={'feature_backend': 'mfcc-vp2', 'vp_version': 2, 'device_scope': 'global'},
        quality=0.85,
    )


def _sig_t(channels=('mouse', 'touch')):
    chs = list(channels)
    return BioTemplate(
        modality='signature',
        arrays={f'{c}__mean': np.full(12, (i + 1) * 0.1, dtype=np.float32) for i, c in enumerate(chs)},
        meta={'channels': {c: {'count': 1} for c in chs},
              'input_types': [c for c in chs if c != 'default'],
              'input_type': '', 'exemplars': len(chs)},
        quality=0.8,
    )


def _sess_for(subj, login_type, base_dir):
    from web_admin import admin_security
    return {
        'logged_in': True,
        'user': subj,
        'login_type': login_type,
        'auth_epoch': admin_security.get_auth_epoch(base_dir, subj),
        'last_active': time.time(),
    }


def test_delete_face_key_revokes_only_face_session_not_password_session(tmp_path, monkeypatch):
    from web_admin import admin_security
    from web_admin.feature_ops import run_action_local

    ctx = _make_ctx(tmp_path, monkeypatch, 'del_face_precise')
    subj = '管理员甲'
    ctx.store.save(subj, _face_t(0.1), device_id='PI5-KIOSK-01', backend='model')
    ctx.store.save(subj, _sig_t(), device_id='caos-terminal-01', backend='model')
    run_action_local(ctx, 'scope', {'subject': subj, 'make_admin': True,
                                    'login_modalities': ['face', 'signature'],
                                    'groups': ['安保']}, 'admin')
    run_action_local(ctx, 'set_password', {'subject': subj, 'password': 'Passw0rd!123'}, 'admin')

    ep_before = admin_security.get_auth_epoch(ctx.base_dir, subj)
    face_s = _sess_for(subj, 'face', ctx.base_dir)
    pw_s = _sess_for(subj, 'password', ctx.base_dir)
    sig_s = _sess_for(subj, 'signature', ctx.base_dir)
    assert admin_security.session_matches_subject(ctx.base_dir, face_s)[0] is True
    assert admin_security.session_matches_subject(ctx.base_dir, pw_s)[0] is True

    run_action_local(ctx, 'delete_feature', {'subject': subj, 'modality': 'face'}, 'admin')
    # 全局 epoch 不变 -> 密码会话与签名会话完全不受影响
    assert admin_security.get_auth_epoch(ctx.base_dir, subj) == ep_before
    assert admin_security.session_matches_subject(ctx.base_dir, pw_s) == (True, '')
    assert admin_security.session_matches_subject(ctx.base_dir, sig_s) == (True, '')
    ok_f, reason_f = admin_security.session_matches_subject(ctx.base_dir, face_s)
    assert ok_f is False and reason_f == 'login_modality_revoked'


def test_builtin_admin_deleted_face_or_voice_session_revoked_precisely(tmp_path, monkeypatch):
    from web_admin import admin_security
    from web_admin.feature_ops import run_action_local

    ctx = _make_ctx(tmp_path, monkeypatch, 'builtin_admin_precise')
    # 内置超管 admin 同时有人脸、v2 声纹模板与密码
    ctx.store.save('admin', _face_t(0.3), device_id='PI5-KIOSK-01', backend='model')
    ctx.store.save('admin', _voice_v2_t(), device_id='PI5-KIOSK-01', backend='model')
    run_action_local(ctx, 'set_password', {'subject': 'admin', 'password': 'AdminPass!456'}, 'admin')

    face_s = _sess_for('admin', 'face', ctx.base_dir)
    vc_s = _sess_for('admin', 'voice_challenge', ctx.base_dir)
    pw_s = _sess_for('admin', 'password', ctx.base_dir)
    assert admin_security.session_matches_subject(ctx.base_dir, face_s)[0] is True
    assert admin_security.session_matches_subject(ctx.base_dir, vc_s)[0] is True
    assert admin_security.session_matches_subject(ctx.base_dir, pw_s)[0] is True

    # 内置超管删掉人脸：只踢 face 会话，密码与声纹会话仍有效（前提：人脸并非唯一钥匙）
    run_action_local(ctx, 'delete_feature', {'subject': 'admin', 'modality': 'face'}, 'admin')
    assert admin_security.session_matches_subject(ctx.base_dir, face_s) == (False, 'login_modality_revoked')
    assert admin_security.session_matches_subject(ctx.base_dir, vc_s) == (True, '')
    assert admin_security.session_matches_subject(ctx.base_dir, pw_s) == (True, '')

    # 内置超管删掉声纹（历史键名 voice_challenge 漏判回归测试）：只踢 voice_challenge 会话，密码会话保留
    run_action_local(ctx, 'delete_feature', {'subject': 'admin', 'modality': 'voiceprint'}, 'admin')
    assert admin_security.session_matches_subject(ctx.base_dir, vc_s) == (False, 'login_modality_revoked')
    assert admin_security.session_matches_subject(ctx.base_dir, pw_s) == (True, '')


def test_delete_partial_signature_channel_does_not_bump_epoch_or_kick_sessions(tmp_path, monkeypatch):
    from web_admin import admin_security
    from web_admin.feature_ops import run_action_local

    ctx = _make_ctx(tmp_path, monkeypatch, 'partial_sig')
    subj = '管理员乙'
    ctx.store.save(subj, _sig_t(('mouse', 'touch')), device_id='caos-terminal-01', backend='model')
    run_action_local(ctx, 'scope', {'subject': subj, 'make_admin': True,
                                    'login_modalities': ['signature']}, 'admin')
    run_action_local(ctx, 'set_password', {'subject': subj, 'password': 'SignPass!789'}, 'admin')

    ep_before = admin_security.get_auth_epoch(ctx.base_dir, subj)
    sig_s = _sess_for(subj, 'signature', ctx.base_dir)
    pw_s = _sess_for(subj, 'password', ctx.base_dir)

    run_action_local(ctx, 'delete_feature',
                     {'subject': subj, 'modality': 'signature', 'channels': ['mouse']}, 'admin')
    assert admin_security.get_auth_epoch(ctx.base_dir, subj) == ep_before
    assert admin_security.session_matches_subject(ctx.base_dir, sig_s) == (True, '')
    assert admin_security.session_matches_subject(ctx.base_dir, pw_s) == (True, '')

    # 删光最后一个通道 signature：此时虽仍有密码可登录，但旧 signature 会话必须精确失效，密码会话不受影响
    run_action_local(ctx, 'delete_feature',
                     {'subject': subj, 'modality': 'signature', 'channels': ['touch']}, 'admin')
    assert admin_security.get_auth_epoch(ctx.base_dir, subj) == ep_before
    assert admin_security.session_matches_subject(ctx.base_dir, sig_s) == (False, 'login_modality_revoked')
    assert admin_security.session_matches_subject(ctx.base_dir, pw_s) == (True, '')


def test_device_id_partial_delete_keeps_modality_key_and_other_sources(tmp_path, monkeypatch):
    from web_admin import admin_security, admin_roles
    from web_admin.feature_ops import run_action_local

    ctx = _make_ctx(tmp_path, monkeypatch, 'dev_partial')
    subj = '管理员丙'
    ctx.store.save(subj, _face_t(0.1), device_id='pi-A', backend='model')
    ctx.store.save(subj, _face_t(0.15), device_id='pi-B', backend='model')
    ctx.store.save(subj, _voice_v2_t(), device_id='pi-A', backend='model')
    ctx.store.save(subj, _voice_v2_t(), device_id='pi-B', backend='model')
    run_action_local(ctx, 'scope', {'subject': subj, 'make_admin': True,
                                    'login_modalities': ['face', 'voice_challenge']}, 'admin')
    run_action_local(ctx, 'set_password', {'subject': subj, 'password': 'DevPass!999'}, 'admin')

    ep0 = admin_security.get_auth_epoch(ctx.base_dir, subj)
    face_s = _sess_for(subj, 'face', ctx.base_dir)
    pw_s = _sess_for(subj, 'password', ctx.base_dir)

    # 只删 pi-A 人脸来源：pi-B 仍在 -> 不应摘 face 钥匙、不应升 epoch、不应踢密码或人脸会话
    run_action_local(ctx, 'delete_feature',
                     {'subject': subj, 'modality': 'face', 'device_id': 'pi-A'}, 'admin')
    assert 'face' in (admin_roles.get_role(ctx.base_dir, subj) or {}).get('login_modalities', [])
    assert admin_security.get_auth_epoch(ctx.base_dir, subj) == ep0
    assert admin_security.session_matches_subject(ctx.base_dir, face_s) == (True, '')
    assert admin_security.session_matches_subject(ctx.base_dir, pw_s) == (True, '')

    # 只删 pi-A 声纹来源：pi-B 仍在 -> 不应摘 voice_challenge 钥匙
    run_action_local(ctx, 'delete_feature',
                     {'subject': subj, 'modality': 'voiceprint', 'device_id': 'pi-A'}, 'admin')
    assert 'voice_challenge' in (admin_roles.get_role(ctx.base_dir, subj) or {}).get('login_modalities', [])

    # 删掉最后一个 pi-B 人脸来源（模态全删）：因仍有密码与声纹钥匙，允许删，face 从钥匙移除，
    # 人脸会话立即精确失效，而密码会话与声纹会话均保留
    run_action_local(ctx, 'delete_feature',
                     {'subject': subj, 'modality': 'face', 'device_id': 'pi-B'}, 'admin')
    lm = (admin_roles.get_role(ctx.base_dir, subj) or {}).get('login_modalities', [])
    assert 'face' not in lm and 'voice_challenge' in lm
    assert admin_security.session_matches_subject(ctx.base_dir, face_s) == (False, 'login_modality_revoked')
    assert admin_security.session_matches_subject(ctx.base_dir, pw_s) == (True, '')

def test_sync_client_sends_device_identity_headers(monkeypatch, tmp_path):
    """SyncClient.flush 必须附带设备私钥头（存在时），并兼容无身份头环境。"""
    import json
    from biometrics import sync as bsync
    outbox = bsync.SyncOutbox(str(tmp_path / 'outbox.db'))
    outbox.enqueue('access', {'subject': '张三'}, key='k-dev-1')
    monkeypatch.setattr('managers.local_edge_device_headers',
                        lambda *a, **k: {'X-Device-UID': 'uid-abc', 'X-Device-SigVer': '2', 'X-Device-Signature': 'sig'})
    seen = {}

    def transport(url, body, headers, timeout):
        seen.update(headers)
        env = json.loads(body)
        return {'accepted': [e['idempotency_key'] for e in env['events']], 'duplicates': []}

    cfg = bsync.SyncConfig(endpoint='http://127.0.0.1:6100/api/sync/events', secret='s', device_id='dev-1', max_attempts=3)
    res = bsync.SyncClient(cfg, outbox, transport).flush()
    assert res['acked'] == 1 and res['failed'] == 0
    assert seen.get('X-Device-UID') == 'uid-abc' and seen.get('X-Device-SigVer') == '2'
    assert outbox.stats().get('acked') == 1


def test_sync_client_403_or_network_never_marks_dead(monkeypatch, tmp_path):
    """反复 403 策略拒绝或断网重试超过 max_attempts 也不转 dead 丢数据。"""
    import urllib.error
    from biometrics import sync as bsync
    outbox = bsync.SyncOutbox(str(tmp_path / 'outbox.db'))
    outbox.enqueue('access', {'subject': '李四'}, key='k-acc-403')
    monkeypatch.setattr('managers.local_edge_device_headers', lambda *a, **k: {})

    def reject_403(url, body, headers, timeout):
        raise urllib.error.HTTPError(url, 403, 'FORBIDDEN', {}, None)

    cfg = bsync.SyncConfig(endpoint='http://127.0.0.1:6100/api/sync/events', secret='s', device_id='dev-1',
                           base_delay=1.0, max_attempts=2)
    client = bsync.SyncClient(cfg, outbox, reject_403)
    for _ in range(6):
        out = client.flush()
        assert out['failed'] == 1
        # 手动把 next_at 拉回当前以便立即重试
        with outbox._conn() as conn:
            conn.execute("UPDATE sync_outbox SET next_at=0 WHERE idempotency_key='k-acc-403'")
    assert outbox.stats().get('dead', 0) == 0
    assert outbox.stats().get('retry', 0) == 1
    rows = outbox.dead_letters()
    assert rows == []

    # 断网异常同样不转 dead
    def net_down(url, body, headers, timeout):
        raise TimeoutError('network unreachable')

    client2 = bsync.SyncClient(cfg, outbox, net_down)
    for _ in range(5):
        client2.flush()
        with outbox._conn() as conn:
            conn.execute("UPDATE sync_outbox SET next_at=0 WHERE idempotency_key='k-acc-403'")
    assert outbox.stats().get('dead', 0) == 0


def test_local_edge_device_headers_real_no_mock(monkeypatch, tmp_path):
    """真实调用（不打桩）local_edge_device_headers 必须返回非空签名头，防 Path 未导入被吞成 {}。"""
    import managers
    tmp_ini = tmp_path / 'edge.ini'
    tmp_ini.write_text('[Sync]\ndevice_id = test-dev-1\n[Identity]\nuid = uid-test-047\n', encoding='utf-8')
    monkeypatch.setenv('CAOS_RUNTIME_SPLIT_INI', '1')
    monkeypatch.setenv('CAOS_EDGE_CONFIG', str(tmp_ini))
    if hasattr(managers.local_edge_device_headers, '_clients'):
        delattr(managers.local_edge_device_headers, '_clients')
    h = managers.local_edge_device_headers()
    assert isinstance(h, dict) and h.get('X-Device-UID') == 'uid-test-047'
    assert h.get('X-Device-Signature') and h.get('X-Device-PubKey') and h.get('X-Device-SigVer') == '2'
    # 密钥生成在 tmp_path 下，不碰仓库真实密钥
    assert (tmp_path / 'sideUI' / 'dd' / 'identity' / 'edge_key.pem').exists()
