"""签名登录 / 分通道三次校准 / 风格校对回归测试。"""

from __future__ import annotations

import base64
import json
import math
from pathlib import Path
from unittest import mock

import cv2
import numpy as np
import pytest
from flask import Flask

from biometrics.base import cosine_score
from biometrics.engines.signature import SignatureEngine
from biometrics.service import BiometricService
from biometrics.store import BioTemplateStore
from biometrics.types import BioSample, BioTemplate


def _bezier(ctrl, n=160):
    ctrl = np.asarray(ctrl, dtype=np.float64)
    t = np.linspace(0.0, 1.0, n)[:, None]
    return ((1 - t) ** 3 * ctrl[0] + 3 * (1 - t) ** 2 * t * ctrl[1]
            + 3 * (1 - t) * t ** 2 * ctrl[2] + t ** 3 * ctrl[3])


def hand_strokes(style: int = 2, variant: int = 0, input_type: str = 'mouse',
                 tempo: float = 1.0, aspect_bias: float = 1.0):
    """带自然形变与节奏波动的模拟完整签名，逻辑坐标空间 1000×400。"""
    srng = np.random.default_rng(1000 + style * 37)
    count = 3 + (style % 3)
    base_strokes = []
    for s in range(count):
        x0 = 90 + s * (820 / max(count, 1)) + srng.uniform(-25, 25)
        y0 = srng.uniform(70, 290)
        dx = srng.uniform(130, 260)
        dy = srng.uniform(-110, 110)
        base_strokes.append(np.array([
            (x0, y0),
            (x0 + dx * 0.3, y0 + srng.uniform(-140, 140)),
            (x0 + dx * 0.7, y0 + srng.uniform(-140, 140)),
            (x0 + dx, y0 + dy),
        ]))

    vr = np.random.default_rng(style * 10007 + variant * 131 + 17)
    angle = math.radians(vr.normal(0, 2.8))
    slant = vr.normal(0, 0.045)
    sx = vr.uniform(0.92, 1.08) * aspect_bias
    sy = vr.uniform(0.92, 1.08)
    rot = np.array([[math.cos(angle), -math.sin(angle)],
                    [math.sin(angle), math.cos(angle)]])
    hz = {'mouse': 95.0, 'touch': 60.0, 'pen': 133.0}.get(input_type, 90.0)
    if input_type == 'touch':
        tempo *= 1.18
    elif input_type == 'pen':
        tempo *= 0.94
    phase0 = vr.uniform(0, 6.28)

    pts = []
    t = 0.0
    for s_idx, base in enumerate(base_strokes):
        jittered = base.copy()
        jittered[:, 0] *= sx
        jittered[:, 1] *= sy
        jittered[:, 1] += jittered[:, 0] * slant * 0.25
        jittered += vr.normal(0, 11.0, jittered.shape)
        dense = _bezier(jittered) @ rot.T
        seg_len = float(np.linalg.norm(np.diff(dense, axis=0), axis=1).sum())
        dur = max(0.16, (0.20 + seg_len / 2100.0) * tempo * vr.uniform(0.88, 1.12))
        n = max(12, int(dur * hz * vr.uniform(0.92, 1.08)))
        u = np.linspace(0, 1, n)
        u_param = np.clip(u + 0.06 * math.sin(phase0 + s_idx) * np.sin(np.pi * u), 0, 1)
        dist = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(dense, axis=0), axis=1))]
        target = u_param * dist[-1]
        xx = np.interp(target, dist, dense[:, 0])
        yy = np.interp(target, dist, dense[:, 1])
        for i in range(n):
            t += dur / n
            pressure = 0.5
            if input_type == 'pen':
                pressure = float(np.clip(0.45 + 0.28 * math.sin(u[i] * math.pi)
                                         + vr.normal(0, 0.05), 0.05, 0.95))
            item = {'x': float(xx[i]), 'y': float(yy[i]), 't': round(t, 4), 'stroke': s_idx}
            if input_type == 'pen':
                item['pressure'] = pressure
            pts.append(item)
        if s_idx < count - 1:
            t += max(0.02, float(vr.normal(0.13 * tempo, 0.03)))

    arr = np.array([[p['x'], p['y']] for p in pts])
    mn = arr.min(axis=0)
    span = arr.max(axis=0) - mn
    scale = min(820.0 / max(float(span[0]), 1.0), 300.0 / max(float(span[1]), 1.0))
    for p in pts:
        p['x'] = round(float((p['x'] - mn[0]) * scale + 90), 3)
        p['y'] = round(float((p['y'] - mn[1]) * scale + 50), 3)
    return pts


def signature_sample(style=2, variant=0, input_type='mouse', **kw):
    return BioSample.strokes(hand_strokes(style, variant, input_type, **kw),
                             input_type=input_type, t_unit='s')


def sample_dict(style=2, variant=0, input_type='mouse', **kw):
    return {'strokes': hand_strokes(style, variant, input_type, **kw),
            'input_type': input_type, 't_unit': 's', 'canvas_w': 1000, 'canvas_h': 400}


def render_clean_stroke_image(pts, shape=(200, 500), transparent=False):
    h, w = shape
    if transparent:
        canvas = np.zeros((h, w, 4), np.uint8)
        color = (30, 40, 60, 255)
    else:
        canvas = np.full((h, w, 3), 255, np.uint8)
        color = (25, 25, 30)
    xs = [p['x'] for p in pts]
    ys = [p['y'] for p in pts]
    min_x, min_y = min(xs), min(ys)
    span = max(max(xs) - min_x, max(ys) - min_y, 1.0)
    sc = min((w - 50) / span, (h - 40) / span)
    ox = (w - (max(xs) - min_x) * sc) / 2
    oy = (h - (max(ys) - min_y) * sc) / 2
    strokes = int(max(p['stroke'] for p in pts)) + 1
    for s in range(strokes):
        xy = np.array([[(p['x'] - min_x) * sc + ox, (p['y'] - min_y) * sc + oy]
                       for p in pts if p['stroke'] == s], np.int32)
        if len(xy) >= 2:
            cv2.polylines(canvas, [xy], False, color, 4, cv2.LINE_AA)
    return canvas


class TestSignatureEngineV3:
    def test_white_paper_and_transparent_canvas_not_rejected(self):
        engine = SignatureEngine()
        pts = hand_strokes(2, 0)
        white = render_clean_stroke_image(pts, transparent=False)
        qr_img = engine.quality(BioSample.image(white))
        assert qr_img.passed, qr_img.issues
        assert '曝光过度' not in qr_img.issues
        assert 0.0 < qr_img.metrics['ink_ratio'] < 0.20

        rgba = render_clean_stroke_image(pts, transparent=True)
        qr_rgba = engine.quality(BioSample.image(rgba))
        assert qr_rgba.passed, qr_rgba.issues

    def test_nested_strokes_and_mouse_constant_pressure_pass_liveness(self):
        engine = SignatureEngine()
        flat = hand_strokes(3, 0, 'mouse')
        nested = []
        for s in range(max(p['stroke'] for p in flat) + 1):
            nested.append([(p['x'], p['y'], p['t']) for p in flat if p['stroke'] == s])
        sample = BioSample.strokes(nested, input_type='mouse')
        qr = engine.quality(sample)
        assert qr.passed, qr.issues
        lr = engine.liveness(sample)
        assert lr.passed, lr.reasons
        tmpl = engine.extract(sample)
        assert tmpl.meta['has_pressure'] is False
        assert tmpl.meta['dynamic'] is True

    def test_mechanical_uniform_line_fails_dynamic_plausibility(self):
        engine = SignatureEngine()
        pts = [{'x': 100 + i * 4, 'y': 200, 't': round(i * 0.01, 4),
                'pressure': 0.5, 'stroke': 0, 'input_type': 'mouse'} for i in range(150)]
        report = engine.liveness(BioSample.strokes(pts, input_type='mouse'))
        assert report.passed is False

    def test_aspect_ratio_is_preserved_in_dynamic_match(self):
        engine = SignatureEngine()
        base = hand_strokes(4, 0)
        uniform = [dict(p, x=p['x'] * 1.35, y=p['y'] * 1.35) for p in base]
        stretched = [dict(p, x=p['x'] * 2.3, y=p['y']) for p in base]
        ref = engine.extract(BioSample.strokes(base, input_type='mouse'))
        s_uniform = engine.compare(engine.extract(BioSample.strokes(uniform, input_type='mouse')), ref)
        s_stretch = engine.compare(engine.extract(BioSample.strokes(stretched, input_type='mouse')), ref)
        assert s_uniform > s_stretch + 0.08

    def test_mixed_pointer_types_in_one_signature_rejected(self):
        engine = SignatureEngine()
        pts = hand_strokes(2, 0)
        for i, p in enumerate(pts):
            p['input_type'] = 'mouse' if i < len(pts) // 2 else 'touch'
        qr = engine.quality(BioSample.strokes(pts, input_type='mouse'))
        assert qr.passed is False
        assert any('输入方式' in s for s in qr.issues)

    def test_multichannel_exemplar_bank_routing_and_persistence(self, tmp_path):
        cfg = _test_config(tmp_path)
        store = BioTemplateStore(str(tmp_path / 'bio.db'), config_manager=cfg)
        service = BiometricService(store=store, config_manager=cfg)
        samples = ([signature_sample(2, v, 'mouse') for v in range(3)]
                   + [signature_sample(2, v + 40, 'touch', aspect_bias=1.16) for v in range(3)])
        res = service.enroll('alice', 'signature', samples, device_id='admin',
                             min_samples=1, replace_lower_quality=True)
        assert res.ok, res.issues
        assert res.detail['channels']['mouse']['count'] == 3
        assert res.detail['channels']['touch']['count'] == 3

        # 新实例从磁盘加密模板重新读取，证明不是只在内存中拼接
        store2 = BioTemplateStore(str(tmp_path / 'bio.db'), config_manager=cfg)
        entry = store2.get_entry('alice', 'signature', device_id='admin', backend='model')
        assert entry is not None
        saved = entry.template
        assert saved.meta['schema'] == 3
        engine = SignatureEngine()
        mouse_t = engine.extract(signature_sample(2, 9, 'mouse'))
        mouse_m = engine.compare_detail(mouse_t, saved)
        assert mouse_m['matched_channel'] == 'mouse' and mouse_m['cross_channel'] is False
        touch_t = engine.extract(signature_sample(2, 50, 'touch', aspect_bias=1.16))
        touch_m = engine.compare_detail(touch_t, saved)
        assert touch_m['matched_channel'] == 'touch' and touch_m['cross_channel'] is False
        pen_m = engine.compare_detail(engine.extract(signature_sample(2, 70, 'pen')), saved)
        assert pen_m['cross_channel'] is True

    def test_service_enroll_reports_refused_overwrite_as_failure(self, tmp_path):
        cfg = _test_config(tmp_path)
        store = BioTemplateStore(str(tmp_path / 'bio.db'), config_manager=cfg)
        service = BiometricService(store=store, config_manager=cfg)
        with mock.patch.object(store, 'save', return_value=False):
            res = service.enroll('bob', 'signature', [signature_sample(2, 0)], replace_lower_quality=True)
        assert res.ok is False
        assert any('未覆盖' in s for s in res.issues)

    def test_legacy_v2_templates_remain_comparable(self):
        engine = SignatureEngine()
        sample = BioSample.image(render_clean_stroke_image(hand_strokes(2, 0)))
        legacy = engine._legacy_template_from_sample(sample)
        assert 'embedding' in legacy.arrays and 'dynamic_feat' not in legacy.arrays
        dyn_probe = engine.extract(signature_sample(2, 1))
        detail = engine.compare_detail(dyn_probe, legacy)
        assert 0.0 <= detail['score'] <= 1.0
        assert detail['mode'] in ('static_only', 'legacy_static_only')


def _test_config(tmp_path):
    from cryptography.fernet import Fernet

    key = Fernet.generate_key().decode()

    class _Cfg:
        def __init__(self, base):
            self.base = Path(base)

        def get_encryption_key(self):
            return key

        def get_section(self, section):
            return {}

        def get_web_admin_config(self):
            return {'token': 'sig-test-token'}

        def get(self, section, key, fallback=None):
            return fallback

    return _Cfg(tmp_path)


class TestSignatureWorkflow:
    def test_smart_policy_allows_quality_one_and_skips_third_when_consistent(self):
        from biometrics.signature_workflow import evaluate_signature_candidate

        engine = SignatureEngine()
        first = signature_sample(2, 0)
        r1 = evaluate_signature_candidate(engine, 'mouse', [], first, policy='smart')
        assert r1['candidate_ok'] is True
        s1 = r1['channel_summary']
        assert s1['count'] == 1 and s1['can_finish'] is True and s1['recommended_more'] is True
        assert '未' in s1['message'] and '波动' in s1['message']

        second = signature_sample(2, 1)
        r2 = evaluate_signature_candidate(engine, 'mouse', [first], second, policy='smart')
        assert r2['candidate_ok'] is True
        s2 = r2['channel_summary']
        assert s2['count'] == 2 and s2['can_finish'] is True
        assert s2['recommended_more'] is False

    def test_strict_policy_requires_three_and_rejects_channel_mismatch_or_scribble(self):
        from biometrics.signature_workflow import evaluate_signature_candidate

        engine = SignatureEngine()
        r1 = evaluate_signature_candidate(engine, 'touch', [], signature_sample(2, 0, 'touch'), policy='strict')
        assert r1['candidate_ok'] is True and r1['channel_summary']['can_finish'] is False
        wrong = evaluate_signature_candidate(engine, 'touch', [], signature_sample(2, 0, 'mouse'), policy='strict')
        assert wrong['candidate_ok'] is False
        assert any('输入方式' in s for s in wrong['issues'])

        scribble = BioSample.strokes(
            [{'x': 100 + i * 3, 'y': 200, 't': i * 0.01, 'stroke': 0} for i in range(8)],
            input_type='touch')
        bad = evaluate_signature_candidate(engine, 'touch', [], scribble, policy='smart')
        assert bad['candidate_ok'] is False

    def test_bundle_validation_enforces_policy_and_caps_exemplars(self):
        from biometrics.signature_workflow import validate_and_build_signature_bundle

        good = {'policy': 'smart', 'channels': {
            'mouse': [sample_dict(2, v, 'mouse') for v in range(3)],
            'touch': [sample_dict(2, 5, 'touch')],
        }}
        samples, summary = validate_and_build_signature_bundle(good)
        assert len(samples) == 4
        assert summary['channels']['mouse']['count'] == 3
        assert summary['channels']['touch']['count'] == 1

        with pytest.raises(ValueError):
            validate_and_build_signature_bundle({
                'policy': 'strict', 'channels': {'touch': [sample_dict(2, 0, 'touch')]}})
        with pytest.raises(ValueError):
            validate_and_build_signature_bundle({
                'policy': 'smart', 'channels': {'mouse': [sample_dict(2, i) for i in range(4)]}})
        with pytest.raises(ValueError):
            validate_and_build_signature_bundle({
                'policy': 'smart', 'channels': {'mouse': [sample_dict(2, 0, 'touch')]}})


class TestSignatureApis:
    def _client(self, tmp_path):
        cfg = _test_config(tmp_path)
        base = tmp_path / 'base'
        (base / 'dd').mkdir(parents=True, exist_ok=True)
        from web_admin.biometric_api import create_biometric_blueprint

        app = Flask(__name__)
        app.secret_key = 'signature-test-secret'
        app.register_blueprint(create_biometric_blueprint(cfg, str(base)))
        return app.test_client(), cfg, base

    def test_image_only_signature_enroll_and_json_bundle_verify(self, tmp_path):
        client, cfg, base = self._client(tmp_path)
        client.environ_base['HTTP_AUTHORIZATION'] = 'Bearer sig-test-token'

        # 纯签名图片上传过去被 _decode_strokes 直接判空拒绝
        png = render_clean_stroke_image(hand_strokes(2, 0))
        b64 = base64.b64encode(cv2.imencode('.png', png)[1].tobytes()).decode()
        r_img = client.post('/api/biometrics/enroll', json={
            'modality': 'signature', 'subject': 'u1',
            'payload': {'image_base64': 'data:image/png;base64,' + b64},
        })
        assert r_img.status_code == 200, r_img.get_json()
        assert r_img.get_json()['data']['ok'] is True

        # 严格模式失败时不能破坏已保存模板（保持 /enroll 默认 device_id='WEB' 与 {data} 外壳）
        store = BioTemplateStore(str(base / 'dd' / 'biometrics.db'), config_manager=cfg)
        before = store.get_entry('u1', 'signature', device_id='WEB', backend='model')
        assert before is not None
        r_bad = client.post('/api/biometrics/enroll', json={
            'modality': 'signature', 'subject': 'u1',
            'payload': {'policy': 'strict', 'channels': {'touch': [sample_dict(2, 0, 'touch')]}},
        })
        assert r_bad.status_code == 400
        after = store.get_entry('u1', 'signature', device_id='WEB', backend='model')
        assert after.template.digest() == before.template.digest()

        bundle = {'policy': 'smart', 'channels': {
            'mouse': [sample_dict(2, v, 'mouse') for v in range(3)],
            'touch': [sample_dict(2, v + 40, 'touch', aspect_bias=1.15) for v in range(2)],
        }}
        r_bundle = client.post('/api/biometrics/enroll', json={
            'modality': 'signature', 'subject': 'u1', 'payload': bundle,
        })
        assert r_bundle.status_code == 200, r_bundle.get_json()
        assert r_bundle.get_json()['data']['detail']['channels']['mouse']['count'] == 3

        r_verify = client.post('/api/biometrics/verify', json={
            'modality': 'signature', 'payload': sample_dict(2, 12, 'mouse'),
        })
        assert r_verify.status_code == 200, r_verify.get_json()
        body = r_verify.get_json()
        data = body['data']
        assert data['passed'] is True, data
        assert body['passed'] is True  # 顶层镜像便于轻量客户端，同时保留原有 data.match 契约
        details = data['match']['details']
        assert 'comparison' in details and 'style_feedback' in details

    def test_calibrate_and_style_check_auth_and_privacy(self, tmp_path):
        client, cfg, base = self._client(tmp_path)
        client.environ_base['HTTP_AUTHORIZATION'] = 'Bearer sig-test-token'
        bundle = {'policy': 'smart', 'channels': {
            'mouse': [sample_dict(2, v, 'mouse') for v in range(3)]}}
        assert client.post('/api/biometrics/enroll', json={
            'modality': 'signature', 'subject': 'u1', 'payload': bundle}).status_code == 200

        client.environ_base.pop('HTTP_AUTHORIZATION', None)
        assert client.post('/api/biometrics/signature/calibrate', json={
            'channel': 'mouse', 'existing': [], 'candidate': sample_dict(2, 5, 'mouse')}).status_code == 401
        assert client.post('/api/biometrics/signature/style-check', json={
            'subject': 'u1', 'sample': sample_dict(2, 5, 'mouse')}).status_code == 401

        client.environ_base['HTTP_AUTHORIZATION'] = 'Bearer sig-test-token'
        rc = client.post('/api/biometrics/signature/calibrate', json={
            'channel': 'mouse', 'existing': [sample_dict(2, 0, 'mouse')],
            'candidate': sample_dict(2, 1, 'mouse'), 'policy': 'smart'})
        assert rc.status_code == 200 and rc.get_json()['candidate_ok'] is True

        with client.session_transaction() as sess:
            sess['logged_in'] = True
            sess['user'] = 'other'
        # 非本人普通会话不能读取别人的参考笔迹叠影
        assert client.post('/api/biometrics/signature/style-check', json={
            'subject': 'u1', 'sample': sample_dict(2, 5, 'mouse')}).status_code == 403

        with client.session_transaction() as sess:
            sess['user'] = 'u1'
        r_self = client.post('/api/biometrics/signature/style-check', json={
            'sample': sample_dict(2, 5, 'mouse')})
        assert r_self.status_code == 200, r_self.get_json()
        body = r_self.get_json()
        assert body['comparison']['matched_channel'] == 'mouse'
        assert isinstance(body['feedback'], list)
        assert body['reference']['traces'] and len(body['reference']['traces'][0]) >= 2

    def test_login_signature_helper_and_template_contract(self, tmp_path):
        from web_admin.features_api import match_login_modality, verify_signature_login

        cfg = _test_config(tmp_path)
        base = tmp_path / 'base'
        (base / 'dd').mkdir(parents=True, exist_ok=True)
        store = BioTemplateStore(str(base / 'dd' / 'biometrics.db'), config_manager=cfg)
        service = BiometricService(store=store, config_manager=cfg)
        samples = [signature_sample(3, v, 'mouse') for v in range(3)]
        assert service.enroll('admin', 'signature', samples, device_id='admin',
                              replace_lower_quality=True).ok

        payload = sample_dict(3, 11, 'mouse')
        res = verify_signature_login(
            cfg, str(base), strokes_raw=json.dumps(payload['strokes']),
            input_type='mouse', t_unit='s')
        assert res.passed is True, res.to_dict()
        assert 'comparison' in res.details

        root = Path(__file__).resolve().parents[1]
        login_html = (root / 'web_admin/templates/login.html').read_text(encoding='utf-8')
        app_py = (root / 'web_admin/app.py').read_text(encoding='utf-8')
        features_html = (root / 'web_admin/templates/features.html').read_text(encoding='utf-8')
        bio_html = (root / 'web_admin/templates/biometrics.html').read_text(encoding='utf-8')

        assert 'js/signature_pad.js' in login_html
        assert 'name="strokes"' in login_html and 'name="input_type"' in login_html
        assert '需要触摸屏或数位板' not in login_html
        # 严格 CSP 外置后，签名模式启用开关在登录页主脚本 login_main.js 中
        assert "filename='js/pages/login_main.js'" in login_html
        login_main_js = (root / 'web_admin/static/js/pages/login_main.js').read_text(encoding='utf-8')
        assert 'signature: true' in login_main_js
        assert 'verify_signature_login(' in app_py

        assert 'js/signature_pad.js' in features_html
        assert 'js/signature_pad.js' in bio_html
        assert (root / 'web_admin/static/js/signature_pad.js').is_file()
        assert (root / 'web_admin/static/css/signature-pad.css').is_file()

    def test_qt_signature_pad_supports_undo_guides_and_flat_dict_points(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QEvent
        from ui_kit.widgets import SignaturePad

        app = QApplication.instance() or QApplication([])
        pad = SignaturePad()
        pad.resize(600, 260)
        assert pad.guide_visible is True

        def press(x, y):
            pad.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(x, y),
                                            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                                            Qt.KeyboardModifier.NoModifier))

        def move(x, y):
            pad.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, QPointF(x, y),
                                           Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton,
                                           Qt.KeyboardModifier.NoModifier))

        def release(x, y):
            pad.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, QPointF(x, y),
                                              Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton,
                                              Qt.KeyboardModifier.NoModifier))

        for s in range(3):
            press(80 + s * 80, 80)
            for i in range(12):
                move(80 + s * 80 + i * 4, 80 + ((i * (s + 2)) % 35))
            release(80 + s * 80 + 48, 110)
        assert pad.point_count > 30
        flat = pad.dynamic_strokes()
        assert isinstance(flat[0], dict) and {'x', 'y', 't', 'stroke'} <= set(flat[0])
        assert len({p['stroke'] for p in flat}) == 3

        pad.undo()
        assert pad.undo() is True
        assert pad.undo() is True
        assert pad.has_ink is False
        assert pad.undo() is False
        pad.set_guide_visible(False)
        assert pad.guide_visible is False
        assert not pad.grab().isNull()
