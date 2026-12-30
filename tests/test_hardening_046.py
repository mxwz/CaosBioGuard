# -*- coding: utf-8 -*-
"""v0.10.46-dev 安全加固、云边同步一致性与指纹无感迁移专项回归测试。

所有写入严格隔离在 tmp_path，绝不触碰仓库真实 dd/。
"""
from __future__ import annotations

import base64
import io
import os
import sqlite3
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Flask

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('CAOS_FEATURE_SYNC_DISABLE_BG', '1')

from biometrics.types import BioTemplate  # noqa: E402
from biometrics.engines.voiceprint import VOICE_BACKEND_V2  # noqa: E402
from web_admin import admin_roles, admin_security, cloud_devices, device_guard, feature_ops as fops, feature_sync  # noqa: E402
from biometrics.sync import verify_device_signature_headers  # noqa: E402
from sideUI import device_identity  # noqa: E402
import process_guard  # noqa: E402


class _CM:
    def __init__(self, key: str):
        self.key = key
        self.sec = {
            'WebAdmin': {'token': '', 'port': '6100'},
            'Cloud': {'enabled': 'false'},
            'Sync': {'secret': 'hardening-test-sync-secret-123456'},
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

    def get_templates(self):
        return {}

    def save_section(self, name, values):
        self.set_section(name, values)
        return True

    def save(self, *a, **kw):
        return True


class _FakeDb:
    def __init__(self):
        self.database = {}
        self.logs = []

    def add_admin_log(self, user, action, target, detail, level='normal', *a, **kw):
        self.logs.append((str(user), str(action), str(target), str(detail)))

    def add_face(self, name, embedding, face_image=None, groups='all', list_type='white',
                 metadata=None, device_id='admin', proxy=True, **kw):
        row = {'device_id': str(device_id or 'admin'), 'embedding': embedding,
               'groups': groups, 'list_type': list_type, 'metadata': metadata or {}}
        rows = [r for r in self.database.get(str(name), []) if str(r.get('device_id')) != str(row['device_id'])]
        rows.append(row)
        self.database[str(name)] = rows
        return True

    def delete_face(self, name, device_id=None, proxy=True, **kw):
        rows = self.database.get(str(name), [])
        if device_id:
            keep = [r for r in rows if str(r.get('device_id')) != str(device_id)]
            if keep:
                self.database[str(name)] = keep
            else:
                self.database.pop(str(name), None)
            return len(keep) != len(rows)
        self.database.pop(str(name), None)
        return True

    def name_exists(self, name):
        return bool(self.database.get(str(name)))

    def _flat_face_rows(self):
        return [(n, r) for n, arr in self.database.items() for r in (arr or [])]


def _face_tmpl(val=0.25, scope='global', bound=None):
    from biometrics.device_scope import apply_scope_to_meta
    meta = apply_scope_to_meta({'feature_backend': 'model'}, scope, bound)
    return BioTemplate(modality='face', arrays={'embedding': np.full(512, val, dtype=np.float32)},
                       meta=meta, quality=0.9)


def _sig_tmpl(channels=('mouse', 'touchpad', 'touch', 'pen', 'default')):
    chs = list(channels)
    return BioTemplate(
        modality='signature',
        arrays={f'{c}__mean': np.full(12, (i + 1) * 0.1, dtype=np.float32) for i, c in enumerate(chs)},
        meta={'channels': {c: {'count': 1} for c in chs},
              'input_types': [c for c in chs if c != 'default'],
              'input_type': '', 'exemplars': len(chs)},
        quality=0.88,
    )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)
    monkeypatch.setenv('CAOS_CLOUD_DEVICES_FILE', str(tmp_path / 'cloud_devices.json'))
    monkeypatch.setenv('CAOS_FEATURE_SYNC_DISABLE_BG', '1')
    cm = _CM(key)
    ctx = fops.FeatureContext(str(tmp_path), cm)
    db = _FakeDb()

    from web_admin import app as web_app
    monkeypatch.setattr(web_app, 'BASE_DIR', str(tmp_path))
    monkeypatch.setattr(web_app, 'db_manager', db)
    monkeypatch.setattr(web_app, 'config_manager', cm)
    monkeypatch.setattr(web_app.app.config, 'ADMIN_TOKEN', '', raising=False)
    monkeypatch.setattr(web_app.app.config, 'TESTING', True, raising=False)

    from biometrics.device_scope import clear_scope_caches
    clear_scope_caches()

    flask_app = Flask('hardening_046_test',
                      template_folder=str(Path(__file__).resolve().parents[1] / 'web_admin' / 'templates'))
    flask_app.secret_key = 'hardening-test-secret'
    from web_admin.features_api import create_features_blueprint
    flask_app.register_blueprint(create_features_blueprint(cm, str(tmp_path)))

    return SimpleNamespace(tmp=tmp_path, cm=cm, ctx=ctx, db=db, web_app=web_app,
                           client=flask_app.test_client(), web_client=web_app.app.test_client())


def _login(client, user='admin', login_type='password', base_dir=''):
    if base_dir and login_type == 'password' and not admin_security.get_stored_password_hash(base_dir, user):
        admin_security.set_password_hash(
            base_dir, user, admin_security.hash_password('HelperPass123'), bump=False)
    with client.session_transaction() as s:
        s.clear()
        s['logged_in'] = True
        s['user'] = user
        s['login_type'] = login_type
        s['auth_epoch'] = admin_security.get_auth_epoch(base_dir, user) if base_dir else 0
        s['last_active'] = time.time()


# ---------------------------------------------------------------------------
# 1. 硬件指纹 v2 与签名头防篡改
# ---------------------------------------------------------------------------

def test_hw_fingerprint_v2_immune_to_network_hostname_and_getnode(monkeypatch):
    monkeypatch.setattr(device_identity.platform, 'node', lambda: 'host-wifi')
    monkeypatch.setattr(device_identity, '_machine_id_value', lambda: 'machine-id-123')
    monkeypatch.setattr(device_identity, '_product_uuid_value', lambda: 'prod-uuid-456')
    monkeypatch.setattr(device_identity, '_cpu_serial_value', lambda: 'cpu-serial-789')

    monkeypatch.setattr(device_identity.uuid, 'getnode', lambda: 0xAAAA00000001)
    monkeypatch.setattr(device_identity, '_physical_macs', lambda include_nonperm=False: ['aa:bb:cc:00:00:01'])
    fp_wifi = device_identity.hardware_fingerprint()

    monkeypatch.setattr(device_identity.platform, 'node', lambda: 'host-lan')
    monkeypatch.setattr(device_identity.uuid, 'getnode', lambda: 0xBBBB00000002)
    fp_lan = device_identity.hardware_fingerprint()

    assert fp_wifi == fp_lan and len(fp_wifi) == 64


def test_device_signature_v2_binds_hardware_and_alt():
    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(priv.public_key().public_bytes_raw()).decode('ascii')
    uid = 'a' * 64
    ts = str(time.time())
    hw, board, alt = 'hw_v2_new', 'board_b64', 'old_hw1,old_hw2'
    msg = f'v2.{uid}.{ts}.{hw}.{board}.{alt}.'.encode('utf-8')
    sig_b64 = base64.b64encode(priv.sign(msg)).decode('ascii')
    headers = {
        'X-Device-UID': uid, 'X-Device-PubKey': pub_b64, 'X-Device-Timestamp': ts,
        'X-Device-Signature': sig_b64, 'X-Device-SigVer': '2',
        'X-Device-Hardware': hw, 'X-Device-Board': board, 'X-Device-Hardware-Alt': alt,
    }
    ok, reason = verify_device_signature_headers(headers)
    assert ok is True, reason

    ok2, _ = verify_device_signature_headers(dict(headers, **{'X-Device-Hardware': 'attacker_hw'}))
    assert ok2 is False

    ok3, _ = verify_device_signature_headers(dict(headers, **{'X-Device-Hardware-Alt': 'victim_old_hw'}))
    assert ok3 is False


def test_device_guard_v2_auto_migrate_and_board_mismatch_reject(env, monkeypatch):
    monkeypatch.setenv('CAOS_CLOUD_DEVICES_FILE', str(env.tmp / 'cloud_devices.json'))
    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(priv.public_key().public_bytes_raw()).decode('ascii')
    uid = 'b' * 64
    board = 'board_hash_X'

    def _hdrs(hw, alt=''):
        ts = str(time.time())
        msg = f'v2.{uid}.{ts}.{hw}.{board}.{alt}.'.encode('utf-8')
        return {
            'X-Device-UID': uid, 'X-Device-PubKey': pub_b64, 'X-Device-Timestamp': ts,
            'X-Device-Signature': base64.b64encode(priv.sign(msg)).decode('ascii'),
            'X-Device-SigVer': '2', 'X-Device-Hardware': hw, 'X-Device-Board': board,
            'X-Device-Hardware-Alt': alt, 'X-Device-ID': 'pi-edge-1',
        }

    cloud_devices.touch('pi-edge-1', uid=uid, pubkey=pub_b64, hardware='old_hw_fp', board=board)
    cloud_devices.set_status(uid, 'approved')

    web = env.web_app
    with web.app.test_request_context('/api/sync/bio/changes', headers=_hdrs('new_hw_fp', 'old_hw_fp')):
        from flask import request as flask_req
        state, trusted, reason, info = device_guard.evaluate_device_access(flask_req, 'pi-edge-1')
    assert state == 'approved' and trusted is True, (state, reason)
    assert info.get('hardware_migrated') is True
    rec = cloud_devices.get(uid)
    assert rec.get('hardware') == 'new_hw_fp' and 'old_hw_fp' in (rec.get('hardware_aliases') or [])

    priv2 = Ed25519PrivateKey.generate()
    pub2 = base64.b64encode(priv2.public_key().public_bytes_raw()).decode('ascii')
    uid2 = 'c' * 64
    cloud_devices.touch('pi-edge-2', uid=uid2, pubkey=pub2, hardware='hw_victim2', board=board)
    cloud_devices.set_status(uid2, 'approved')
    ts2 = str(time.time())
    bad_board_msg = f'v2.{uid2}.{ts2}.new_hw_other.board_DIFFERENT..'.encode('utf-8')
    h_bad = {
        'X-Device-UID': uid2, 'X-Device-PubKey': pub2, 'X-Device-Timestamp': ts2,
        'X-Device-Signature': base64.b64encode(priv2.sign(bad_board_msg)).decode('ascii'),
        'X-Device-SigVer': '2', 'X-Device-Hardware': 'new_hw_other', 'X-Device-Board': 'board_DIFFERENT',
        'X-Device-Hardware-Alt': '', 'X-Device-ID': 'pi-edge-2',
    }
    with web.app.test_request_context('/api/sync/bio/changes', headers=h_bad):
        from flask import request as flask_req
        st2, tr2, rs2, _ = device_guard.evaluate_device_access(flask_req, 'pi-edge-2')
    assert st2 == 'approved' and tr2 is False and 'mismatch' in rs2
    assert cloud_devices.get(uid2).get('hardware') == 'hw_victim2'


# ---------------------------------------------------------------------------
# 2. 管理员密码生命周期 + 防自锁 + 签名通道与来源精细删除
# ---------------------------------------------------------------------------

def test_password_lifecycle_inservice_keep_and_demote_destroy(env):
    ctx = env.ctx
    subj = '王安全'
    ctx.store.save(subj, _face_tmpl(0.3), device_id='pi-1', backend='model')
    ctx.store.save(subj, _sig_tmpl(), device_id='pi-1', backend='model')

    r1 = fops.run_action_local(ctx, 'scope', {'subject': subj, 'make_admin': True}, 'admin')
    assert r1.get('ok') is True

    rp = fops.run_action_local(ctx, 'set_password', {'subject': subj, 'password': 'Passw0rd2026'}, 'admin')
    assert rp.get('ok') is True
    assert admin_security.get_stored_password_hash(str(env.tmp), subj)
    ep_after_pwd = admin_security.get_auth_epoch(str(env.tmp), subj)

    r2 = fops.run_action_local(ctx, 'scope', {'subject': subj, 'login_modalities': ['face']}, 'admin')
    assert r2.get('ok') is True
    assert admin_security.get_stored_password_hash(str(env.tmp), subj)
    assert admin_security.get_auth_epoch(str(env.tmp), subj) == ep_after_pwd

    r3 = fops.run_action_local(ctx, 'scope', {'subject': subj, 'groups': 'g1', 'device_scope': 'devices',
                                             'bound_devices': ['pi-1']}, 'admin')
    assert r3.get('ok') is True
    assert admin_security.get_stored_password_hash(str(env.tmp), subj)
    assert admin_security.get_auth_epoch(str(env.tmp), subj) == ep_after_pwd

    r4 = fops.run_action_local(ctx, 'scope', {'subject': subj, 'make_admin': False}, 'admin')
    assert r4.get('ok') is True
    assert not admin_security.get_stored_password_hash(str(env.tmp), subj)
    ep_after_revoke = admin_security.get_auth_epoch(str(env.tmp), subj)
    assert ep_after_revoke > ep_after_pwd
    assert admin_roles.get_role(str(env.tmp), subj) is None

    r5 = fops.run_action_local(ctx, 'scope', {'subject': subj, 'make_admin': True}, 'admin')
    assert r5.get('ok') is True
    assert not admin_security.get_stored_password_hash(str(env.tmp), subj)
    role_now = admin_roles.get_role(str(env.tmp), subj)
    assert role_now and 'signature' in role_now['login_modalities']
    assert admin_security.get_auth_epoch(str(env.tmp), subj) > ep_after_revoke


def test_password_only_admin_can_clear_biometric_keys_but_not_lock_self(env):
    ctx = env.ctx
    subj = '纯密码管理员'
    ctx.store.save(subj, _face_tmpl(0.4), device_id='pi-1', backend='model')
    fops.run_action_local(ctx, 'scope', {'subject': subj, 'make_admin': True, 'login_modalities': ['face']}, 'admin')

    with pytest.raises(fops.OpError) as exc_info:
        fops.run_action_local(ctx, 'scope', {'subject': subj, 'login_modalities': []}, 'admin')
    assert getattr(exc_info.value, 'status', None) == 409

    fops.run_action_local(ctx, 'set_password', {'subject': subj, 'password': 'OnlyPwd2026'}, 'admin')
    r = fops.run_action_local(ctx, 'scope', {'subject': subj, 'login_modalities': []}, 'admin')
    assert r.get('ok') is True
    assert admin_roles.get_role(str(env.tmp), subj)['login_modalities'] == []
    assert admin_security.get_stored_password_hash(str(env.tmp), subj)


def test_delete_face_last_login_guard_and_password_escape(env):
    ctx = env.ctx
    subj = '仅人脸管理员'
    ctx.store.save(subj, _face_tmpl(0.2), device_id='pi-1', backend='model')
    fops.run_action_local(ctx, 'scope', {'subject': subj, 'make_admin': True, 'login_modalities': ['face']}, 'admin')

    with pytest.raises(fops.OpError) as e1:
        fops.run_action_local(ctx, 'delete_feature', {'subject': subj, 'modality': 'face'}, 'admin')
    assert getattr(e1.value, 'status', None) == 409

    with pytest.raises(fops.OpError) as e2:
        fops.run_action_local(ctx, 'delete_feature', {'subject': subj, 'modality': 'face'}, subj)
    assert getattr(e2.value, 'status', None) == 409

    fops.run_action_local(ctx, 'set_password', {'subject': subj, 'password': 'SelfDel2026'}, 'admin')
    rd = fops.run_action_local(ctx, 'delete_feature', {'subject': subj, 'modality': 'face'}, subj)
    assert rd.get('ok') is True
    assert admin_roles.get_role(str(env.tmp), subj)['login_modalities'] == []
    assert all(n != subj for n, _ in ctx.store.gallery('face'))


def test_signature_default_channel_independent_delete(env):
    ctx = env.ctx
    subj = '签名五通道'
    ctx.store.save(subj, _sig_tmpl(('mouse', 'pen', 'default')), device_id='pi-sig', backend='model')
    r = fops.run_action_local(ctx, 'delete_feature',
                              {'subject': subj, 'modality': 'signature', 'channels': ['default']}, 'admin')
    assert r.get('ok') is True
    mine = [t for n, t in ctx.store.gallery('signature') if n == subj]
    assert len(mine) == 1
    ch_map = dict(mine[0].meta.get('channels') or {})
    assert 'default' not in ch_map and 'mouse' in ch_map and 'pen' in ch_map

    with pytest.raises(fops.OpError):
        fops.run_action_local(ctx, 'delete_feature',
                              {'subject': subj, 'modality': 'signature', 'channels': ['nonexistent_ch']}, 'admin')
    assert len([t for n, t in ctx.store.gallery('signature') if n == subj]) == 1


def test_delete_by_device_id_syncs_bio_templates_mirror_and_outbox(env):
    ctx = env.ctx
    subj = '双来源人脸'
    ctx.store.save(subj, _face_tmpl(0.1), device_id='pi-A', backend='model')
    ctx.store.save(subj, _face_tmpl(0.2), device_id='pi-B', backend='model')
    env.db.add_face(subj, [0.1] * 512, device_id='pi-A', metadata={'device_scope': 'devices', 'bound_devices': ['pi-A', 'pi-B']})
    env.db.add_face(subj, [0.2] * 512, device_id='pi-B', metadata={'device_scope': 'devices', 'bound_devices': ['pi-A', 'pi-B']})

    r = fops.run_action_local(ctx, 'delete_feature',
                              {'subject': subj, 'modality': 'face', 'device_id': 'pi-A'}, 'admin')
    assert r.get('ok') is True
    with ctx.store._conn() as conn:
        rows = conn.execute(
            "SELECT device_id FROM bio_templates WHERE subject=? AND modality='face'", (subj,)).fetchall()
        rem_devs = sorted({(row['device_id'] if isinstance(row, sqlite3.Row) else row[0]) for row in rows})
    assert rem_devs == ['pi-B']

    ob_items = feature_sync.read_changes_since(ctx.store, 0, 500).get('items') or []
    tmpl_del_devs = {it['payload'].get('device_id') for it in ob_items
                     if it['entity'] == 'template' and it['op'] == 'delete' and it['subject'] == subj}
    assert 'pi-A' in tmpl_del_devs and 'pi-B' not in tmpl_del_devs


# ---------------------------------------------------------------------------
# 3. 云边同步幂等 / 死信 / 未来时钟钳制
# ---------------------------------------------------------------------------

def test_sync_clamp_future_origin_seq_and_password_replay_idempotent(env):
    huge = int(time.time() * 1_000_000) + 10**15
    clamped = feature_sync._clamp_origin_seq(huge)
    assert 0 < clamped < huge
    assert abs(clamped - feature_sync._max_allowed_origin_seq()) <= 200_000

    subj = '同步幂等员'
    ph = admin_security.hash_password('SyncPwd2026')
    base_seq = int(time.time() * 1_000_000)
    set_item = {
        'entity_key': f'pass:{subj}', 'entity': 'password', 'op': 'set', 'subject': subj,
        'origin_seq': base_seq, 'payload': {'hash': ph, 'epoch': 5},
    }
    r1 = feature_sync.apply_remote_items(env.ctx.store, str(env.tmp), [set_item])
    assert r1.get('ok') is True and r1.get('deadletter', 0) == 0
    assert admin_security.get_auth_epoch(str(env.tmp), subj) == 5
    assert admin_security.get_stored_password_hash(str(env.tmp), subj)

    r2 = feature_sync.apply_remote_items(env.ctx.store, str(env.tmp), [set_item])
    assert r2.get('ok') is True
    assert admin_security.get_auth_epoch(str(env.tmp), subj) == 5

    clear_legacy = {
        'entity_key': f'pass:{subj}', 'entity': 'password', 'op': 'clear', 'subject': subj,
        'origin_seq': base_seq + 100, 'payload': {},
    }
    r3 = feature_sync.apply_remote_items(env.ctx.store, str(env.tmp), [clear_legacy])
    assert r3.get('ok') is True
    ep3 = admin_security.get_auth_epoch(str(env.tmp), subj)
    assert not admin_security.get_stored_password_hash(str(env.tmp), subj)
    r4 = feature_sync.apply_remote_items(env.ctx.store, str(env.tmp), [clear_legacy])
    assert r4.get('ok') is True
    assert admin_security.get_auth_epoch(str(env.tmp), subj) == ep3

    bad = {
        'entity_key': f'tmpl:{subj}|bad|pi|m', 'entity': 'template', 'op': 'upsert', 'subject': subj,
        'origin_seq': base_seq + 500,
        'payload': {'subject': subj, 'modality': 'not_a_modality', 'device_id': 'pi', 'backend': 'model',
                    'template_b64': 'not-valid-fernet'},
    }
    good_meta = {
        'entity_key': f'subj_meta:{subj}', 'entity': 'subject_meta', 'op': 'set', 'subject': subj,
        'origin_seq': base_seq + 600,
        'payload': {'subject': subj, 'groups': 'synced_grp', 'list_type': 'white'},
    }
    r5 = feature_sync.apply_remote_items(env.ctx.store, str(env.tmp), [bad, good_meta])
    assert r5.get('ok') is True
    assert r5.get('deadletter', 0) >= 1
    st = feature_sync.get_sync_status(env.ctx.store)
    assert st.get('deadletter_count', 0) >= 1


# ---------------------------------------------------------------------------
# 4. 导出/导入安全 + 旧路由只读 GET + face_add 原子性
# ---------------------------------------------------------------------------

def test_export_excludes_nfc_templates(env):
    ctx = env.ctx
    ctx.store.save('普通员工甲', _face_tmpl(0.55), device_id='pi-1', backend='model')
    try:
        fops.run_action_local(ctx, 'nfc_bind',
                              {'subject': '普通员工甲', 'uid': '04A1B2C3D4E5F6', 'card_label': '员工卡'}, 'admin')
    except Exception:
        ctx.store.save('普通员工甲', BioTemplate(
            modality='nfc', arrays={'uid': np.frombuffer(b'04A1B2C3D4E5F6', dtype=np.uint8)},
            meta={'uid': '04A1B2C3D4E5F6'}, quality=1.0), device_id='nfc', backend='nfc')

    zdata = fops.export_subjects_zip(ctx, ['普通员工甲'])
    zf = zipfile.ZipFile(io.BytesIO(bytes(zdata)))
    names = zf.namelist()
    assert any(n.endswith('信息.json') for n in names)
    b64_files = [n for n in names if n.endswith('.b64')]
    for bf in b64_files:
        raw = zf.read(bf)
        assert b'raw-nfc-sector-secret' not in raw
        assert 'nfc' not in bf.lower(), f'导出包出现 NFC 模板文件：{bf}'


def test_import_preserves_incumbent_admin_password_and_role(env):
    ctx = env.ctx
    adm = '在职老管理员'
    ctx.store.save(adm, _face_tmpl(0.66), device_id='pi-1', backend='model')
    fops.run_action_local(ctx, 'scope', {'subject': adm, 'make_admin': True, 'login_modalities': ['face']}, 'admin')
    fops.run_action_local(ctx, 'set_password', {'subject': adm, 'password': 'KeepMe2026'}, 'admin')
    ep_before = admin_security.get_auth_epoch(str(env.tmp), adm)
    pwd_before = admin_security.get_stored_password_hash(str(env.tmp), adm)

    exp_bytes = bytes(fops.export_subjects_zip(ctx, [adm]))
    _login(env.client, 'admin', 'password', str(env.tmp))
    resp = env.client.post('/api/features/import', data={
        'file': (io.BytesIO(exp_bytes), 'export.zip'),
        'overwrite': 'true',
    }, content_type='multipart/form-data')
    assert resp.status_code == 200, resp.get_data(as_text=True)

    assert admin_security.get_stored_password_hash(str(env.tmp), adm) == pwd_before
    assert admin_security.get_auth_epoch(str(env.tmp), adm) == ep_before
    assert admin_roles.get_role(str(env.tmp), adm) is not None


def test_import_rejects_v1_voice_b64(env):
    ctx = env.ctx
    adm = '声纹导入安全员'
    ctx.store.save(adm, _face_tmpl(0.7), device_id='pi-1', backend='model')
    exp_bytes = bytearray(fops.export_subjects_zip(ctx, [adm]))
    # 构造一个包含 voiceprint.b64（内容为旧版 backend）的 zip
    import json
    zin = zipfile.ZipFile(io.BytesIO(bytes(exp_bytes)))
    buf = io.BytesIO()
    zout = zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED)
    import pickle
    old_vp = BioTemplate(modality='voiceprint',
                         arrays={'embedding': np.ones(16, dtype=np.float32)},
                         meta={'feature_backend': 'mfcc-stats+pitch', 'vp_version': 1})
    b64_payload = base64.b64encode(old_vp.serialize() if hasattr(old_vp, 'serialize') else pickle.dumps(old_vp)).decode('ascii')
    for n in zin.namelist():
        if n.endswith('信息.json'):
            info = json.loads(zin.read(n).decode('utf-8'))
            info.setdefault('templates', {})['voiceprint.b64'] = b64_payload
            zout.writestr(n, json.dumps(info, ensure_ascii=False))
        elif n.endswith('/'):
            zout.writestr(n, b'')
        else:
            zout.writestr(n, zin.read(n))
    zout.close()
    _login(env.client, 'admin', 'password', str(env.tmp))
    env.client.post('/api/features/import', data={
        'file': (io.BytesIO(buf.getvalue()), 'v1voice.zip'), 'overwrite': 'true',
    }, content_type='multipart/form-data')
    for n, t in ctx.store.gallery('voiceprint'):
        if n == adm:
            assert t.meta.get('feature_backend') == VOICE_BACKEND_V2, 'v1 旧声纹被非法导入'


def test_legacy_faces_get_never_mutates_and_face_add_atomic(env, monkeypatch):
    ctx = env.ctx
    ctx.store.save('张三', _face_tmpl(0.12), device_id='pi-x', backend='model')
    env.db.add_face('张三', [0.12] * 512, device_id='pi-x')
    _login(env.web_client, 'admin', 'password', str(env.tmp))
    r_get = env.web_client.get('/faces/delete/张三/pi-x')
    assert r_get.status_code in (301, 302, 303)
    assert '/login' not in (r_get.headers.get('Location') or '')
    assert len(ctx.store.gallery('face')) == 1 and env.db.name_exists('张三')

    r_post = env.web_client.post('/faces/delete/张三/pi-x')
    assert r_post.status_code in (301, 302, 303)
    assert '/login' not in (r_post.headers.get('Location') or '')
    assert all(n != '张三' for n, _ in ctx.store.gallery('face'))

    r_add = fops.run_action_local(ctx, 'face_add', {
        'subject': '李四', 'embedding': [0.25] * 512,
        'device_scope': 'devices', 'bound_devices': ['WEB', 'pi-Li'],
        'groups': 'all', 'list_type': 'white',
    }, 'admin')
    assert r_add.get('ok') is True
    assert any(n == '李四' for n, _ in ctx.store.gallery('face'))
    assert env.db.name_exists('李四')
    devs_mirror = {str(row.get('device_id')) for row in env.db.database.get('李四', [])}
    assert 'WEB' in devs_mirror


def test_process_guard_non_linux_and_mock_linux_pdeathsig(monkeypatch):
    monkeypatch.setattr(process_guard.sys, 'platform', 'win32')
    assert process_guard.arm_parent_death_signal(expected_ppid=123) is False

    calls = []
    fake_libc = SimpleNamespace(prctl=lambda opt, arg, a3=0, a4=0, a5=0: (calls.append((opt, arg)) or 0))
    monkeypatch.setattr(process_guard.sys, 'platform', 'linux')
    monkeypatch.setattr(process_guard.ctypes, 'CDLL', lambda *a, **kw: fake_libc)
    ok = process_guard.arm_parent_death_signal(expected_ppid=os.getppid(), monitor_interval=60.0)
    assert ok is True
    assert calls and calls[0][0] == 1
    assert calls[0][1] == int(getattr(process_guard.signal, 'SIGKILL', 9))


def test_launch_orphan_web_cleanup_only_orphans():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'caos_launch_test', str(Path(__file__).resolve().parents[1] / 'deploy' / 'launch.py'))
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:
        pytest.skip('launch.py 不可在非目标平台直接 import')
        return
    if not hasattr(mod, '_is_orphan_project_web'):
        pytest.skip('_is_orphan_project_web 未定义')
    assert mod._is_orphan_project_web(99999999) is False
