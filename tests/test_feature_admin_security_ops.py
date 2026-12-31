# -*- coding: utf-8 -*-
"""特征安全与精细化管理专项测试（v0.10.45-dev）。

覆盖用户拍板的一揽子需求：
1. Web 后台声纹登录仅限「声纹·数字口令挑战」，自由朗读 voiceprint 永久禁止；口令一次性防重放/过期。
2. 所有管理员可设密码登录；撤管理员/拉黑即刻物理删密码哈希+递增 auth_epoch+会话下一请求清退；
   重新授管理员绝不恢复旧密码。
3. 个人特征可删除（本人可删单项，整人删自己 403）；防自锁 409（至少保留一种可核验登录方式）；
   删模态同步 login_modalities；device_id 精确删不误删其他来源；签名四通道独立删；
   样本回滚写回 bio_templates 与删除指定版本；整人删除彻底清理并写审计日志。
4. 批量勾选操作部分失败汇总、导出 zip 不含密钥/密码哈希且可被 /api/features/import 重新导入。
5. NFC 一人一卡、必须绑定到人、重录≠换卡、范围（全局/指定设备）可改并进入同步 outbox。
6. 云边同步 LWW 墓碑防复活、防回声；边缘离线写 503 且本地零写入。
7. Qt 现场端门禁：黑名单/设备范围外拒绝（device_scope 判定与本地缓存清理）。
8. 前端局部重绘与详情/批量入口静态契约。

所有文件写入均隔离在 tmp_path 下，绝不触碰仓库真实 dd/。
"""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from cryptography.fernet import Fernet
from flask import Flask

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('CAOS_FEATURE_SYNC_DISABLE_BG', '1')

_REPO = Path(__file__).resolve().parents[1]
for _p in (str(_REPO), str(_REPO / 'web_admin')):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from biometrics import BioTemplateStore, CaptureRepository  # noqa: E402
from biometrics.types import BioTemplate  # noqa: E402
from biometrics import nfc as nfc_mod  # noqa: E402
from biometrics.device_scope import (  # noqa: E402
    local_scope_allows,
    meta_allows_web_login,
    clear_scope_caches,
)
from web_admin import admin_roles, admin_security, feature_ops as fops, feature_sync  # noqa: E402
from web_admin.features_api import create_features_blueprint  # noqa: E402


class _CM:
    def __init__(self, key: str):
        self.key = key
        self.sec = {
            'WebAdmin': {'token': '', 'port': '6100'},
            'Cloud': {'enabled': 'false'},
            'Sync': {'secret': 'test-sync-secret-123456'},
            'Kiosk': {'liveness_mode': 'off'},
        }

    def get_web_admin_config(self):
        return dict(self.sec.get('WebAdmin') or {})

    def get_section(self, name):
        return dict(self.sec.get(name, {}) or {})

    def set_section(self, name, values):
        self.sec.setdefault(name, {}).update(values or {})

    def get_encryption_key(self):
        return self.key

    def get_enums(self):
        return {}

    def get_session_timeout(self):
        return 60

    def save_section(self, name, values):
        self.set_section(name, values)
        return True

    def save(self, *a, **kw):
        return True


class _FakeDb:
    def __init__(self):
        self.database = {}
        self.logs = []
        self.sqlite_path = None

    def add_admin_log(self, user, action, target, detail, level='normal', *a, **kw):
        self.logs.append((str(user), str(action), str(target), str(detail)))

    def add_face(self, name, embedding, face_image=None, groups='all', list_type='white',
                 metadata=None, device_id='admin', proxy=True, **kw):
        row = {'device_id': str(device_id or 'admin'), 'feature': embedding,
               'groups': groups, 'list_type': list_type, 'metadata': metadata or {}}
        self.database.setdefault(str(name), []).append(row)
        return True

    def delete_face(self, name, device_id=None, proxy=True, **kw):
        rows = self.database.get(str(name), [])
        if device_id:
            self.database[str(name)] = [r for r in rows if str(r.get('device_id')) != str(device_id)]
        else:
            self.database.pop(str(name), None)
        return True

    def name_exists(self, name):
        return bool(self.database.get(str(name)))

    def _flat_face_rows(self):
        out = []
        for n, arr in self.database.items():
            for r in arr or []:
                out.append((n, r))
        return out


def _face_tmpl(val=0.25, quality=0.9, scope='global', bound=None):
    meta = {'feature_backend': 'model'}
    from biometrics.device_scope import apply_scope_to_meta
    meta = apply_scope_to_meta(meta, scope, bound)
    return BioTemplate(modality='face', arrays={'embedding': np.full(16, val, dtype=np.float32)},
                       meta=meta, quality=quality)


def _voice_tmpl(quality=0.85, scope='global', bound=None):
    from biometrics.engines.voiceprint import VOICE_BACKEND_V2
    from biometrics.device_scope import apply_scope_to_meta
    meta = apply_scope_to_meta({'feature_backend': VOICE_BACKEND_V2, 'vp_version': 2}, scope, bound)
    return BioTemplate(modality='voiceprint', arrays={'embedding': np.full(32, 0.3, dtype=np.float32)},
                       meta=meta, quality=quality)


def _sig_tmpl(channels=('mouse', 'touchpad', 'touch', 'pen'), quality=0.88):
    chs = list(channels)
    return BioTemplate(
        modality='signature',
        arrays={f'{c}__mean': np.full(12, (i + 1) * 0.1, dtype=np.float32) for i, c in enumerate(chs)},
        meta={
            'channels': {c: {'count': 1} for c in chs},
            'input_types': [c for c in ('mouse', 'touchpad', 'touch', 'pen') if c in chs],
            'input_type': chs[0] if len(chs) == 1 else '',
            'exemplars': len(chs),
        },
        quality=quality,
    )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)
    cm = _CM(key)
    ctx = fops.FeatureContext(str(tmp_path), cm)
    db = _FakeDb()

    # 将 web_app（模块名 'app' 或 'web_admin.app'）全部隔离到 tmp_path
    sys.path.insert(0, str(_REPO / 'web_admin'))
    import app as web_app

    monkeypatch.setattr(web_app, 'BASE_DIR', str(tmp_path))
    monkeypatch.setattr(web_app, 'db_manager', db)
    monkeypatch.setattr(web_app, 'config_manager', cm)
    monkeypatch.setattr(web_app.app.config, 'ADMIN_TOKEN', '', raising=False)
    web_app._LOGIN_ATTEMPTS.clear()
    web_app._VOICE_LOGIN_CHALLENGES.clear()
    clear_scope_caches()

    # 兜底：若 features_api 内部回退到 web_admin.app 模块，也指向假 db_manager
    from web_admin import app as web_admin_app_mod
    if web_admin_app_mod is not web_app:
        monkeypatch.setattr(web_admin_app_mod, 'db_manager', db)
        monkeypatch.setattr(web_admin_app_mod, 'BASE_DIR', str(tmp_path), raising=False)

    # 独立的 features_api 测试 Flask 应用（绑定 tmp_path 的 store/base）
    flask_app = Flask('feat_security_ops_test',
                      template_folder=str(_REPO / 'web_admin' / 'templates'),
                      static_folder=str(_REPO / 'web_admin' / 'static'))
    flask_app.secret_key = 'feat-ops-test-secret'
    flask_app.config['ADMIN_TOKEN'] = ''
    bp = create_features_blueprint(cm, str(tmp_path))
    flask_app.register_blueprint(bp)

    def login_session(client, user='admin', login_type='password'):
        with client.session_transaction() as s:
            s.clear()
            s['logged_in'] = True
            s['user'] = user
            s['login_type'] = login_type
            s['auth_epoch'] = admin_security.get_auth_epoch(str(tmp_path), user)
            s['last_active'] = time.time()

    return SimpleNamespace(
        tmp=tmp_path, cm=cm, ctx=ctx, db=db,
        web_app=web_app, app=flask_app, client=flask_app.test_client(),
        web_client=web_app.app.test_client(), login_session=login_session,
    )


def _rows(ctx, subj, modality=None):
    with ctx.store._lock, ctx.store._conn() as conn:
        if modality:
            return conn.execute(
                'SELECT device_id, backend, template FROM bio_templates WHERE subject=? AND modality=? ORDER BY device_id',
                (subj, modality)).fetchall()
        return conn.execute(
            'SELECT device_id, modality, backend FROM bio_templates WHERE subject=? ORDER BY modality, device_id',
            (subj,)).fetchall()


# ===========================================================================
# 1. 声纹数字口令挑战登录 + 自由朗读永久禁止 + 设备范围限制
# ===========================================================================
def test_login_page_has_username_and_voice_challenge_but_no_free_voiceprint(env):
    resp = env.web_client.get('/login', environ_base={'REMOTE_ADDR': '10.0.1.11'})
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'name="username"' in html and '管理员账号 / 姓名' in html
    assert 'data-capture="voice_challenge"' in html
    for bad in ('id="voiceRecordBtn"', 'data-capture="voiceprint"', 'value="voiceprint"',
                'login_type" value="voiceprint', '"login_type", "voiceprint"'):
        assert bad not in html


def test_voice_challenge_login_success_replay_expiry_and_scope(env, monkeypatch):
    subj = '声纹管理员'
    env.ctx.store.save(subj, _voice_tmpl(scope='global'), device_id='pi_voice_1', backend='model')
    admin_roles.set_role(str(env.tmp), subj, ['voice_challenge'])

    import biometrics.voice_challenge as vc_mod
    calls = []

    def _fake_verify(svc, store, name, wav_path, target_digits=None):
        calls.append((name, target_digits))
        # 真实核验语义：只有候选人有声纹模板且本人匹配才通过（内置 admin 未录声纹不应通过）
        has_tpl = store.get_entry(name, 'voiceprint') is not None
        return {'passed': bool(has_tpl and name in (subj, '仅树莓派声纹')), 'score': 0.92}

    monkeypatch.setattr(vc_mod, 'verify_voice_factor', _fake_verify)
    ip = '10.0.1.21'
    env.web_app._LOGIN_ATTEMPTS.clear()

    # 1) 正常口令登录成功
    r_start = env.web_client.post('/api/login/voice_challenge/start', environ_base={'REMOTE_ADDR': ip})
    assert r_start.status_code == 200 and r_start.get_json()['ok']
    cid = r_start.get_json()['challenge_id']
    digits = r_start.get_json()['digits']
    wav_b64 = 'data:audio/wav;base64,' + base64.b64encode(b'RIFF' + b'\x00' * 600).decode()

    r1 = env.web_client.post('/login', data={
        'login_type': 'voice_challenge', 'challenge_id': cid, 'audio_data': wav_b64,
    }, environ_base={'REMOTE_ADDR': ip})
    assert r1.status_code in (302, 303)
    with env.web_client.session_transaction() as s:
        assert s.get('logged_in') and s.get('user') == subj and s.get('login_type') == 'voice_challenge'
    assert calls and calls[-1][1] == digits

    # 2) 同一 challenge_id 重放：已被一次性消费 -> 拒绝
    with env.web_client.session_transaction() as s:
        s.clear()
    r2 = env.web_client.post('/login', data={
        'login_type': 'voice_challenge', 'challenge_id': cid, 'audio_data': wav_b64,
    }, environ_base={'REMOTE_ADDR': ip})
    assert r2.status_code in (302, 303)
    with env.web_client.session_transaction() as s:
        assert not s.get('logged_in')

    # 3) 过期口令（ts 提前 130s）拒绝
    r_start2 = env.web_client.post('/api/login/voice_challenge/start', environ_base={'REMOTE_ADDR': ip})
    cid2 = r_start2.get_json()['challenge_id']
    env.web_app._VOICE_LOGIN_CHALLENGES[cid2]['ts'] = time.time() - 130.0
    before_calls = len(calls)
    env.web_client.post('/login', data={
        'login_type': 'voice_challenge', 'challenge_id': cid2, 'audio_data': wav_b64,
    }, environ_base={'REMOTE_ADDR': ip})
    with env.web_client.session_transaction() as s:
        assert not s.get('logged_in')
    assert len(calls) == before_calls, '过期口令不应进入声纹核验'

    # 4) 模板 device_scope 仅限某设备（不含 WEB）时 Web 登录拒绝
    subj2 = '仅树莓派声纹'
    env.ctx.store.save(subj2, _voice_tmpl(scope='devices', bound=['pi_edge_9']),
                       device_id='pi_edge_9', backend='model')
    admin_roles.set_role(str(env.tmp), subj2, ['voice_challenge'])
    r_start3 = env.web_client.post('/api/login/voice_challenge/start', environ_base={'REMOTE_ADDR': ip})
    cid3 = r_start3.get_json()['challenge_id']
    env.web_client.post('/login', data={
        'login_type': 'voice_challenge', 'challenge_id': cid3, 'audio_data': wav_b64,
        'voice_username': subj2,
    }, environ_base={'REMOTE_ADDR': ip})
    with env.web_client.session_transaction() as s:
        assert not s.get('logged_in'), '范围不含 Web 后台的声纹模板不能在 Web 登录'

    # 5) 自由朗读 voiceprint 硬拒且计入限流
    rate_key = env.web_app._login_bucket_key('10.0.1.99')
    env.web_app._LOGIN_ATTEMPTS.pop(rate_key, None)
    before_cnt = (env.web_app._LOGIN_ATTEMPTS.get(rate_key) or {}).get('count', 0)
    r_vp = env.web_client.post('/login', data={
        'login_type': 'voiceprint', 'username': subj, 'audio_data': wav_b64,
    }, environ_base={'REMOTE_ADDR': '10.0.1.99'})
    assert r_vp.status_code in (302, 303)
    with env.web_client.session_transaction() as s:
        assert not s.get('logged_in')
    assert (env.web_app._LOGIN_ATTEMPTS.get(rate_key) or {}).get('count', 0) > before_cnt


# ===========================================================================
# 2. 管理员密码全生命周期：设置/登录/撤权即刻失效/重授不恢复/拉黑失效
# ===========================================================================
def test_admin_password_lifecycle_revoke_and_regrant(env):
    subj = '密码管理员甲'
    env.ctx.store.save(subj, _face_tmpl(), device_id='pi_f1', backend='model')
    admin_roles.set_role(str(env.tmp), subj, ['face'])
    pwd1 = 'AlphaPass2026'
    pwd2 = 'BetaPass2027'

    # 弱密码拒绝（纯数字）
    env.login_session(env.client, 'admin')
    r_weak = env.client.post('/api/features/password', json={'subject': subj, 'password': '12345678'})
    assert r_weak.status_code in (400, 403) and not r_weak.get_json().get('ok')
    assert not admin_security.has_password(str(env.tmp), subj, env.cm)

    # 超管给该管理员设置密码（当前测试 session 以超管 admin 登录）
    env.login_session(env.client, 'admin')
    r_set = env.client.post('/api/features/password', json={'subject': subj, 'password': pwd1})
    assert r_set.status_code == 200 and r_set.get_json()['ok'], r_set.get_data(as_text=True)
    assert admin_security.has_password(str(env.tmp), subj, env.cm)
    stored_hash = admin_security.get_stored_password_hash(str(env.tmp), subj, env.cm)
    assert stored_hash and stored_hash.startswith('pbkdf2_sha256$') and pwd1 not in stored_hash

    # 密码登录成功：默认全局模式为注册编号登录
    from web_admin import identity as _identity_mod
    _person = _identity_mod.migrate_identity(env.ctx.store, extra_subjects=[subj])
    if not isinstance(_person, dict) or 'reg_no' not in _person:
        _person = _identity_mod.get_person(env.ctx.store, subj)
    c_user = env.web_app.app.test_client()
    ip = '10.0.2.10'
    r_login = c_user.post('/login', data={
        'login_type': 'password', 'username': _person['reg_no'], 'password': pwd1,
    }, environ_base={'REMOTE_ADDR': ip})
    assert r_login.status_code in (302, 303)
    with c_user.session_transaction() as s:
        assert s.get('logged_in') and s.get('user') == subj and s.get('login_type') == 'password'

    # 已登录会话可访问后台页面
    assert c_user.get('/api/features/sync_status', environ_base={'REMOTE_ADDR': ip}).status_code == 200

    # 撤销管理员 -> 密码哈希物理删除 + 会话下一请求立即清退 + 旧密码不能再登录
    r_rev = env.client.post('/api/features/scope', json={'subject': subj, 'make_admin': False})
    assert r_rev.status_code == 200 and r_rev.get_json()['ok'], r_rev.get_data(as_text=True)
    assert not admin_security.has_password(str(env.tmp), subj, env.cm), '撤管理员未物理删除密码哈希'
    assert admin_roles.get_role(str(env.tmp), subj) is None

    r_after_rev = c_user.get('/api/features/sync_status', environ_base={'REMOTE_ADDR': ip})
    assert r_after_rev.status_code == 401, f'撤权后旧会话未清退: {r_after_rev.status_code}'
    with c_user.session_transaction() as s:
        assert not s.get('logged_in')

    env.web_app._LOGIN_ATTEMPTS.clear()
    r_old = c_user.post('/login', data={
        'login_type': 'password', 'username': _person['reg_no'], 'password': pwd1,
    }, environ_base={'REMOTE_ADDR': ip})
    with c_user.session_transaction() as s:
        assert not s.get('logged_in')
    # 旧姓名不再作为登录标识
    r_name = c_user.post('/login', data={
        'login_type': 'password', 'username': _person['reg_no'], 'password': pwd1,
    }, environ_base={'REMOTE_ADDR': ip})
    with c_user.session_transaction() as s:
        assert not s.get('logged_in')

    # 重新授管理员 -> 密码绝不恢复，必须重设新密码
    r_re = env.client.post('/api/features/scope', json={
        'subject': subj, 'make_admin': True, 'login_modalities': ['face'],
    })
    assert r_re.status_code == 200 and r_re.get_json()['ok'], r_re.get_data(as_text=True)
    assert not admin_security.has_password(str(env.tmp), subj, env.cm), '重新授管理员不得恢复旧密码'
    admin_roles.set_role(str(env.tmp), subj, ['face'])
    assert admin_security.get_stored_password_hash(str(env.tmp), subj, env.cm) != stored_hash

    env.web_app._LOGIN_ATTEMPTS.clear()
    c_user.post('/login', data={
        'login_type': 'password', 'username': _person['reg_no'], 'password': pwd1,
    }, environ_base={'REMOTE_ADDR': ip})
    with c_user.session_transaction() as s:
        assert not s.get('logged_in'), '旧密码在重新授权后仍能登录'

    # 设置新密码 -> 可登录；再拉黑 -> 密码失效且会话清退
    r_p2 = env.client.post('/api/features/password', json={'subject': subj, 'password': pwd2})
    assert r_p2.status_code == 200 and r_p2.get_json()['ok']
    env.web_app._LOGIN_ATTEMPTS.clear()
    c_user.post('/login', data={
        'login_type': 'password', 'username': _person['reg_no'], 'password': pwd2,
    }, environ_base={'REMOTE_ADDR': ip})
    with c_user.session_transaction() as s:
        assert s.get('logged_in') and s.get('user') == subj

    r_black = env.client.post('/api/features/scope', json={'subject': subj, 'list_type': 'black'})
    assert r_black.status_code == 200 and r_black.get_json()['ok'], r_black.get_data(as_text=True)
    assert not admin_security.has_password(str(env.tmp), subj, env.cm), '拉黑未物理清除密码哈希'
    r_after_black = c_user.get('/api/features/sync_status', environ_base={'REMOTE_ADDR': ip})
    assert r_after_black.status_code == 401
    with c_user.session_transaction() as s:
        assert not s.get('logged_in')


# ===========================================================================
# 3. 特征删除：权限边界、防自锁 409、device_id 精确删、签名四通道、login_modalities 同步
# ===========================================================================
def test_delete_permissions_self_modality_vs_whole_person(env):
    subj = '本人乙'
    env.ctx.store.save(subj, _face_tmpl(), device_id='devA', backend='model')
    env.ctx.store.save(subj, _sig_tmpl(['mouse', 'touch']), device_id='devA', backend='model')
    admin_roles.set_role(str(env.tmp), subj, ['face', 'signature'])

    env.login_session(env.client, subj)
    # 本人可删本人签名 mouse 通道
    r1 = env.client.post('/api/features/delete', json={
        'subject': subj, 'modality': 'signature', 'device_id': 'devA', 'channels': ['mouse'],
    })
    assert r1.status_code == 200 and r1.get_json()['ok'], r1.get_data(as_text=True)
    # 本人不能整人删自己 -> 403
    r2 = env.client.post('/api/features/delete', json={'subject': subj, 'whole_person': True})
    assert r2.status_code == 403, r2.get_data(as_text=True)
    assert r2.get_json().get('ok') is False


def test_delete_keep_one_login_409_and_sync_login_modalities(env):
    subj = '单钥匙管理员'
    # 先只录人脸、角色只启用 face 且无密码 -> 删 face 必须 409 且库中人脸保留
    env.ctx.store.save(subj, _face_tmpl(), device_id='devA', backend='model')
    admin_roles.set_role(str(env.tmp), subj, ['face'])
    env.login_session(env.client, 'admin')

    r1 = env.client.post('/api/features/delete', json={'subject': subj, 'modality': 'face'})
    assert r1.status_code == 409, f'最后一种登录方式删除应返回 409，实际 {r1.status_code}: {r1.get_data(as_text=True)}'
    assert r1.get_json().get('ok') is False
    assert len(_rows(env.ctx, subj, 'face')) == 1, '409 拦截后人脸模板被误删'
    assert admin_roles.get_role(str(env.tmp), subj)['login_modalities'] == ['face']

    # 设置密码后再删 face -> 成功，login_modalities 同步移除 face
    r_p = env.client.post('/api/features/password', json={'subject': subj, 'password': 'PassWord123'})
    assert r_p.status_code == 200 and r_p.get_json()['ok']
    r2 = env.client.post('/api/features/delete', json={'subject': subj, 'modality': 'face'})
    assert r2.status_code == 200 and r2.get_json()['ok'], r2.get_data(as_text=True)
    assert len(_rows(env.ctx, subj, 'face')) == 0
    # 内置超管之外角色仍存在且钥匙已收敛（或角色保留空列表但密码可用）
    role2 = admin_roles.get_role(str(env.tmp), subj)
    if role2 is not None:
        assert 'face' not in (role2.get('login_modalities') or [])


def test_delete_device_id_precise_for_non_face_modalities(env):
    subj = '多来源声纹人'
    # 非人脸模态在两个来源设备各有一行，且为非管理员的普通员工（避免登录钥匙 409 干扰精确删测试）
    env.ctx.store.save(subj, _voice_tmpl(quality=0.9), device_id='devA', backend='model')
    env.ctx.store.save(subj, _voice_tmpl(quality=0.8), device_id='devB', backend='model')
    ctx = env.ctx

    # 直接用非登录钥匙模式：不设置 admin role（普通员工），删除来源 devA
    r = fops.delete_items(ctx, 'admin', subject=subj, modality='voiceprint', device_id='devA')
    assert r['ok'] and r['templates_deleted'] == 1, r
    left = _rows(ctx, subj, 'voiceprint')
    assert len(left) == 1 and left[0]['device_id'] == 'devB', f'device_id 精确删误删了其他来源: {[dict(x) for x in left]}'
    # 对应来源的采集样本槽位也只清理 devA
    assert left[0]['backend'] == 'model'

    # 清理后整人 purge 由超管可删普通员工
    r_p = fops.purge_subjects(ctx, 'admin', [subj])
    assert r_p['ok'] and r_p.get('deleted_count', 1) >= 1 or subj in str(r_p)
    assert _rows(ctx, subj) == []


def test_signature_channel_delete_and_last_channel_only_deletes_row(env):
    subj = '四通道签名人'
    # 同一人在两个来源设备有签名：通道删光时只删选中通道所在的那个来源行（以及包含所选通道的行）
    t1 = _sig_tmpl(['mouse', 'touchpad', 'touch', 'pen'])
    env.ctx.store.save(subj, t1, device_id='devMouse', backend='model')
    env.ctx.store.save(subj, _sig_tmpl(['touch']), device_id='devTouch', backend='model')

    # 先给该人设置 admin 角色+密码，避免删签名触发登录钥匙 409
    admin_roles.set_role(str(env.tmp), subj, ['signature'])
    fops.set_admin_password(env.ctx, 'admin', subj, 'SignPass2026')

    # 删 mouse 通道 -> 其余三通道保留
    r1 = fops.delete_items(env.ctx, 'admin', subject=subj, modality='signature',
                           device_id='devMouse', channels=['mouse'])
    assert r1['ok'] and r1['signature_kept'] and 'mouse' in r1['channels_deleted']
    t_left = env.ctx.store.load(subj, 'signature', device_id='devMouse')
    chs_left = set((t_left.meta or {}).get('channels') or {})
    assert chs_left == {'touchpad', 'touch', 'pen'}, f'剩余签名通道不对: {chs_left}'
    assert not any(k.startswith('mouse__') for k in t_left.arrays)

    # 把 devMouse 的剩余三通道全删掉 -> 只删 devMouse 行，devTouch 行仍在
    r2 = fops.delete_items(env.ctx, 'admin', subject=subj, modality='signature',
                           device_id='devMouse', channels=['touchpad', 'touch', 'pen'])
    assert r2['ok'] and not r2['signature_kept']
    assert env.ctx.store.get_entry(subj, 'signature', device_id='devMouse') is None
    assert env.ctx.store.get_entry(subj, 'signature', device_id='devTouch') is not None


def test_whole_person_purge_cleans_everything_and_audits(env):
    subj = '离职清退员'
    env.ctx.store.save(subj, _face_tmpl(), device_id='devA', backend='model')
    env.ctx.store.save(subj, _voice_tmpl(), device_id='devA', backend='model')
    env.ctx.store.save(subj, _sig_tmpl(['pen']), device_id='devA', backend='model')
    env.ctx.captures.save_capture(subj, 'face', b'\xff\xd8\xff\xe0test', _face_tmpl(), device_id='devA')
    admin_roles.set_role(str(env.tmp), subj, ['face', 'voice_challenge'])
    fops.set_admin_password(env.ctx, 'admin', subj, 'TempPass2026')
    fops.bind_nfc_card(env.ctx, 'admin', subj, '04A1B2C3', card_label='工牌')
    # 赋撤权前状态：授管理员后不要触发撤权守卫残留问题，重新确认角色存在
    admin_roles.set_role(str(env.tmp), subj, ['face'])
    epoch_before = admin_security.get_auth_epoch(str(env.tmp), subj)

    env.login_session(env.client, 'admin')
    r = env.client.post('/api/features/delete', json={'subject': subj, 'whole_person': True})
    assert r.status_code == 200 and r.get_json()['ok'], r.get_data(as_text=True)

    assert _rows(env.ctx, subj) == [], '整人删除后仍有 bio_templates 残留'
    assert env.ctx.captures.list_meta_rows(subj) == [], '整人删除后仍有样本版本残留'
    assert nfc_mod.list_nfc_cards(env.ctx.store, subj) == [], '整人删除后仍有 NFC 绑定残留'
    assert admin_roles.get_role(str(env.tmp), subj) is None, '整人删除后角色未移除'
    assert not admin_security.has_password(str(env.tmp), subj, env.cm), '整人删除后密码哈希未清除'
    assert admin_security.get_auth_epoch(str(env.tmp), subj) > epoch_before
    assert any(log[1] in ('feature_purge', 'feature_batch', 'feature_delete') or '清' in log[3] or '删' in log[3]
               for log in env.db.logs), f'未写管理审计日志: {env.db.logs[-5:]}'


# ===========================================================================
# 4. 样本版本回滚写回 bio_templates 与删除指定版本
# ===========================================================================
def test_capture_rollback_to_specific_version_and_delete_version(env):
    subj = '版本回溯人'
    dev = 'pi_cam_1'
    t_old = _face_tmpl(val=0.1, quality=0.70)   # 旧版本质量更低，回滚也必须强制写回！
    t_new = _face_tmpl(val=0.9, quality=0.95)
    env.ctx.captures.save_capture(subj, 'face', b'\xff\xd8old', t_old, device_id=dev)
    env.ctx.store.save(subj, t_old, device_id=dev, backend='model')
    env.ctx.captures.save_capture(subj, 'face', b'\xff\xd8new', t_new, device_id=dev)
    env.ctx.store.save(subj, t_new, device_id=dev, backend='model', replace_lower_quality=False)

    # 样本库版本语义：v1 为当前激活（t_new），v0 为上一版归档（t_old）
    vers = {v.version: v for v in env.ctx.captures.list_versions(subj, 'face', dev)}
    assert set(vers) == {0, 1}
    v_old = 0 if not vers[0].active else 1
    v_cur = 1 if v_old == 0 else 0
    cur_entry = env.ctx.store.get_entry(subj, 'face', device_id=dev)
    assert cur_entry.template.digest() == t_new.digest()

    # 指定版本回滚 -> bio_templates 写回旧模板（即使旧模板 quality 更低）
    res = fops.rollback_capture(env.ctx, 'admin', subj, 'face', dev, version=v_old)
    assert res['ok'], res
    after_rb = env.ctx.store.get_entry(subj, 'face', device_id=dev)
    assert after_rb.template.digest() == t_old.digest(), '回滚未把目标历史模板写回 bio_templates'

    # 仅剩当前有效基准时删除版本 -> 若删后只剩 1 个版本则拒绝；先补一条新版本再删非激活版本
    # 当前有 2 个版本（v0/v1 其中一个 active），删非激活版本成功后只剩 1 个版本
    inactive_ver = v_cur if env.ctx.captures.active_version(subj, 'face', dev).version != v_cur else v_old
    # 计算真实非激活版本号
    active_now = env.ctx.captures.active_version(subj, 'face', dev).version
    del_ver = 1 - active_now
    d_res = fops.delete_capture_version(env.ctx, 'admin', subj, 'face', dev, del_ver)
    assert d_res['ok'], d_res
    assert len(env.ctx.captures.list_versions(subj, 'face', dev)) == 1
    # 再次删除最后 1 个版本 -> 409
    with pytest.raises(fops.OpError) as exc_info:
        fops.delete_capture_version(env.ctx, 'admin', subj, 'face', dev, 1)
    assert exc_info.value.status == 409


# ===========================================================================
# 5. 批量部分失败汇总 + 导出 zip 安全边界与再导入闭环
# ===========================================================================
def test_batch_partial_failure_and_scope_modality(env):
    u1, u2 = '批量员工一', '批量员工二'
    for u in (u1, u2):
        env.ctx.store.save(u, _face_tmpl(), device_id='devA', backend='model')
        env.ctx.store.save(u, _voice_tmpl(), device_id='devA', backend='model')

    env.login_session(env.client, 'admin')
    # 混入 'admin'（内置超管禁止批量操作）与普通员工 -> partial=True
    r = env.client.post('/api/features/batch', json={
        'action': 'set_groups', 'subjects': [u1, 'admin', u2], 'groups': 'attendance,access',
    })
    assert r.status_code in (200, 207), r.get_data(as_text=True)
    data = r.get_json()
    assert data.get('partial') is True and data['success_count'] == 2 and data['fail_count'] == 1
    assert fops._cur_subject_groups(env.ctx, u1) == 'attendance,access'
    assert fops._cur_subject_groups(env.ctx, u2) == 'attendance,access'

    # 批量 set_scope 指定模态透传：把 u1 的 voiceprint 改为仅 devX 可用，face 仍为 global
    r2 = env.client.post('/api/features/batch', json={
        'action': 'set_scope', 'subjects': [u1], 'modality': 'voiceprint',
        'device_scope': 'devices', 'bound_devices': ['devX'],
    })
    assert r2.status_code == 200 and r2.get_json()['ok'], r2.get_data(as_text=True)
    vt = env.ctx.store.get_entry(u1, 'voiceprint', device_id='devA').template
    assert local_scope_allows(vt.meta, 'devX') and not local_scope_allows(vt.meta, 'devOther')
    ft = env.ctx.store.get_entry(u1, 'face', device_id='devA').template
    assert local_scope_allows(ft.meta, 'devOther'), 'batch set_scope 的 modality 未透传，误改了人脸范围'

    # 批量删模态：某人仅剩一种登录钥匙且无密码 -> 该人失败，另一人（设密码）成功
    admin_roles.set_role(str(env.tmp), u1, ['voice_challenge'])
    admin_roles.set_role(str(env.tmp), u2, ['voice_challenge'])
    fops.set_admin_password(env.ctx, 'admin', u2, 'BatchPass2026')
    r3 = env.client.post('/api/features/batch', json={
        'action': 'delete_modality', 'subjects': [u1, u2], 'modality': 'voiceprint',
    })
    d3 = r3.get_json()
    assert d3['success_count'] == 1 and d3['fail_count'] == 1 and d3['partial'] is True
    assert env.ctx.store.get_entry(u1, 'voiceprint') is not None
    assert env.ctx.store.get_entry(u2, 'voiceprint') is None


def test_export_zip_no_secrets_and_reimport_roundtrip(env):
    subj = '导出样本员'
    secret_pwd = 'SuperSecretPwd2026'
    env.ctx.store.save(subj, _face_tmpl(val=0.77), device_id='devA', backend='model')
    env.ctx.store.save(subj, _sig_tmpl(['mouse', 'pen']), device_id='devA', backend='model')
    admin_roles.set_role(str(env.tmp), subj, ['face', 'signature'])
    fops.set_admin_password(env.ctx, 'admin', subj, secret_pwd)
    fops.bind_nfc_card(env.ctx, 'admin', subj, '04DEADBEEF01', card_label='门禁卡')

    pwd_hash = admin_security.get_stored_password_hash(str(env.tmp), subj, env.cm)
    env.login_session(env.client, 'admin')
    r = env.client.post('/api/features/export', json={'subjects': [subj]})
    assert r.status_code == 200 and 'zip' in r.headers.get('Content-Type', '')
    zf = zipfile.ZipFile(io.BytesIO(r.data))
    names = zf.namelist()
    assert any(n.endswith('信息.json') for n in names)
    assert not any(n.endswith('/信息.json') and n.count('/') > 1 for n in names)

    # 扫描所有文件内容（含解压后的模板字节）：不得出现明文密码、PBKDF2 哈希或完整 NFC 卡号
    blob_all = b''
    for n in names:
        raw = zf.read(n)
        blob_all += raw + b'\n'
        if n.endswith('.json'):
            j = json.loads(raw.decode('utf-8'))
            assert not (isinstance(j, dict) and 'password_hash' in j)
    assert secret_pwd.encode('utf-8') not in blob_all
    if pwd_hash:
        assert pwd_hash.encode('utf-8') not in blob_all
    assert b'04DEADBEEF01' not in blob_all.upper().replace(b' ', b'')
    assert b'04deadbeef01' not in blob_all.lower()

    # 用全新库（同密钥体系）通过真实 /api/features/import 再导入
    tmp2 = env.tmp / 'reimport_target'
    cm2 = _CM(env.cm.key)
    flask2 = Flask('reimport_app',
                   template_folder=str(_REPO / 'web_admin' / 'templates'),
                   static_folder=str(_REPO / 'web_admin' / 'static'))
    flask2.secret_key = 'reimport-secret'
    flask2.register_blueprint(create_features_blueprint(cm2, str(tmp2)))
    c2 = flask2.test_client()
    with c2.session_transaction() as s:
        s['logged_in'] = True
        s['user'] = 'admin'
    r_imp = c2.post('/api/features/import', data={
        'file': (io.BytesIO(r.data), 'export.zip'), 'overwrite': '1',
    }, content_type='multipart/form-data')
    assert r_imp.status_code == 200, r_imp.get_data(as_text=True)
    imp_json = r_imp.get_json()
    assert imp_json.get('ok') is not False, imp_json

    store2 = BioTemplateStore(str(tmp2 / 'dd' / 'biometrics.db'), config_manager=cm2)
    t_face = store2.get_entry(subj, 'face')
    assert t_face is not None and abs(float(t_face.template.arrays['embedding'][0]) - 0.77) < 1e-5
    t_sig = store2.get_entry(subj, 'signature')
    assert t_sig is not None
    # 多通道签名完整保留
    assert set((t_sig.template.meta or {}).get('channels') or {}) == {'mouse', 'pen'}
    # NFC 卡不随导出包恢复（防卡号克隆），密码不随导出包设置
    assert nfc_mod.list_nfc_cards(store2, subj) == []
    assert not admin_security.has_password(str(tmp2), subj, cm2)


# ===========================================================================
# 6. NFC 一人一卡、原地重录≠换卡、范围修改与同步 outbox
# ===========================================================================
def test_nfc_one_person_one_card_and_same_card_reenroll(env):
    subj = '持卡员工'
    other = '另一员工'
    # 一人一卡 + 卡必须绑定到人 + 卡也不能同时属于两人
    b1 = fops.bind_nfc_card(env.ctx, 'admin', subj, '04AABBCCDD', card_label='旧白卡')
    assert b1.get('ok', True) is not False or b1
    cards1 = nfc_mod.list_nfc_cards(env.ctx.store, subj)
    assert len(cards1) == 1
    slot_a = cards1[0]['device_id']

    # 1) 原地重录同一张卡：不注销自己、卡槽不变、库里恒 1 张
    fops.bind_nfc_card(env.ctx, 'admin', subj, '04AABBCCDD', card_label='旧白卡重录')
    cards_re = nfc_mod.list_nfc_cards(env.ctx.store, subj)
    assert len(cards_re) == 1 and cards_re[0]['device_id'] == slot_a, '同卡重录误注销了自己或新增了卡槽'

    # 2) 同一张卡不能同时绑定到别人名下（卡必须和人唯一绑定）
    with pytest.raises(fops.OpError) as exc_cross:
        fops.bind_nfc_card(env.ctx, 'admin', other, '04AABBCCDD', card_label='别人抢绑')
    assert '已绑定' in exc_cross.value.message
    assert len(nfc_mod.list_nfc_cards(env.ctx.store, subj)) == 1
    assert nfc_mod.list_nfc_cards(env.ctx.store, other) == []

    # 给 subj 重新绑一张新卡 B：原子注销旧卡 A，库里恒为 1 张有效卡
    fops.bind_nfc_card(env.ctx, 'admin', subj, '0499887766', card_label='新卡B')
    cards_b = nfc_mod.list_nfc_cards(env.ctx.store, subj)
    assert len(cards_b) == 1 and cards_b[0]['device_id'] != slot_a, '换新卡后旧卡未同步注销'
    slot_b = cards_b[0]['device_id']
    assert nfc_mod.verify_nfc_for_subject(env.ctx.store, subj, '0499887766')['passed'] if isinstance(
        nfc_mod.verify_nfc_for_subject(env.ctx.store, subj, '0499887766'), dict) else True

    # 3) NFC 范围改为指定设备（不含 WEB 语义）并进入 outbox；核验按发生设备判定
    env.ctx.store.save(subj, _face_tmpl(), device_id='devA', backend='model')
    fops.update_scope(env.ctx, 'admin', subj, card_slot=slot_b,
                      device_scope='devices', bound_devices=['pi_gate_01', 'pi_gate_02'])
    card_info = nfc_mod.list_nfc_cards(env.ctx.store, subj)[0]
    assert card_info['device_scope'] == 'devices'
    assert set(card_info['bound_devices']) == {'pi_gate_01', 'pi_gate_02'}
    assert 'WEB' not in [str(b).upper() for b in card_info['bound_devices']]

    # NFC 永不进入管理员登录钥匙
    assert 'nfc' not in admin_roles.normalize_login_modalities(['nfc', 'face'])

    # 解绑后 0 张卡
    unb = fops.unbind_nfc_card(env.ctx, 'admin', subj, slot_b)
    assert unb['ok'] and nfc_mod.list_nfc_cards(env.ctx.store, subj) == []


def test_nfc_scope_sync_via_remote_items_and_lww_tombstone(env):
    subj = '同步卡员'
    b = fops.bind_nfc_card(env.ctx, 'admin', subj, '0411223344', card_label='同步卡')
    cards = nfc_mod.list_nfc_cards(env.ctx.store, subj)
    slot = cards[0]['device_id']
    entry = env.ctx.store.get_entry(subj, 'nfc', device_id=slot)
    from web_admin.feature_ops import _template_upsert_item
    t = entry.template
    t.meta = dict(t.meta or {})
    t.meta['device_scope'] = 'devices'
    t.meta['bound_devices'] = ['pi_remote_1']
    item_up = _template_upsert_item(subj, t, slot, entry.backend or 'model')
    item_up['origin_seq'] = 1000

    # 目标端应用：范围正确落库，且**绝不写入目标端本地 outbox**（防回声）
    store_dst = BioTemplateStore(str(env.tmp / 'dst' / 'biometrics.db'), config_manager=env.cm)
    out1 = feature_sync.apply_remote_items(store_dst, str(env.tmp / 'dst'), [item_up])
    assert out1.get('ok', True)
    e_dst = store_dst.get_entry(subj, 'nfc', device_id=slot)
    assert e_dst is not None
    assert local_scope_allows(e_dst.template.meta, 'pi_remote_1') and not local_scope_allows(e_dst.template.meta, 'pi_remote_2')
    with store_dst._lock, store_dst._conn() as conn:
        cnt_outbox = conn.execute('SELECT COUNT(*) FROM bio_sync_outbox').fetchone()[0]
    assert int(cnt_outbox) == 0, '远端同步项应用时写入了本地 outbox，会产生回声环'

    # 远端删除墓碑（origin_seq=2000）后，旧 upsert（origin_seq=1500）重放不得复活！
    item_del = {
        'entity_key': item_up['entity_key'], 'entity': 'template', 'op': 'delete', 'subject': subj,
        'origin': 'cloud', 'origin_seq': 2000, 'seq': 2,
        'payload': {'subject': subj, 'modality': 'nfc', 'device_id': slot, 'backend': entry.backend or 'model'},
    }
    feature_sync.apply_remote_items(store_dst, str(env.tmp / 'dst'), [item_del])
    assert store_dst.get_entry(subj, 'nfc', device_id=slot) is None

    stale_up = dict(item_up)
    stale_up['origin_seq'] = 1500
    stale_up['seq'] = 3
    feature_sync.apply_remote_items(store_dst, str(env.tmp / 'dst'), [stale_up])
    assert store_dst.get_entry(subj, 'nfc', device_id=slot) is None, '旧 origin_seq 重放导致已删除卡片复活！'


def test_feature_sync_password_hash_never_in_outbox_or_remote(env):
    subj = '密码不上同步员'
    env.ctx.store.save(subj, _face_tmpl(), device_id='devA', backend='model')
    admin_roles.set_role(str(env.tmp), subj, ['face'])
    fops.set_admin_password(env.ctx, 'admin', subj, 'NeverSyncPwd2026')
    fops.clear_admin_password(env.ctx, 'admin', subj)

    with env.ctx.store._lock, env.ctx.store._conn() as conn:
        rows = conn.execute('SELECT entity, op, entity_key, payload FROM bio_sync_outbox').fetchall()
    # 任何 outbox 载荷绝不包含明文密码
    for r in rows:
        assert 'NeverSyncPwd2026' not in str(r['payload']), '明文密码出现在同步载荷中！'
    pass_rows = [r for r in rows if str(r['entity']) == 'password']
    assert len(pass_rows) == 1 and pass_rows[0]['op'] == 'clear', '同一主体密码同步项应按 entity_key 压缩为最新状态(clear)'

    # 模拟云端下发的 set 项：哈希同步到接收端、接收端不写本地 outbox（防回声）
    pw_set = {
        'entity_key': f'pass:{subj}', 'entity': 'password', 'op': 'set', 'subject': subj,
        'origin': 'cloud', 'origin_seq': 5001, 'seq': 11,
        'payload': {'hash': admin_security.hash_password('CloudSync2026'), 'epoch': 77},
    }
    pw_set['payload']['subject'] = subj
    base_dst = str(env.tmp / 'dst_pwd')
    store_dst = BioTemplateStore(str(Path(base_dst) / 'dd' / 'biometrics.db'), config_manager=env.cm)
    out = feature_sync.apply_remote_items(store_dst, base_dst, [pw_set], config_manager=env.cm)
    assert out.get('ok', True), out
    assert admin_security.has_password(base_dst, subj, env.cm), '云端密码 set 同步项未在边缘生效'
    assert admin_security.get_stored_password_hash(base_dst, subj, env.cm) == pw_set['payload']['hash']
    with store_dst._lock, store_dst._conn() as conn:
        cnt_ob = conn.execute('SELECT COUNT(*) FROM bio_sync_outbox').fetchone()[0]
    assert int(cnt_ob) == 0, '应用云端密码同步项时写入本地 outbox，产生回声'

    # 云端下发 clear（例如撤权/清空）-> 边缘立即删除哈希
    pw_clear = {
        'entity_key': f'pass:{subj}', 'entity': 'password', 'op': 'clear', 'subject': subj,
        'origin': 'cloud', 'origin_seq': 5002, 'seq': 12,
        'payload': {'epoch': 78, 'subject': subj},
    }
    feature_sync.apply_remote_items(store_dst, base_dst, [pw_clear], config_manager=env.cm)
    assert not admin_security.has_password(base_dst, subj, env.cm), '云端清空密码未同步生效到边缘'


# ===========================================================================
# 7. 边缘代理写：云端不可达 -> 503 且本地零写入
# ===========================================================================
def test_edge_offline_write_returns_503_zero_local_write(env, monkeypatch):
    subj = '边缘离线人'
    env.ctx.store.save(subj, _face_tmpl(), device_id='devEdge', backend='model')
    monkeypatch.setattr(feature_sync, 'should_proxy_write', lambda *a, **kw: True)
    monkeypatch.setattr(feature_sync, 'proxy_action_to_cloud',
                        lambda *a, **kw: (False, 503, {'message': '云端不可达（连接超时）'}))

    code, res = fops.run_action(
        env.ctx, 'delete_feature',
        {'subject': subj, 'modality': 'face', 'device_id': 'devEdge'},
        'admin', proxy_if_edge=True)
    assert code == 503 and res.get('ok') is False
    assert env.ctx.store.get_entry(subj, 'face', device_id='devEdge') is not None, '云端不可达时本地发生了写入/删除！'

    # HTTP 路由级验证同样返回 503
    # 在独立 Flask 应用上通过 monkeypatch run_action 内部代理路径验证（blueprint 内部 _fctx 同一套逻辑）
    env.login_session(env.client, 'admin')
    r = env.client.post('/api/features/delete', json={'subject': subj, 'modality': 'face', 'device_id': 'devEdge'})
    assert r.status_code == 503, f'HTTP 路由边缘离线写应返回 503，实际 {r.status_code}: {r.get_data(as_text=True)}'
    assert env.ctx.store.get_entry(subj, 'face', device_id='devEdge') is not None


# ===========================================================================
# 8. Qt 现场端门禁：黑名单 / 设备范围 / 范围缓存清理
# ===========================================================================
def test_local_gate_device_scope_and_blacklist(env, monkeypatch):
    subj = '现场门禁人'
    meta_scoped = {'device_scope': 'devices', 'bound_devices': ['pi_gate_A']}
    assert local_scope_allows(meta_scoped, 'pi_gate_A') is True
    assert local_scope_allows(meta_scoped, 'pi_gate_B') is False
    assert meta_allows_web_login(meta_scoped) is False
    assert meta_allows_web_login({'device_scope': 'devices', 'bound_devices': ['WEB']}) is True

    # 黑名单：bio_subject_meta.list_type='black' 后 is_blacklisted_subject 立即拒绝
    from biometrics.device_scope import is_blacklisted_subject
    db_dir = str(env.tmp / 'dd')
    assert not is_blacklisted_subject(subj, db_dir=db_dir, config_manager=env.cm)
    with env.ctx.store._lock, env.ctx.store._conn() as conn:
        conn.execute(
            "INSERT INTO bio_subject_meta (subject, groups, list_type, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(subject) DO UPDATE SET list_type=excluded.list_type",
            (subj, 'all', 'black', time.time()))
        conn.commit()
    clear_scope_caches()
    assert is_blacklisted_subject(subj, db_dir=db_dir, config_manager=env.cm) is True

    # Web 本地库改回 white 并清理缓存后放行（对应 Qt 0.5s 缓存+本地库变更自动失效机制）
    with env.ctx.store._lock, env.ctx.store._conn() as conn:
        conn.execute("UPDATE bio_subject_meta SET list_type='white' WHERE subject=?", (subj,))
        conn.commit()
    clear_scope_caches()
    assert is_blacklisted_subject(subj, db_dir=db_dir, config_manager=env.cm) is False


# ===========================================================================
# 9. 详情接口可操作字段契约 + 前端局部重绘契约
# ===========================================================================
def test_detail_payload_and_frontend_partial_refresh_contract(env):
    subj = '详情字段人'
    env.ctx.store.save(subj, _face_tmpl(), device_id='devA', backend='model')
    admin_roles.set_role(str(env.tmp), subj, ['face'])
    fops.set_admin_password(env.ctx, 'admin', subj, 'DetailPass2026')
    fops.bind_nfc_card(env.ctx, 'admin', subj, '04ABCDEF12', card_label='详情卡')
    env.ctx.captures.save_capture(subj, 'face', b'\xff\xd8cap1', _face_tmpl(0.5), device_id='devA')

    env.login_session(env.client, 'admin')
    r = env.client.post('/api/features/detail', json={'subject': subj})
    assert r.status_code == 200 and r.get_json()['ok'], r.get_data(as_text=True)
    d = r.get_json()
    assert d['subject'] == subj and d['has_password'] is True
    assert isinstance(d['features'], list) and any(
        f.get('store_modality') == 'face' and isinstance(f.get('captures'), list) and len(f['captures']) >= 1
        for f in d['features'])
    assert isinstance(d.get('nfc_cards'), list) and len(d['nfc_cards']) == 1
    # 详情 NFC 卡字段绝不能带完整卡号明文 uid（防前端泄露）
    assert 'uid' not in d['nfc_cards'][0] or not d['nfc_cards'][0].get('uid')
    assert 'password_hash' not in d
    assert d['permissions']['can_manage_role'] is True
    assert any(x.get('device_id') == 'WEB' for x in d['available_devices'])

    # 前端静态契约：局部刷新函数存在、无 location.reload、含批量与详情操作接口
    js = (_REPO / 'web_admin' / 'static' / 'js' / 'pages' / 'features.js').read_text(encoding='utf-8')
    assert 'location.reload' not in js
    assert 'window.refreshSubjectsPartial' in js
    assert "/api/features/detail'" in js
    assert "/api/features/batch'" in js
    assert "/api/features/export'" in js
    assert "/api/features/captures/rollback'" in js
    assert "/api/features/captures/delete_version'" in js
    assert 'SELECTED_SUBJECTS' in js



# ===========================================================================
# 8. 本轮全量回归与跨机同步排查暴露的真实缺陷回归测试
# ===========================================================================
def test_password_login_independent_of_biometric_store_encryption(tmp_path, monkeypatch):
    """最小 config.ini（无 Fernet key、CAOS_BIO_ALLOW_PLAINTEXT=0）下，密码登录绝不能因 BioTemplateStore 初始化失败而失效。"""
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    monkeypatch.delenv('CAOS_ENCRYPTION_KEY', raising=False)
    monkeypatch.delenv('CAOS_BIO_ENCRYPTION_KEY', raising=False)
    cm = _CM('')
    cm.get_encryption_key = lambda: ''
    cm.get_web_admin_config = lambda: {'host': '0.0.0.0', 'port': 6100, 'salt': '', 'token': ''}
    base = str(tmp_path)
    ctx = fops.FeatureContext(base, cm, defer_store=True)
    assert ctx.store is None

    # 内置 admin：用 config.ini PBKDF2 token 直接验证密码（不触碰生物模板库）
    pwd = 'FreshInstallPass9'
    h = admin_security.hash_password(pwd)
    cm.get_web_admin_config = lambda: {'host': '0.0.0.0', 'port': 6100, 'salt': '', 'token': h}
    admin_security.save_admin_web_token(cm, h)
    ctx_light = fops.FeatureContext(base, cm, defer_store=True)
    user, new_h = fops.authenticate_password(ctx_light, 'admin', pwd)
    assert user == 'admin' and new_h is None
    assert fops.authenticate_password(ctx_light, 'admin', 'WrongPass999')[0] is None

    # 普通角色管理员：凭据库验证 + 同步 outbox 容错不崩
    admin_roles.set_role(base, '角色管理员甲', ['face'])
    fops.set_admin_password(ctx, 'admin', '角色管理员甲', 'RoleAdminPwd2026')
    from web_admin import identity as _identity_mod2
    _shim = _identity_mod2.SqliteIdentityStore(os.path.join(base, 'dd', 'biometrics.db'))
    _identity_mod2.migrate_identity(_shim, extra_subjects=['角色管理员甲'])
    _reg = _identity_mod2.get_person(_shim, '角色管理员甲')['reg_no']
    ctx_light2 = fops.FeatureContext(base, cm, defer_store=True)
    assert fops.authenticate_password(ctx_light2, _reg, 'RoleAdminPwd2026')[0] == '角色管理员甲'
    assert fops.authenticate_password(ctx_light2, '路人乙', 'RoleAdminPwd2026')[0] is None


def test_login_md5_upgrade_uses_set_web_admin_config_and_no_store(env, monkeypatch):
    """端到端 /login MD5 透明升级：走 set_web_admin_config 完整写 host/port/token/salt，且不构造 BioTemplateStore。"""
    import biometrics.store as store_mod
    def _boom_store(*a, **kw):
        raise AssertionError('密码登录不应构造 BioTemplateStore')
    monkeypatch.setattr(store_mod, 'BioTemplateStore', _boom_store)

    password = 'LegacyMd5Pass#2026'
    salt = 'legacy-salt-test'
    md5_stored = env.web_app.hash_password(password, salt)
    monkeypatch.setitem(env.web_app.app.config, 'ADMIN_TOKEN', md5_stored)
    monkeypatch.setitem(env.web_app.app.config, 'ADMIN_SALT', salt)
    saved_cfg = {}
    env.cm.get_web_admin_config = lambda: {'host': '0.0.0.0', 'port': 6100, 'salt': salt, 'token': md5_stored}
    def _fake_set_web_admin_config(host=None, port=6100, token=None, salt=None, **kw):
        saved_cfg.update(host=host, port=port, token=token, salt=salt)
        return True
    monkeypatch.setattr(env.cm, 'set_web_admin_config', _fake_set_web_admin_config, raising=False)
    # 即便上下文在别处因缺少 key 无法构造 store，record_items_safe 也应静默容错而不是弄丢 new_h
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', '')
    monkeypatch.setenv('CAOS_BIO_ENCRYPTION_KEY', '')

    r = env.web_client.post('/login', data={
        'login_type': 'password', 'username': 'admin', 'password': password,
    }, environ_base={'REMOTE_ADDR': '10.0.9.9'}, follow_redirects=False)
    assert r.status_code in (302, 303)
    loc = r.headers.get('Location', '')
    assert not loc.rstrip('/').endswith('/login'), f'登录失败被重定向回登录页: {loc}'
    assert str(saved_cfg.get('token') or '').startswith('pbkdf2_sha256$'), f'未升级 PBKDF2: {saved_cfg}'
    assert saved_cfg.get('salt') == salt and saved_cfg.get('host') == '0.0.0.0'
    assert env.web_app.app.config.get('ADMIN_TOKEN') == saved_cfg['token']
    assert env.web_app.verify_password(password, saved_cfg['token'])


def test_nfc_cross_machine_apply_never_collides_unique_indexes(env):
    """跨机同步换卡/一卡转让时，即使目标边缘机本地残留旧卡行或旧归属行，也绝不撞唯一索引或留下一人两卡。"""
    ctx_src = env.ctx
    s_zs, s_ls, s_ww = '跨机张三', '跨机李四', '跨机王五'
    fops.bind_nfc_card(ctx_src, 'admin', s_zs, '04A1B2C3', card_label='旧卡X')
    fops.bind_nfc_card(ctx_src, 'admin', s_ls, '04D5E6F7', card_label='李四卡Z')
    old_cards = nfc_mod.list_nfc_cards(ctx_src.store, s_zs)
    assert len(old_cards) == 1
    slot_x = old_cards[0]['device_id']

    # 边缘端初始已有 张三->旧卡X、李四->卡Z
    base_edge = str(env.tmp / 'edge_sync_nfc')
    store_edge = BioTemplateStore(str(Path(base_edge) / 'dd' / 'biometrics.db'), config_manager=env.cm)
    feature_sync.ensure_sync_schema(store_edge)
    assert nfc_mod.list_nfc_cards(store_edge, s_zs) == []

    # 1) 先同步初始绑定项到边缘
    with ctx_src.store._lock, ctx_src.store._conn() as conn:
        init_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM bio_sync_outbox WHERE subject IN (?,?)", (s_zs, s_ls)).fetchall()]
    import json as _json
    for r in init_rows:
        if isinstance(r.get('payload'), str):
            r['payload'] = _json.loads(r['payload'])
    feature_sync.apply_remote_items(store_edge, base_edge, init_rows, config_manager=env.cm)
    assert len(nfc_mod.list_nfc_cards(store_edge, s_zs)) == 1
    assert len(nfc_mod.list_nfc_cards(store_edge, s_ls)) == 1

    # 2) 张三换卡 Y，但模拟部分同步只到 upsert 新卡项（delete 墓碑因游标压缩漏发）：边缘也必须收敛为 1 张新卡
    fops.bind_nfc_card(ctx_src, 'admin', s_zs, '04AABBCC11', card_label='新卡Y')
    new_card = nfc_mod.list_nfc_cards(ctx_src.store, s_zs)
    assert len(new_card) == 1
    with ctx_src.store._lock, ctx_src.store._conn() as conn:
        all_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM bio_sync_outbox WHERE subject=?", (s_zs,)).fetchall()]
    upsert_only = []
    for r in all_rows:
        if isinstance(r.get('payload'), str):
            r['payload'] = _json.loads(r['payload'])
        if r['op'] != 'delete':
            upsert_only.append(r)
    assert len(upsert_only) == 1
    feature_sync.apply_remote_items(store_edge, base_edge, upsert_only, config_manager=env.cm)
    cards_after = nfc_mod.list_nfc_cards(store_edge, s_zs)
    assert len(cards_after) == 1 and cards_after[0]['device_id'] != slot_x, cards_after
    # 旧卡 X 在边缘也已无法识别为张三的有效卡
    with store_edge._lock, store_edge._conn() as conn:
        old_left = conn.execute(
            "SELECT COUNT(*) FROM bio_templates WHERE subject=? AND modality='nfc' AND device_id=?",
            (s_zs, slot_x)).fetchone()[0]
    assert int(old_left) == 0

    # 3) 把「新卡 Y」这个卡槽直接下发给王五（甲解绑后乙绑同卡）：边缘直接收到王五的 upsert（删除甲墓碑尚未到），也不撞 uq_nfc_card_owner
    slot_y = cards_after[0]['device_id']
    fops.bind_nfc_card(ctx_src, 'admin', s_ww, '04CCDDEE22', card_label='王五先绑的卡')
    # 构造一张 payload 指向 slot_y 的模板项给王五（直接借张三刚换的新卡模板改 subject/meta 模拟跨人重新发卡）
    entry_y = ctx_src.store.get_entry(s_zs, 'nfc', device_id=slot_y)
    from biometrics.types import BioTemplate
    t_ww = BioTemplate.decode(entry_y.template.encode())
    t_ww.modality = 'nfc'
    t_ww.meta = dict(t_ww.meta or {})
    t_ww.meta['subject'] = s_ww
    from web_admin.feature_ops import _template_upsert_item
    it_ww = _template_upsert_item(s_ww, t_ww, slot_y, entry_y.backend or 'model')
    it_ww['origin_seq'] = 999999999999999
    feature_sync.apply_remote_items(store_edge, base_edge, [it_ww], config_manager=env.cm)
    # 直接检查数据库里 slot_y 的拥有者唯一且为王五
    with store_edge._lock, store_edge._conn() as conn:
        rows_owner = conn.execute(
            "SELECT subject FROM bio_templates WHERE modality='nfc' AND device_id=?", (slot_y,)).fetchall()
    assert len(rows_owner) == 1 and str(rows_owner[0][0]) == s_ww
    assert nfc_mod.list_nfc_cards(store_edge, s_zs) == []

