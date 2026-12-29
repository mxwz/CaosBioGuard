"""「添加特征」跨模态不冲突与同名覆盖确认回归测试。

用户反馈：某人名下已有「人脸」，再为他录入「签名」是完全独立的新特征，不应弹出
「已存在同名的特征记录…覆盖所选模态」的告警；且原弹窗把同一句「继续会覆盖所选模态的
旧记录」重复拼接了两遍。

覆盖场景：
1. 已有人脸（含 db_manager 人脸镜像与 store 人脸模板）时新增签名（管理员给他人录入、普通管理员本人自维护）
   不带 overwrite 首次提交即 200 直接保存，不返回 409，已有的人脸与角色钥匙保持不变；
2. 只有所选模态本身已存在（如再次录入签名）才返回 409，message 精确点名「签名」、不出现「人脸」、不重复拼接，
   且不写库（旧签名摘要不变）；
3. 用户确认覆盖（overwrite=1）后即使新签名质量分低于旧的高分基准也真正替换，其他模态模板毫发无损；
4. 多模态混合勾选但只有部分模态已存在时，409 的 conflict_modalities 与提示文案只点名冲突模态；
5. 前端 features.js 不再包含旧的重复拼接串，直接展示后端精确文案。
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

from biometrics import BioTemplate, BioTemplateStore
from tests.test_signature_flow import sample_dict
from web_admin.admin_roles import get_role, set_role
import web_admin.features_api as feat_mod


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
        return {'token': 'feature-modal-test-token'}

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

    def _add_face(name, embedding, face_image=None, device_id='admin',
                  groups='all', list_type='white', metadata=None, proxy=False):
        fake_db.database.setdefault(name, []).append({
            'device_id': device_id, 'embedding': embedding, 'metadata': metadata or {},
            'groups': groups, 'list_type': list_type,
        })
        return True

    def _delete_face(name, device_id=None):
        rows = fake_db.database.get(name) or []
        keep = [r for r in rows if device_id and r.get('device_id') != device_id] if device_id else []
        if keep:
            fake_db.database[name] = keep
        else:
            fake_db.database.pop(name, None)
        return True

    fake_db = SimpleNamespace(
        database={},
        add_face=_add_face,
        delete_face=_delete_face,
        add_admin_log=lambda *args, **kw: audit_logs.append(args),
    )
    monkeypatch.setattr(web_app, 'db_manager', fake_db)
    monkeypatch.setattr(feat_mod, 'business_template_defs', lambda: {})

    app = Flask(__name__)
    app.secret_key = 'feature-modal-conflict-secret'
    app.config['BASE_DIR'] = str(base)
    app.register_blueprint(feat_mod.create_features_blueprint(cm, str(base)))
    client = app.test_client()

    store = BioTemplateStore(str(base / 'dd' / 'biometrics.db'), config_manager=cm)

    def login_as(user):
        with client.session_transaction() as sess:
            sess['logged_in'] = True
            sess['user'] = user

    def seed_face(name):
        tpl = BioTemplate(modality='face', quality=0.92,
                          arrays={'embedding': np.ones(32, dtype=np.float32)})
        assert store.save(name, tpl, device_id='admin')
        fake_db.add_face(name, np.ones(32, dtype=np.float32), device_id='admin',
                         metadata={'is_admin': False})
        return tpl

    return {
        'base': base, 'client': client, 'store': store, 'login_as': login_as,
        'fake_db': fake_db, 'seed_face': seed_face, 'audit_logs': audit_logs,
    }


def _sig_bundle(style=2, count=3, channel='mouse'):
    return json.dumps({
        'policy': 'smart',
        'channels': {channel: [sample_dict(style, i, channel) for i in range(count)]},
    }, ensure_ascii=False)


def _post_sig(client, name, modalities=('signature',), overwrite=None, style=2,
              is_admin='0', groups='["all"]'):
    form = {
        'name': name,
        'modalities': json.dumps(list(modalities)),
        'device_ids': '["admin"]',
        'groups': groups,
        'list_type': 'white',
        'is_admin': is_admin,
        'admin_modalities': '[]',
        'info_template': '{}',
    }
    if overwrite is not None:
        form['overwrite'] = '1' if overwrite else '0'
    if 'signature' in modalities:
        bundle = _sig_bundle(style=style)
        form['signature_bundle'] = bundle
        form['file_signature'] = (io.BytesIO(bundle.encode('utf-8')), 'signature_bundle.json')
    return client.post('/api/features/enroll', data=form, content_type='multipart/form-data')


class TestCrossModalityNoFalseWarning:
    def test_existing_face_add_signature_super_admin_direct_200(self, web_env):
        web_env['seed_face']('杨海琦')
        web_env['login_as']('admin')
        r = _post_sig(web_env['client'], '杨海琦', ('signature',), overwrite=None)
        body = r.get_json()
        assert r.status_code == 200 and body['ok'] is True, (r.status_code, body)
        assert body.get('code') != 'exists' and 'conflict_modalities' not in body
        assert [s['modality'] for s in body['saved']] == ['signature']
        # 签名已保存，人脸仍在且未受影响
        assert web_env['store'].load('杨海琦', 'signature') is not None
        assert web_env['store'].load('杨海琦', 'face') is not None
        assert len(web_env['fake_db'].database.get('杨海琦') or []) == 1

    def test_normal_admin_self_add_signature_to_existing_face_direct_200_role_locked(self, web_env):
        web_env['seed_face']('杨海琦')
        set_role(str(web_env['base']), '杨海琦', ['face'],
                 extra={'groups': 'team_a', 'list_type': 'white'})
        web_env['login_as']('杨海琦')
        r = _post_sig(web_env['client'], '杨海琦', ('signature',), overwrite=None,
                      is_admin='1', groups='["privileged"]')
        body = r.get_json()
        assert r.status_code == 200 and body['ok'] is True and body.get('self_service') is True, body
        assert body.get('code') != 'exists'
        assert web_env['store'].load('杨海琦', 'signature') is not None
        assert web_env['store'].load('杨海琦', 'face') is not None
        role = get_role(str(web_env['base']), '杨海琦')
        assert role and role['login_modalities'] == ['face']
        assert role.get('groups') == 'team_a' and role.get('list_type') == 'white'


class TestSameModalityOverwriteConfirm:
    def test_repeat_signature_returns_409_clean_single_message_and_writes_nothing(self, web_env):
        web_env['seed_face']('杨海琦')
        web_env['login_as']('admin')
        r1 = _post_sig(web_env['client'], '杨海琦', ('signature',), overwrite=None, style=2)
        assert r1.status_code == 200, r1.get_json()
        before = web_env['store'].load('杨海琦', 'signature')
        assert before is not None

        # 不带 overwrite 再次提交同一「签名」模态 -> 409 确认覆盖
        r2 = _post_sig(web_env['client'], '杨海琦', ('signature',), overwrite=None, style=3)
        body = r2.get_json()
        assert r2.status_code == 409 and body['code'] == 'exists', (r2.status_code, body)
        assert body['conflict_modalities'] == ['signature']
        msg = body['message']
        assert '签名' in msg
        assert '人脸' not in msg  # 人脸不是冲突模态，不该出现在覆盖提示里误导用户
        assert msg.count('覆盖') == 1
        assert '已存在同名的特征记录' not in msg
        assert '继续会覆盖所选模态的旧记录' not in msg
        # 未确认前旧签名模板保持不变
        assert web_env['store'].load('杨海琦', 'signature').digest() == before.digest()

    def test_confirmed_overwrite_replaces_even_higher_quality_baseline_and_keeps_face(self, web_env):
        web_env['seed_face']('杨海琦')
        web_env['login_as']('admin')
        # 预置一个极高分数（0.99）的旧签名模板：确认覆盖时必须能替换它，不能被「已有更高质量模板」拦下
        old_tpl = BioTemplate(modality='signature', quality=0.99,
                              arrays={'synthetic_marker': np.array([7, 7, 7], dtype=np.float32)})
        assert web_env['store'].save('杨海琦', old_tpl, device_id='admin')
        assert web_env['store'].load('杨海琦', 'signature', 'admin').digest() == old_tpl.digest()

        r = _post_sig(web_env['client'], '杨海琦', ('signature',), overwrite=True, style=2)
        body = r.get_json()
        assert r.status_code == 200 and body['ok'] is True, (r.status_code, body)
        after = web_env['store'].load('杨海琦', 'signature', 'admin')
        assert after is not None and after.digest() != old_tpl.digest()
        assert after.quality < 0.99  # 确实是用较低分新模板替换了旧的 0.99 高分模板
        assert 'synthetic_marker' not in after.arrays
        # 人脸模态完全保留
        assert web_env['store'].load('杨海琦', 'face') is not None
        assert len(web_env['fake_db'].database.get('杨海琦') or []) == 1

    def test_partial_conflict_names_only_conflicting_modality(self, web_env):
        web_env['seed_face']('李某')
        voice_tpl = BioTemplate(modality='voiceprint', quality=0.88,
                                arrays={'voice_vec': np.ones(16, dtype=np.float32)})
        assert web_env['store'].save('李某', voice_tpl, device_id='admin')
        web_env['login_as']('admin')

        # 同时勾选「签名（未录入过）+ 声纹（已录入过）」，只有「声纹」需要确认覆盖
        r = _post_sig(web_env['client'], '李某', ('signature', 'voiceprint'), overwrite=None)
        body = r.get_json()
        assert r.status_code == 409 and body['code'] == 'exists', (r.status_code, body)
        assert body['conflict_modalities'] == ['voiceprint']
        assert '声纹' in body['message'] and '签名' not in body['message']
        # 用户未确认前，任何模态都不写入
        assert web_env['store'].load('李某', 'signature') is None
        assert web_env['store'].load('李某', 'voiceprint').digest() == voice_tpl.digest()


def test_frontend_features_js_no_duplicate_confirm_concat():
    js = (Path(__file__).resolve().parents[1] /
          'web_admin' / 'static' / 'js' / 'pages' / 'features.js').read_text(encoding='utf-8')
    assert '继续会覆盖所选模态的旧记录' not in js
    assert "data.message + '\\n\\n" not in js
    assert 'confirm(msg)' in js
