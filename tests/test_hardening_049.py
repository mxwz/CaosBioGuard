import json
import os
import sqlite3

from web_admin import admin_roles, admin_security, feature_ops


def _make_base(tmp_path):
    base = tmp_path / 'base'
    (base / 'sideUI' / 'dd').mkdir(parents=True)
    conn = sqlite3.connect(base / 'sideUI' / 'dd' / 'records.db')
    conn.execute('CREATE TABLE faces (user_name TEXT, device_id TEXT, metadata TEXT)')
    conn.execute('INSERT INTO faces VALUES (?,?,?)', (
        '杨海琦', 'caos-terminal-01',
        json.dumps({'source': 'edge_backfill', 'is_admin': True}, ensure_ascii=False)))
    conn.commit()
    conn.close()
    return str(base)


def test_legacy_admin_face_session_not_revoked(tmp_path):
    base = _make_base(tmp_path)
    role = admin_roles.get_role_or_legacy(base, '杨海琦')
    assert role and role['login_modalities'] == ['face']
    sess = {'logged_in': True, 'user': '杨海琦', 'login_type': 'face',
            'auth_epoch': admin_security.get_auth_epoch(base, '杨海琦')}
    assert admin_security.session_matches_subject(base, sess) == (True, '')


def test_legacy_admin_delete_signature_keeps_face_login(tmp_path, monkeypatch):
    base = _make_base(tmp_path)
    store = type('Store', (), {'base_dir': base})()
    ctx = type('Ctx', (), {'base_dir': base, 'store': store})()
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE bio_templates (id INTEGER PRIMARY KEY, subject TEXT, modality TEXT, device_id TEXT, backend TEXT, template BLOB, meta TEXT)')
    conn.execute("INSERT INTO bio_templates (subject,modality,device_id,backend,meta) VALUES ('杨海琦','face','PI5-KIOSK-01','model','{}')")
    conn.execute("INSERT INTO bio_templates (subject,modality,device_id,backend,meta) VALUES ('杨海琦','signature','caos-terminal-01','model','{}')")
    monkeypatch.setattr(feature_ops, 'is_admin_subject', lambda c, s: True)
    monkeypatch.setattr(feature_ops, '_has_usable_password', lambda c, s: False)
    assert feature_ops._current_login_keys(ctx, '杨海琦') == ['face']
    # 删除签名后人脸仍在：允许，不应再报“至少保留一种”
    items = []
    feature_ops._check_keep_login_and_collect_role_update(
        ctx, conn, '杨海琦', {'modality': 'signature'}, items)
    assert items == []
    # 删除唯一种启用的登录钥匙「人脸」仍被拒绝
    import pytest
    with pytest.raises(feature_ops.OpError):
        feature_ops._check_keep_login_and_collect_role_update(
            ctx, conn, '杨海琦', {'modality': 'face'}, [])
