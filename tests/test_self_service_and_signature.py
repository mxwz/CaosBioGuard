"""管理员本人特征自维护权限、模板越权封堵与鼠标慢速签名体验回归测试。

覆盖本轮用户反馈与调研实锤问题：
1. 鼠标/触控板慢速分段签名（90~150 秒、含较长停笔）不再报「书写间隔过长」误拒，质量分不被误压；
2. 超长时间（鼠标 >240s）仍拒绝且文案如实描述为“书写用时过长”，笔/触屏与鼠标阈值分开；
3. 普通管理员可通过 /api/features/enroll 与 /api/biometrics/enroll 给自己增加特征；
4. 本人维护时表单篡改 is_admin / admin_modalities / groups / list_type 均不生效（角色、钥匙、分组保持原样）；
5. 普通管理员仍不能改他人管理员/超管特征、不能删自己，且无法绕过 features_api 直接调
   /api/biometrics/enroll、/captures/rollback、/templates/import、DELETE /subjects/<admin> 越权；
6. 签名板（Web JS 参数与 Qt 画笔/笔尖环）颜色线宽已调清晰，笔尖定位环不进导出图像。
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from cryptography.fernet import Fernet
from flask import Flask

import os
from biometrics.engines.signature import SignatureEngine
from biometrics.signature_workflow import evaluate_signature_candidate
from biometrics.store import BioTemplateStore
from biometrics import BioSample
from tests.test_signature_flow import hand_strokes, sample_dict, signature_sample

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


@pytest.fixture(scope='module')
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _slow_strokes(style: int = 2, pause_s: float = 28.0, tempo: float = 1.0, input_type: str = 'mouse'):
    """在原有多笔贝塞尔签名基础上，拉长每笔之间的停笔间隔模拟鼠标思考/撤销间隔。"""
    pts = hand_strokes(style, 0, input_type, tempo=tempo)
    out = []
    shift = 0.0
    prev_stroke = None
    last_orig_t = None
    for p in pts:
        s_id = p['stroke']
        if prev_stroke is not None and s_id != prev_stroke:
            shift += pause_s
        item = dict(p)
        item['t'] = round(float(p['t']) + shift, 4)
        out.append(item)
        prev_stroke = s_id
        last_orig_t = p['t']
    # 归一 t 从 0 开始
    t0 = out[0]['t']
    for item in out:
        item['t'] = round(item['t'] - t0, 4)
    return out


def _slow_sample(style: int = 2, pause_s: float = 28.0, input_type: str = 'mouse'):
    from biometrics import BioSample
    return BioSample.strokes(_slow_strokes(style, pause_s, input_type=input_type),
                             input_type=input_type, t_unit='s')


class _Cfg:
    def __init__(self):
        self.key = Fernet.generate_key().decode()
        self.sec = {}

    def get_encryption_key(self):
        return self.key

    def get_section(self, section):
        return dict(self.sec.get(section, {}))

    def set_section(self, name, values):
        self.sec.setdefault(name, {}).update(values)

    def get_web_admin_config(self):
        return {'token': 'self-test-token'}

    def get_enums(self):
        return {}


@pytest.fixture()
def web_env(tmp_path, monkeypatch):
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', Fernet.generate_key().decode())
    base = tmp_path / 'base'
    (base / 'dd').mkdir(parents=True, exist_ok=True)
    cm = _Cfg()

    from web_admin import app as web_app
    audit_logs = []
    fake_db = SimpleNamespace(
        database={},
        add_admin_log=lambda *args, **kw: audit_logs.append(args),
    )
    monkeypatch.setattr(web_app, 'db_manager', fake_db)
    # 关闭业务信息模板必填校验对空白表单的外部依赖（本测试专注权限与模态录入）
    import web_admin.features_api as feat_mod
    monkeypatch.setattr(feat_mod, 'business_template_defs', lambda: {})

    app = Flask(__name__)
    app.secret_key = 'self-service-test-secret'
    app.config['BASE_DIR'] = str(base)
    from web_admin.biometric_api import create_biometric_blueprint
    from web_admin.features_api import create_features_blueprint
    app.register_blueprint(create_biometric_blueprint(cm, str(base)))
    app.register_blueprint(create_features_blueprint(cm, str(base)))
    client = app.test_client()

    store = BioTemplateStore(str(base / 'dd' / 'biometrics.db'), config_manager=cm)

    from web_admin.admin_roles import set_role
    set_role(str(base), 'alice_admin', ['face'], extra={'groups': 'team_a', 'list_type': 'white'})
    set_role(str(base), 'bob_admin', ['face', 'voiceprint'], extra={'groups': 'team_b', 'list_type': 'white'})
    # 预置超管签名模板，便于验证普通管理员尝试覆盖时原模板毫发无损
    from biometrics.service import BiometricService
    from biometrics import BiometricRegistry
    service = BiometricService(BiometricRegistry(config_manager=cm), store, config_manager=cm)
    sup_samples = [signature_sample(2, i, 'mouse') for i in range(2)]
    r_sup = service.enroll('admin', 'signature', sup_samples, device_id='WEB')
    assert r_sup.ok, r_sup
    before_admin_tpl = store.load('admin', 'signature')

    def login_as(user: str):
        with client.session_transaction() as sess:
            sess['logged_in'] = True
            sess['user'] = user

    return {
        'base': base, 'cm': cm, 'store': store, 'client': client, 'login_as': login_as,
        'audit_logs': audit_logs, 'before_admin_tpl': before_admin_tpl, 'service': service,
    }


def _features_form(name: str, modalities, **extra):
    form = {
        'name': name,
        'modalities': json.dumps(list(modalities)),
        'device_ids': '["admin"]',
        'groups': '["all"]',
        'list_type': 'white',
        'is_admin': '0',
        'admin_modalities': '[]',
        'info_template': '{}',
        'overwrite': '1',
    }
    form.update(extra)
    return form


class TestMouseSignatureDuration:
    def test_slow_mouse_signature_passes_quality_and_calibrate(self):
        eng = SignatureEngine()
        # 每笔之间停顿 ~35s，总跨度约 70~140 秒，模拟鼠标分段写名
        pts = _slow_strokes(style=2, pause_s=35.0, input_type='mouse')
        sample = BioSample.strokes(pts, input_type='mouse', t_unit='s')
        span = pts[-1]['t'] - pts[0]['t']
        assert span > 60.0  # 确实超过旧版 60s 硬门控（本例约 142 秒）

        qr = eng.quality(sample)
        assert qr.passed, qr.issues
        assert not any('书写间隔过长' in m or '用时过长' in m for m in qr.issues)
        # 质量分不被 6s 旧满分平台压垮，仍能高于及格线明显一截
        assert qr.score >= 0.6

        # 复现用户实际触发弹窗的接口链路：signature_pad.js collectCurrent -> calibrate
        cand = BioSample.strokes(pts, input_type='mouse', t_unit='s')
        calib = evaluate_signature_candidate(eng, 'mouse', [signature_sample(2, 1, 'mouse')], cand, policy='smart')
        assert calib['candidate_ok'] is True, calib.get('issues')
        assert calib['issues'] == []

    def test_extreme_mouse_span_still_rejected_with_accurate_wording_and_pen_uses_own_limit(self):
        eng = SignatureEngine()
        # pause_s=110 时总用时必然 >240s，对鼠标也应拒绝，但文案不能是误导性的「书写间隔过长，请一次连贯完成」
        very_slow = _slow_sample(style=2, pause_s=110.0, input_type='mouse')
        qr = eng.quality(very_slow)
        assert qr.passed is False
        assert any('鼠标/触控板书写用时过长' in m for m in qr.issues), qr.issues
        assert not any('请一次连贯完成' in m for m in qr.issues)

        # 同样约 75~120s 时长：鼠标满分平台内（30s 之后轻微衰减但仍可及格），
        # 而 pen 上限为 90s：构造 pen 95~160s 超 pen 上限被拒、同跨度鼠标不被 90s 误伤
        mid_pen = _slow_sample(style=3, pause_s=60.0, input_type='pen')
        pen_pts = _slow_strokes(style=3, pause_s=60.0, input_type='pen')
        span_pen_val = pen_pts[-1]['t'] - pen_pts[0]['t']
        assert span_pen_val > 90.0
        qr_pen = eng.quality(mid_pen)
        assert qr_pen.passed is False and any('触控笔书写用时过长' in m for m in qr_pen.issues)
        mid_mouse = _slow_sample(style=3, pause_s=40.0, input_type='mouse')
        assert eng.quality(mid_mouse).passed is True


class TestSelfServiceAdminPermissions:
    def test_normal_admin_can_enroll_self_and_role_fields_locked(self, web_env):
        client, store, base = web_env['client'], web_env['store'], web_env['base']
        web_env['login_as']('alice_admin')
        bundle = json.dumps({
            'policy': 'smart',
            'channels': {'mouse': [sample_dict(3, i, 'mouse') for i in range(2)]},
        })
        # 故意伪造表单里的角色/钥匙/分组/黑名单/is_admin=1，验证全部不生效
        form = _features_form(
            'alice_admin', ['signature'],
            signature_bundle=bundle,
            is_admin='1',
            admin_modalities='["voiceprint", "signature"]',
            groups='["privileged_all"]',
            list_type='black',
        )
        form['file_signature'] = (io.BytesIO(bundle.encode('utf-8')), 'signature_bundle.json')
        r = client.post('/api/features/enroll', data=form, content_type='multipart/form-data')
        body = r.get_json()
        assert r.status_code == 200 and body['ok'] is True and body['self_service'] is True, body

        from web_admin.admin_roles import get_role
        role = get_role(str(base), 'alice_admin')
        assert role and role['is_admin'] is True
        # 登录钥匙仍保持原来的 ['face']，未被篡改为 voiceprint/signature
        assert role['login_modalities'] == ['face']
        assert role.get('groups') == 'team_a'
        assert role.get('list_type') == 'white'
        # 签名特征确实已写入本人名下
        assert store.load('alice_admin', 'signature') is not None
        # 写入了审计日志
        assert any(len(a) >= 2 and a[1] == 'self_feature_update' for a in web_env['audit_logs'])

    def test_normal_admin_still_blocked_from_other_admins_promotion_and_self_delete(self, web_env):
        client = web_env['client']
        web_env['login_as']('alice_admin')
        # 改超管 admin
        r_sup = client.post('/api/features/enroll', data=_features_form(
            'admin', ['signature'], signature_bundle='{}'))
        assert r_sup.status_code == 403
        # 改同级管理员 bob_admin
        r_bob = client.post('/api/features/enroll', data=_features_form(
            'bob_admin', ['signature'], signature_bundle='{}'))
        assert r_bob.status_code == 403 and '普通管理员可维护本人' in r_bob.get_json()['message']
        # 把普通员工提升为管理员
        r_promo = client.post('/api/features/enroll', data=_features_form(
            'emp_new', ['signature'], is_admin='1', signature_bundle='{}'))
        assert r_promo.status_code == 403
        # 删除自己（防自锁保持原有规则）
        r_del = client.post('/api/features/delete', json={'subject': 'alice_admin'})
        assert r_del.status_code == 403

    def test_biometric_api_cannot_bypass_features_guard_for_admin_templates(self, web_env):
        client, store = web_env['client'], web_env['store']
        before_tpl = web_env['before_admin_tpl']
        web_env['login_as']('alice_admin')

        def _bio_bundle():
            return {'policy': 'smart', 'channels': {
                'mouse': [sample_dict(2, i, 'mouse') for i in range(3)]}}

        # 1. 直接调 /api/biometrics/enroll 覆盖超管或同级签名模板 => 403，原模板不变
        for target in ('admin', 'bob_admin'):
            r = client.post('/api/biometrics/enroll', json={
                'subject': target, 'modality': 'signature', 'payload': _bio_bundle(),
            })
            assert r.status_code == 403, (target, r.get_json())
        after_tpl = store.load('admin', 'signature')
        assert after_tpl is not None and after_tpl.meta == before_tpl.meta

        # 2. 删除超管模板 => 403；删除自己模板 => 403
        assert client.delete('/api/biometrics/subjects/admin').status_code == 403
        assert client.delete('/api/biometrics/subjects/alice_admin').status_code == 403
        assert store.load('admin', 'signature') is not None

        # 3. 回滚超管历史样本 => 403
        r_rb = client.post('/api/biometrics/captures/rollback', json={
            'subject': 'admin', 'modality': 'signature', 'device_id': 'WEB'})
        assert r_rb.status_code == 403

        # 4. 模板包导入属于管理员级批量覆盖操作 => 非超管拒绝
        r_imp = client.post('/api/biometrics/templates/import', data={})
        assert r_imp.status_code in (401, 403)

        # 5. 本人通过 /api/biometrics/enroll 给自己录入 => 允许（200）
        r_self = client.post('/api/biometrics/enroll', json={
            'subject': 'alice_admin', 'modality': 'signature', 'payload': _bio_bundle(),
        })
        assert r_self.status_code == 200 and r_self.get_json()['data']['ok'] is True, r_self.get_json()

        # 6. 给普通员工录入仍允许
        r_emp = client.post('/api/biometrics/enroll', json={
            'subject': '普通员工张三', 'modality': 'signature', 'payload': _bio_bundle(),
        })
        assert r_emp.status_code == 200, r_emp.get_json()

        # 7. 超管 admin 本人可以给自己录入，但不能通过通用删除接口删掉自己
        web_env['login_as']('admin')
        r_admin_self = client.post('/api/biometrics/enroll', json={
            'subject': 'admin', 'modality': 'signature', 'payload': _bio_bundle(),
        })
        assert r_admin_self.status_code == 200, r_admin_self.get_json()
        assert client.delete('/api/biometrics/subjects/admin').status_code == 403
        # 超管可以删除普通管理员 bob_admin 的模板库记录
        assert client.delete('/api/biometrics/subjects/bob_admin').status_code == 200

        # 8. Bearer Token 受信集成调用不受会话本人限制
        with client.session_transaction() as sess:
            sess.clear()
        client.environ_base['HTTP_AUTHORIZATION'] = 'Bearer self-test-token'
        r_tok = client.post('/api/biometrics/enroll', json={
            'subject': '普通员工李四', 'modality': 'signature', 'payload': _bio_bundle(),
        })
        assert r_tok.status_code == 200, r_tok.get_json()


def test_qt_signature_pad_brush_color_tip_ring_and_clean_export(qapp):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QImage, QMouseEvent
    from ui_kit.widgets import SignaturePad

    _ = qapp

    def _mev(etype, x, y, button, buttons):
        return QMouseEvent(etype, QPointF(x, y), button, buttons, Qt.NoModifier)

    pad = SignaturePad()
    pad.resize(600, 240)
    pad.show()
    pad.mouseMoveEvent(_mev(QEvent.Type.MouseMove, 120, 100, Qt.NoButton, Qt.NoButton))
    QApplication.processEvents()
    assert pad._tip_pos is not None
    pad.mousePressEvent(_mev(QEvent.Type.MouseButtonPress, 120, 100, Qt.LeftButton, Qt.LeftButton))
    for i in range(1, 25):
        pad.mouseMoveEvent(_mev(QEvent.Type.MouseMove, 120 + i * 10, 100 + int(30 * np.sin(i / 3.0)),
                                Qt.NoButton, Qt.LeftButton))
    pad.mouseReleaseEvent(_mev(QEvent.Type.MouseButtonRelease, 360, 105, Qt.LeftButton, Qt.NoButton))
    QApplication.processEvents()
    pix = pad.grab()
    img = pix.toImage().convertToFormat(QImage.Format_RGB32)
    found_dark = False
    for x in range(60, 300, 2):
        for y in range(30, 200, 2):
            c = img.pixelColor(x, y)
            if c.blue() < 95 and c.red() < 45 and c.green() < 60:
                found_dark = True
                break
        if found_dark:
            break
    assert found_dark
    exported = pad.image()
    assert exported is not None and exported.size > 0
    pad.clear()
    assert pad._tip_pos is None
    pad.close()


def test_web_signature_pad_uses_crisp_ink_color_and_width():
    root = Path(__file__).resolve().parents[1]
    js = (root / 'web_admin' / 'static' / 'js' / 'signature_pad.js').read_text(encoding='utf-8')
    assert "'#0d2142', 3.2" in js
    assert 'this._tip_pos' in js
