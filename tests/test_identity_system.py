import sqlite3

import pytest

from web_admin import identity, feature_sync


def _store(tmp_path):
    return identity.SqliteIdentityStore(str(tmp_path / 'biometrics.db'))


def test_migrate_assigns_unique_ids_and_default_reg_no_mode(tmp_path):
    store = _store(tmp_path)
    with store._lock, store._conn() as conn:
        identity._ensure_schema_conn(conn)
        conn.execute("INSERT INTO bio_templates (subject, modality, device_id, backend, template, meta) VALUES ('杨海琦','face','d','model',x'00','{}')") if False else None
    # 纯身份表也能迁移（无模板行时由 extra_subjects 提供）
    identity.migrate_identity(store, extra_subjects=['杨海琦', '张三'])
    p1 = identity.get_person(store, '杨海琦')
    p2 = identity.get_person(store, '张三')
    assert p1['reg_no'].startswith('REG-') and len(p1['reg_no']) == 13
    assert p1['login_account'].startswith('U') and len(p1['login_account']) == 9
    assert p1['reg_no'] != p2['reg_no']
    assert p1['login_account'] != p2['login_account']
    assert identity.get_login_mode(store) == 'reg_no'
    # 重复迁移幂等
    identity.migrate_identity(store, extra_subjects=['杨海琦'])
    assert identity.get_person(store, '杨海琦') == p1


def test_duplicate_display_names_are_independent(tmp_path):
    store = _store(tmp_path)
    a = identity.create_person(store, '张三')
    b = identity.create_person(store, '张三')
    assert a['subject'] == a['reg_no']
    assert b['subject'] == b['reg_no']
    assert a['reg_no'] != b['reg_no'] and a['login_account'] != b['login_account']
    with pytest.raises(identity.AmbiguousIdentityError):
        identity.resolve_ref(store, '张三')
    assert identity.resolve_ref(store, a['reg_no']) == a['subject']
    assert identity.resolve_ref(store, b['login_account']) == b['subject']


def test_global_login_mode_only_one_identifier_active(tmp_path):
    store = _store(tmp_path)
    p = identity.create_person(store, '李四')
    assert identity.get_login_mode(store) == 'reg_no'
    assert identity.resolve_login_identifier(store, p['reg_no']) == p['subject']
    assert identity.resolve_login_identifier(store, p['login_account']) == ''
    assert identity.resolve_login_identifier(store, '李四') == ''
    identity.set_login_mode(store, 'account')
    assert identity.resolve_login_identifier(store, p['login_account']) == p['subject']
    assert identity.resolve_login_identifier(store, p['reg_no']) == ''
    with pytest.raises(identity.IdentityError):
        identity.set_login_mode(store, 'both')


def test_update_login_account_validation_and_uniqueness(tmp_path):
    store = _store(tmp_path)
    p = identity.create_person(store, '王五')
    q = identity.create_person(store, '王五')
    updated = identity.update_login_account(store, p['subject'], 'Abcd1234')
    assert updated['login_account'] == 'ABCD1234'
    identity.set_login_mode(store, 'account')
    assert identity.resolve_login_identifier(store, 'abcd1234') == p['subject']
    with pytest.raises(identity.IdentityError):
        identity.update_login_account(store, q['subject'], 'ABCD1234')
    with pytest.raises(identity.IdentityError):
        identity.update_login_account(store, q['subject'], '12345678')
    with pytest.raises(identity.IdentityError):
        identity.update_login_account(store, q['subject'], 'admin')


def test_subject_meta_sync_persists_identity_and_mode(tmp_path):
    store = _store(tmp_path)
    p = identity.create_person(store, '赵六')
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    identity._ensure_schema_conn(conn)
    feature_sync._apply_subject_meta_in_conn(conn, {
        'op': 'set', 'subject': p['subject'],
        'payload': {'subject': p['subject'], 'groups': 'attendance', 'list_type': 'white',
                    **identity.subject_meta_fields(store, p['subject'])},
    })
    identity.set_login_mode(store, 'account')
    feature_sync._apply_subject_meta_in_conn(conn, {
        'op': 'set', 'subject': identity.MODE_SUBJECT,
        'payload': identity.mode_meta_fields(store),
    })
    row = conn.execute('SELECT groups, reg_no, display_name, login_account FROM bio_subject_meta WHERE subject=?',
                       (p['subject'],)).fetchone()
    assert row['groups'] == 'attendance'
    assert row['reg_no'] == p['reg_no']
    assert row['display_name'] == '赵六'
    assert row['login_account'] == p['login_account']
    mode = conn.execute('SELECT login_mode FROM bio_subject_meta WHERE subject=?',
                        (identity.MODE_SUBJECT,)).fetchone()
    assert mode['login_mode'] == 'account'
    # 普通 subject_meta 更新不清空已有身份字段
    feature_sync._apply_subject_meta_in_conn(conn, {
        'op': 'set', 'subject': p['subject'],
        'payload': {'subject': p['subject'], 'groups': 'all', 'list_type': 'white'},
    })
    row2 = conn.execute('SELECT reg_no, display_name, login_account FROM bio_subject_meta WHERE subject=?',
                        (p['subject'],)).fetchone()
    assert tuple(row2) == (p['reg_no'], '赵六', p['login_account'])
