"""NFC 持有物认证因子与边缘端声纹「仅麦克风实采、禁止文件导入」回归测试。

覆盖：
1. 卡号规范化、域分离哈希与明文不落 meta、加密落盘；
2. 一人一卡（新卡生效原子注销本人其余旧卡、失败回滚保原有效卡、SQL 直插兜底）、卡归属唯一、同卡幂等；
3. ``save_capture`` 失败时新卡零残留、旧卡备注快照恢复的原子回滚；
4. MFA 单/多因子（``all`` / ``any``、分步锁存 ``pre_results``）与 PolicyStore 已录入校验；
5. ``sample_from_payload_for_factor`` 拒绝服务端 ``path`` 任意本地文件读取；
6. PN532 串口协议帧金标准向量 / 4 与 7 字节 UID 响应解析 / 坏校验拒绝，以及 PC/SC 读卡 mock；
7. Web NFC API（绑定、列表、解绑、感应读卡、MFA 核验）及未登录 / 非管理员权限边界；
8. 边缘端声纹无麦禁录、提交前硬件二次兜底校验（含防绕过）、录入面板 NFC 支持与解绑；
9. 边缘多因子会话弹窗刷 NFC 卡（含模拟键盘读卡器回车与自动感应回调）自动核验放行；
10. Web 页面严格 CSP（零内联事件、NFC 页签与 DOM id 完整）。
"""

from __future__ import annotations

import hashlib
import inspect
import io
import json
import os
import re
import sys
import threading
import types
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from cryptography.fernet import Fernet
from flask import Flask

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QWidget

from biometrics import BioSample, BioTemplateStore, BiometricService, build_biometric_registry
from biometrics import mfa as mfa_mod
from biometrics import nfc as nfc_mod
from biometrics import nfc_reader
from biometrics.capture_store import CaptureRepository
from biometrics.types import BioTemplate


@pytest.fixture(scope='module')
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _flush_qt_deletes(qapp) -> None:
    """投递 DeferredDelete 事件，立即销毁 deleteLater 的 C++ 控件，避免活到解释器退出阶段。"""
    qapp.processEvents()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)

    class CM:
        def __init__(self):
            self.sec = {}

        def get_web_admin_config(self):
            return {'token': 'nfc-test-token'}

        def get_section(self, name):
            return dict(self.sec.get(name, {}))

        def set_section(self, name, values):
            self.sec.setdefault(name, {}).update(values)

        def set(self, section, k, v):
            self.sec.setdefault(section, {})[k] = str(v)

        def get(self, section, k, default=None):
            return self.sec.get(section, {}).get(k, default)

        def get_bool(self, section, k, default=False):
            return bool(self.sec.get(section, {}).get(k, default))

        def get_encryption_key(self):
            return key

    cm = CM()
    store = BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'), config_manager=cm)
    cap_repo = CaptureRepository(str(tmp_path / 'dd' / 'capture_versions.db'), config_manager=cm)
    registry = build_biometric_registry(config_manager=cm)
    service = BiometricService(registry, store, config_manager=cm)

    app = Flask(__name__)
    app.secret_key = 'test-nfc-secret'
    from web_admin.biometric_api import create_biometric_blueprint
    bp = create_biometric_blueprint(cm, str(tmp_path))
    app.register_blueprint(bp)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = 'admin'
    return {
        'tmp': tmp_path, 'cm': cm, 'store': store, 'cap_repo': cap_repo,
        'service': service, 'registry': registry, 'app': app, 'client': client,
    }


UID_A = '04A31234'
UID_B = '04B1C2D3E4F5'  # 6 字节 UID
UID_C = '04DEADBEEF'


def _bind(store, cap_repo, subject, uid, label=''):
    return nfc_mod.enroll_nfc_card(
        store, cap_repo, subject,
        [BioSample('nfc', {'uid': uid, 'label': label, 'card_kind': 'iso14443'})],
        card_label=label,
    )


# ---------------------------------------------------------------------------
# 1. 卡号规范化、哈希、隐私与模板引擎
# ---------------------------------------------------------------------------

def test_normalize_uid_and_hash():
    assert nfc_mod.normalize_uid('04:a3-12 34') == UID_A
    assert nfc_mod.normalize_uid('0x04A31234') == UID_A
    assert nfc_mod.normalize_uid(bytes.fromhex(UID_B)) == UID_B
    for bad in ('', None, '123', '04A3GG', '00000000', '0000000000000000', '112233', '0102030405060708090A0B', '../../etc'):
        with pytest.raises(ValueError):
            nfc_mod.normalize_uid(bad)

    expect = hashlib.sha256(b'CaosBioGuard-NFC-v1\x00' + bytes.fromhex(UID_A)).digest()
    assert nfc_mod.card_uid_hash(UID_A) == expect
    slot = nfc_mod.card_slot_device_id(UID_A)
    assert re.match(r'^nfc_[0-9a-f]{16}$', slot)
    assert slot == 'nfc_' + expect.hex()[:16]


def test_nfc_engine_template_meta_never_contains_plain_uid(env):
    store, cap_repo = env['store'], env['cap_repo']
    out = _bind(store, cap_repo, '张三', UID_A, '蓝色门禁卡')
    assert out['ok'] is True, out
    assert out['result'] is not None and out['result'].ok and out['result'].subject == '张三'

    with store._lock, store._conn() as conn:
        rows = conn.execute('SELECT meta, template FROM bio_templates WHERE modality=?', ('nfc',)).fetchall()
        assert len(rows) == 1
        meta_txt = rows[0]['meta']
        assert UID_A.lower() not in meta_txt.lower()
        m = json.loads(meta_txt)
        assert m['masked_uid'] == '****1234' and m['label'] == '蓝色门禁卡' and m['uid_len'] == 4
        # 模板 BLOB 必须加密，且连明文卡号字节都不在密文里
        blob = bytes(rows[0]['template'])
        assert bytes.fromhex(UID_A) not in blob

    payload_str = json.dumps(out['payload'], ensure_ascii=False)
    assert UID_A.lower() not in payload_str.lower()  # 对外响应不回显完整卡号
    assert out['payload']['data']['detail']['masked_uid'] == '****1234'

    eng = nfc_mod.get_nfc_engine()
    t1 = eng.extract(BioSample('nfc', {'uid': UID_A}))
    t2 = eng.extract(BioSample('nfc', {'uid': UID_B}))
    assert eng.compare(t1, t1) == 1.0 and eng.compare(t1, t2) == 0.0
    with pytest.raises(ValueError):
        eng.aggregate([t1, t2])
    assert eng.aggregate([t1, eng.extract(BioSample('nfc', {'uid': '04:A3:12:34'}))]).arrays['uid_hash'].tobytes() == t1.arrays['uid_hash'].tobytes()


# ---------------------------------------------------------------------------
# 2. 一人一卡（新卡生效注销旧卡、失败回滚保旧卡）、归属唯一、解绑
# ---------------------------------------------------------------------------

def test_one_card_per_subject_replace_owner_unique_and_idempotent_update(env):
    store, cap_repo = env['store'], env['cap_repo']
    # 张三先绑卡 A：名下唯一一张有效卡
    r_a1 = _bind(store, cap_repo, '张三', UID_A, '门禁卡A')
    assert r_a1['ok'] and r_a1['detail']['replaced_count'] == 0
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_A})['passed'] is True

    # 张三换绑卡 B：新卡生效即同步注销旧卡 A，A 立刻核验失败，B 正常核验通过，名下仍仅 1 张
    r_b1 = _bind(store, cap_repo, '张三', UID_B, '门禁卡B')
    assert r_b1['ok'] is True and r_b1['code'] == 200
    assert r_b1['detail']['replaced_count'] == 1
    assert r_b1['detail']['one_card_per_subject'] is True
    assert '旧卡' in r_b1['detail']['message']
    cards_zs = nfc_mod.list_nfc_cards(store, '张三')
    assert len(cards_zs) == 1 and cards_zs[0]['label'] == '门禁卡B'
    va_old = nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_A})
    vb_new = nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_B})
    assert va_old['passed'] is False and vb_new['passed'] is True

    # 李四绑自己的卡 C 不受影响
    assert _bind(store, cap_repo, '李四', UID_C, '李四卡')['ok']
    assert nfc_mod.verify_nfc_for_subject(store, '李四', {'uid': UID_C})['passed'] is True

    # 李四抢绑张三当前有效卡 B → 409 拒绝；李四已有的卡 C 不被注销，张三的卡 B 也照旧有效
    steal = _bind(store, cap_repo, '李四', UID_B, '抢绑尝试')
    assert steal['ok'] is False and steal['code'] == 409
    assert len(nfc_mod.list_nfc_cards(store, '李四')) == 1
    assert nfc_mod.verify_nfc_for_subject(store, '李四', {'uid': UID_C})['passed'] is True
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_B})['passed'] is True

    # 张三重刷当前这张卡 B 改备注 → 原地更新（replaced_count=0），不注销自身，卡数仍 1
    reb = _bind(store, cap_repo, '张三', '04:b1:c2:d3:e4:f5', '门禁卡B-新备注')
    assert reb['ok'] is True and reb['detail']['replaced_count'] == 0
    cards_after = nfc_mod.list_nfc_cards(store, '张三')
    assert len(cards_after) == 1 and cards_after[0]['label'] == '门禁卡B-新备注'

    # 数据库部分唯一索引硬兜底：绕过全部 Python 逻辑直接 SQL 给张三插第二张 NFC 模板必抛 IntegrityError
    import sqlite3 as _sqlite3
    raised = False
    try:
        with store._lock, store._conn() as conn:
            conn.execute(
                'INSERT INTO bio_templates (subject, modality, device_id, backend, template, quality, '
                'digest, version, meta, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                ('张三', 'nfc', 'nfc_' + 'f' * 16, 'model', b'raw', 0.95, 'd', 1, '{}', 1.0, 1.0),
            )
    except _sqlite3.IntegrityError:
        raised = True
    assert raised, '一人一卡部分唯一索引 uq_nfc_one_card_per_subject 未拦截 SQL 直插'
    assert len(nfc_mod.list_nfc_cards(store, '张三')) == 1

    # 未绑卡者核验任何卡均失败
    assert nfc_mod.verify_nfc_for_subject(store, '未绑卡者', {'uid': UID_A})['passed'] is False


def test_revoked_old_card_reissue_and_policy_all(env):
    """被换卡注销释放的旧卡可由管理员重新发卡给他人；reissue 后原主刷旧卡不过、all 策略也不放行旧卡。"""
    store, cap_repo, client = env['store'], env['cap_repo'], env['client']
    assert _bind(store, cap_repo, '张三', UID_A, '卡A')['ok']
    assert _bind(store, cap_repo, '张三', UID_B, '卡B')['ok']  # 张三换为 B，A 注销释放
    # 张三配 NFC(辅助) + face 的 all 策略（NFC 只允许进 all）
    r_pol = client.post('/api/biometrics/policy', json={
        'subject': '张三', 'factors': ['nfc', 'face'], 'rule': 'all', 'enforce_enrolled': False,
    })
    assert r_pol.status_code == 200, r_pol.get_json()

    # 李四目前无卡，管理员把已注销回收的卡 A 发卡给李四：合法（卡归属唯一已被释放）
    r_reissue = _bind(store, cap_repo, '李四', UID_A, '李四领用回收卡A')
    assert r_reissue['ok'] is True
    assert nfc_mod.verify_nfc_for_subject(store, '李四', {'uid': UID_A})['passed'] is True
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_A})['passed'] is False
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_B})['passed'] is True

    # all 是逻辑合取：张三刷已注销旧卡 A 时 NFC 因子必失败 → 按已保存策略核验整体 passed 必为 False
    r_old = client.post('/api/biometrics/verify/mfa', json={
        'subject': '张三', 'samples': {'nfc': {'uid': UID_A}},
    })
    assert r_old.status_code == 200 and r_old.get_json()['data']['passed'] is False
    # 单因子 nfc 策略路径（override_policy）对照：旧卡 A 不过、当前唯一有效卡 B 正常通过
    r_cur = client.post('/api/biometrics/verify/mfa', json={
        'subject': '张三', 'override_policy': {'rule': 'all', 'factors': ['nfc']},
        'samples': {'nfc': {'uid': UID_B}},
    })
    assert r_cur.status_code == 200 and r_cur.get_json()['data']['passed'] is True

    # 张三想抢回李四当前持有的卡 A → 409，张三自己的 B 卡不被误注销
    r_steal_back = _bind(store, cap_repo, '张三', UID_A, '张三抢回A')
    assert r_steal_back['ok'] is False and r_steal_back['code'] == 409
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_B})['passed'] is True
    assert nfc_mod.verify_nfc_for_subject(store, '李四', {'uid': UID_A})['passed'] is True


def test_enroll_nfc_capture_failure_atomic_rollback(env):
    """save_capture 抛错/写后抛错/返回 None 时双库快照回滚，原有效卡完好继续可用，新卡零残留。"""
    store, cap_repo = env['store'], env['cap_repo']
    assert _bind(store, cap_repo, '张三', UID_A, '原备注A')['ok']

    orig_save = cap_repo.save_capture

    def boom(*a, **kw):
        raise RuntimeError('模拟磁盘写满')

    try:
        # 场景 1：新卡绑定到加密样本保存失败 → 连旧卡 A 都不注销，新卡 B 模板行与样本行均无残留
        cap_repo.save_capture = boom
        r_new = _bind(store, cap_repo, '张三', UID_B, '新卡B')
        assert r_new['ok'] is False and r_new['code'] == 500 and r_new['rolled_back'] is True
        assert '已回滚' in r_new['error'] and '有效卡' in r_new['error']
        assert len(nfc_mod.list_nfc_cards(store, '张三')) == 1
        slot_b = nfc_mod.card_slot_device_id(UID_B)
        assert store.get_entry('张三', 'nfc', device_id=slot_b) is None
        with cap_repo._lock, cap_repo._conn() as conn:
            n = conn.execute('SELECT COUNT(*) FROM bio_capture_versions WHERE device_id=?', (slot_b,)).fetchone()[0]
            assert int(n) == 0
        assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_A})['passed'] is True

        # 场景 1b：采集版本已提交到原始样本库、随后抛异常 → 连已提交的 B 采集版本也一并清除，旧卡 A 原样保留
        def write_then_boom(*a, **kw):
            orig_save(*a, **kw)
            raise RuntimeError('模拟采集版本提交后发生异常')

        cap_repo.save_capture = write_then_boom
        r_post = _bind(store, cap_repo, '张三', UID_C, '写后炸卡C')
        assert r_post['ok'] is False and r_post['rolled_back'] is True
        assert [c['label'] for c in nfc_mod.list_nfc_cards(store, '张三')] == ['原备注A']
        slot_c = nfc_mod.card_slot_device_id(UID_C)
        assert store.get_entry('张三', 'nfc', device_id=slot_c) is None
        with cap_repo._lock, cap_repo._conn() as conn:
            n = conn.execute('SELECT COUNT(*) FROM bio_capture_versions WHERE device_id=?', (slot_c,)).fetchone()[0]
            assert int(n) == 0, '写后抛错场景下新卡采集版本未被快照清理'
        assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_A})['passed'] is True

        # 场景 2：给已有卡改备注时 save_capture 失败 → 恢复原备注，卡 A 继续有效
        cap_repo.save_capture = boom
        r_exist = _bind(store, cap_repo, '张三', UID_A, '被改坏的新名')
        assert r_exist['ok'] is False and r_exist['rolled_back'] is True
        assert [c['label'] for c in nfc_mod.list_nfc_cards(store, '张三')] == ['原备注A']
        assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_A})['passed'] is True

        # 场景 3：save_capture 返回 None → 同样完整回滚，原卡 A 继续有效
        cap_repo.save_capture = lambda *a, **kw: None
        r_none = _bind(store, cap_repo, '张三', UID_B, 'None返回')
        assert r_none['ok'] is False and r_none['rolled_back'] is True
        assert [c['label'] for c in nfc_mod.list_nfc_cards(store, '张三')] == ['原备注A']
        assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_A})['passed'] is True
    finally:
        cap_repo.save_capture = orig_save


def test_sector_and_uid_cross_mode_obey_one_card(env):
    """普通卡与加密卡交叉换绑同样一人一卡（换不同物理卡注销旧加密卡；同一张加密卡原地防降级规则不变）。"""
    store, cap_repo = env['store'], env['cap_repo']
    secret = b'\x5a' * 16
    r_enc = nfc_mod.enroll_nfc_card(
        store, cap_repo, '张三', [BioSample('nfc', {'uid': UID_A})], card_label='加密卡A',
        security_mode='sector_hmac', _card_secret=secret, sector=1, block=4,
    )
    assert r_enc['ok'] is True
    # 同一物理卡槽位原地降级仍被拦截（409 nfc_downgrade_blocked），原加密卡不失效
    r_down = _bind(store, cap_repo, '张三', UID_A, '原地降级尝试')
    assert r_down['ok'] is False and r_down['code'] == 409
    # 张三换绑另一张物理卡 B（普通卡）：新卡生效注销旧加密卡 A，库里仍只有 1 张
    r_new = _bind(store, cap_repo, '张三', UID_B, '新普通卡B')
    assert r_new['ok'] and r_new['detail']['replaced_count'] == 1
    cards = nfc_mod.list_nfc_cards(store, '张三')
    assert len(cards) == 1 and cards[0]['security_mode'] == 'uid'
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_A})['passed'] is False
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_B})['passed'] is True


def test_concurrent_same_subject_never_leaves_multiple_cards(env, monkeypatch):
    """并发给同一人员绑不同物理卡（连进程内写锁都移除只测 SQLite 事务与唯一索引兜底）：最终恒恰好 1 张有效卡。"""
    import contextlib
    store, cap_repo = env['store'], env['cap_repo']
    monkeypatch.setattr(nfc_mod, '_NFC_WRITE_LOCK', contextlib.nullcontext())
    uids = [f'04AB{i:02X}12' for i in range(12)]
    results = []
    errs = []
    lock = threading.Lock()

    def worker(u):
        try:
            r = nfc_mod.enroll_nfc_card(
                store, cap_repo, '并发单人', [BioSample('nfc', {'uid': u})], card_label=f'卡{u[-4:]}'
            )
            with lock:
                results.append((u, r['code'], r['ok']))
        except Exception as exc:  # pragma: no cover
            with lock:
                errs.append(exc)

    threads = [threading.Thread(target=worker, args=(u,)) for u in uids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert errs == []
    assert all(code in (200, 409) for _, code, _ in results), results
    final_cards = nfc_mod.list_nfc_cards(store, '并发单人')
    assert len(final_cards) == 1
    passing = [u for u in uids if nfc_mod.verify_nfc_for_subject(store, '并发单人', {'uid': u})['passed']]
    assert len(passing) == 1 and nfc_mod.card_slot_device_id(passing[0]) == final_cards[0]['device_id']


def test_legacy_multi_card_db_dedupes_to_newest_on_index_init(tmp_path, monkeypatch):
    """老版本遗留的一人多卡数据，在首次建唯一索引时自动收敛为最近更新的一张并注销其余旧卡。"""
    import time as _t
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    _key = Fernet.generate_key()

    class _CM:
        def get_encryption_key(self):
            return _key.decode()

    store = BioTemplateStore(str(tmp_path / 'legacy.db'), config_manager=_CM())
    cap_repo = CaptureRepository(str(tmp_path / 'legacy_cap.db'), config_manager=_CM())
    for idx, (uid, label) in enumerate([(UID_A, '历史旧卡A'), (UID_B, '历史新卡B')]):
        eng = nfc_mod._ENGINE
        s = BioSample('nfc', {'uid': uid})
        tmpl = eng.aggregate([eng.extract(s)])
        tmpl.meta['label'] = label
        store.save('张三', tmpl, device_id=nfc_mod.card_slot_device_id(uid), backend='model')
    # 人为拉开时间戳，确保「历史新卡B」为最近更新的一张
    now = _t.time()
    with store._lock, store._conn() as conn:
        conn.execute('UPDATE bio_templates SET updated_at=? WHERE device_id=?',
                     (now - 3600, nfc_mod.card_slot_device_id(UID_A)))
        conn.execute('UPDATE bio_templates SET updated_at=? WHERE device_id=?',
                     (now, nfc_mod.card_slot_device_id(UID_B)))
        conn.execute('DROP INDEX IF EXISTS uq_nfc_one_card_per_subject')
        conn.execute('DROP INDEX IF EXISTS uq_nfc_card_owner')
    nfc_mod._NFC_UNIQUE_INDEX_READY.discard(str(store.db_path))
    assert nfc_mod._ensure_nfc_owner_unique_index(store, cap_repo) is True
    cards = nfc_mod.list_nfc_cards(store, '张三')
    assert len(cards) == 1 and cards[0]['label'] == '历史新卡B'
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_A})['passed'] is False
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_B})['passed'] is True


def test_delete_nfc_card_strict_slot_and_precise(env):
    store, cap_repo = env['store'], env['cap_repo']
    assert _bind(store, cap_repo, '张三', UID_A, '卡A')['ok']
    assert _bind(store, cap_repo, '张三', UID_B, '卡B')['ok']  # 换卡后张三只剩卡 B，卡 A 槽位已自动注销
    assert _bind(store, cap_repo, '李四', UID_C, '李四卡')['ok']

    for bad_id in ('EDGE', 'admin', 'nfc_short', 'nfc_' + 'g' * 16, "' OR 1=1 --", ''):
        assert nfc_mod.delete_nfc_card(store, cap_repo, '张三', bad_id) == 0
    assert len(nfc_mod.list_nfc_cards(store, '张三')) == 1

    # 张三不能删掉李四的卡；旧卡 A 的槽位再删也返回 0（证明已从库中真实删除，而非仅隐藏）
    slot_c = nfc_mod.card_slot_device_id(UID_C)
    assert nfc_mod.delete_nfc_card(store, cap_repo, '张三', slot_c) == 0
    assert len(nfc_mod.list_nfc_cards(store, '李四')) == 1
    slot_a = nfc_mod.card_slot_device_id(UID_A)
    assert nfc_mod.delete_nfc_card(store, cap_repo, '张三', slot_a) == 0

    # 正常解绑张三当前唯一有效卡 B：张三名下清空、张三两张卡都核验不过，李四的卡完全不受影响
    slot_b = nfc_mod.card_slot_device_id(UID_B)
    assert nfc_mod.delete_nfc_card(store, cap_repo, '张三', slot_b) == 1
    assert nfc_mod.list_nfc_cards(store, '张三') == []
    assert len(nfc_mod.list_nfc_cards(store, '李四')) == 1
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_A})['passed'] is False
    assert nfc_mod.verify_nfc_for_subject(store, '张三', {'uid': UID_B})['passed'] is False
    assert nfc_mod.verify_nfc_for_subject(store, '李四', {'uid': UID_C})['passed'] is True


# ---------------------------------------------------------------------------
# 3. MFA 因子集成（all / any / pre_results 锁存 / enforce_enrolled / 禁读本地文件）
# ---------------------------------------------------------------------------

def test_mfa_policy_enrolled_and_nfc_factor_combinations(env):
    store = env['store']
    ps = mfa_mod.PolicyStore(store)
    # 未绑卡时 enforce_enrolled=True 拒绝保存 nfc 策略
    with pytest.raises(ValueError) as ei:
        ps.save('未绑卡用户', ['nfc'], rule='all', enforce_enrolled=True)
    assert 'NFC' in str(ei.value)
    # enforce_enrolled=False 可先保存策略，后续再绑卡
    ps.save('未绑卡用户', ['nfc', 'face'], rule='all', enforce_enrolled=False)
    assert ps.effective('未绑卡用户')['factors'] == ['nfc', 'face']

    assert _bind(store, env['cap_repo'], '张三', UID_A, '门禁卡A')['ok']
    # 安全铁律：NFC 只能作辅助因子，禁止单 NFC 或 any+NFC 持久化策略
    with pytest.raises(ValueError):
        ps.save('张三', ['nfc'], rule='all', enforce_enrolled=True)
    with pytest.raises(ValueError):
        ps.save('张三', ['nfc'], rule='any', enforce_enrolled=False)
    with pytest.raises(ValueError):
        ps.save('张三', ['nfc', 'signature'], rule='any', enforce_enrolled=False)
    with pytest.raises(ValueError):
        # 未录签名，enforce_enrolled=False 时 NFC 规则本身也须合法（all + NFC + 签名合法）
        ps.save('张三', ['nfc', 'signature'], rule='any', enforce_enrolled=False, enforce_live_drivers=False)
    saved_pair = ps.save('张三', ['nfc', 'face'], rule='all', enforce_enrolled=False)
    assert saved_pair['factors'] == ['nfc', 'face']

    pol_all = {'factors': ['nfc', 'signature'], 'rule': 'all', 'enabled': True}
    # 第一步只刷 NFC 卡：nfc pass，signature missing，整体未完成
    out1 = mfa_mod.evaluate_factors(None, store, '张三', {'nfc': {'uid': UID_A}}, policy=pol_all)
    assert out1['passed'] is False and out1['done'] is False
    assert out1['results']['nfc']['passed'] is True and 'signature' in out1['missing']

    # 第二步补签名 pre_results 锁存 + signature 样本模拟通过：利用 pre_results 同时传入两个已过项验证完成态
    pre_all = {'nfc': out1['results']['nfc'],
               'signature': {'factor': 'signature', 'passed': True, 'score': 0.9, 'reason': '签名匹配'}}
    out2 = mfa_mod.evaluate_factors(None, store, '张三', {}, policy=pol_all, pre_results=pre_all)
    assert out2['passed'] is True and out2['done'] is True

    # any + NFC 非联调策略：即使刷对本人卡也必须 fail-closed 拒绝
    pol_any = {'factors': ['nfc', 'signature'], 'rule': 'any', 'enabled': True}
    any_ok = mfa_mod.evaluate_factors(None, store, '张三', {'nfc': {'uid': UID_A}}, policy=pol_any)
    any_bad = mfa_mod.evaluate_factors(None, store, '张三', {'nfc': {'uid': UID_B}}, policy=pol_any)
    assert any_ok['passed'] is False and any_ok['done'] is True
    assert any_bad['passed'] is False
    # 单 NFC 策略同样非联调一律拒绝
    pol_solo = {'factors': ['nfc'], 'rule': 'all', 'enabled': True}
    solo = mfa_mod.evaluate_factors(None, store, '张三', {'nfc': {'uid': UID_A}}, policy=pol_solo)
    assert solo['passed'] is False and solo['done'] is True


def test_sample_parser_never_opens_local_path(env):
    payload = {'path': os.path.abspath(__file__)}
    assert mfa_mod.sample_from_payload_for_factor('voiceprint', payload) is None
    assert mfa_mod.sample_from_payload_for_factor('signature', payload) is None
    assert mfa_mod.sample_from_payload_for_factor('face', payload) is None

    opened = []
    real_open = open

    def spy_open(file, *a, **kw):
        opened.append(str(file))
        return real_open(file, *a, **kw)

    with patch('builtins.open', side_effect=spy_open):
        mfa_mod.sample_from_payload_for_factor('voiceprint', {'sample': {'path': os.path.abspath(__file__)}})
    assert not opened

    s = mfa_mod.sample_from_payload_for_factor('nfc', {'sample': {'uid': '04:a3:12:34'}})
    assert s is not None and s.data['uid'] == UID_A
    assert mfa_mod.sample_from_payload_for_factor('nfc', {'sample': {'uid': '00000000'}}) is None
    assert mfa_mod.sample_from_payload_for_factor('nfc', {'sample': {}}) is None


# ---------------------------------------------------------------------------
# 4. 读卡器协议与 PC/SC 硬件抽象
# ---------------------------------------------------------------------------

def _pn532_resp_frame(nbtg_payload: bytes) -> bytes:
    body = bytes([0xD5, 0x4B]) + nbtg_payload
    ln = len(body)
    lcs = (0x100 - ln) & 0xFF
    dcs = (0x100 - sum(body)) & 0xFF
    return b'\x00\x00\xff' + bytes([ln, lcs]) + body + bytes([dcs, 0x00])


def test_pn532_protocol_golden_and_parse():
    assert nfc_reader.pn532_build_frame([0x14, 0x01]).hex().upper() == '0000FF03FDD414011700'
    assert nfc_reader.pn532_build_frame([0x4A, 0x01, 0x00]).hex().upper() == '0000FF04FCD44A0100E100'

    # ACK + 4 字节 UID 的 InListPassiveTarget 响应（NbTg=1, Tg=1, ATQA=04 00, SAK=08, Len=4, UID）
    ack = b'\x00\x00\xff\x00\xff\x00'
    payload4 = bytes([0x01, 0x01, 0x04, 0x00, 0x08, 0x04]) + bytes.fromhex(UID_A)
    frame4 = ack + _pn532_resp_frame(payload4)
    r4 = nfc_reader.pn532_parse_inlist_response(frame4)
    assert r4 and r4['card_found'] is True and r4['uid'] == UID_A and r4['uid_len'] == 4 and r4['sak'] == 0x08

    uid7 = bytes.fromhex('04A1B2C3D4E5F6')
    payload7 = bytes([0x01, 0x01, 0x44, 0x00, 0x00, 0x07]) + uid7
    r7 = nfc_reader.pn532_parse_inlist_response(_pn532_resp_frame(payload7))
    assert r7 and r7['card_found'] is True and r7['uid'] == uid7.hex().upper() and r7['uid_len'] == 7

    # DCS 校验错 1 位 → 拒绝；半截帧 → None 继续读；无卡 NbTg=0 → card_found False
    bad = bytearray(_pn532_resp_frame(payload4))
    bad[-2] ^= 0x01
    assert nfc_reader.pn532_parse_inlist_response(bytes(bad)) is None
    assert nfc_reader.pn532_parse_inlist_response(frame4[:12]) is None
    r0 = nfc_reader.pn532_parse_inlist_response(_pn532_resp_frame(bytes([0x00])))
    assert r0 == {'card_found': False}


class _FakePcscConn:
    def __init__(self, uid_hex=None, atr=(0x3B, 0x8F, 0x80, 0x01)):
        self.uid_hex = uid_hex
        self.atr = list(atr)
        self.disconnected = False

    def connect(self):
        return None

    def disconnect(self):
        self.disconnected = True

    def getATR(self):
        return self.atr

    def transmit(self, apdu):
        if self.uid_hex:
            return [int(x, 16) for x in re.findall(r'..', self.uid_hex)], 0x90, 0x00
        return [], 0x63, 0x00


class _FakePcscReader:
    def __init__(self, name, conn_factory):
        self.name = name
        self._factory = conn_factory

    def __str__(self):
        return self.name

    def createConnection(self):
        return self._factory()


def _install_fake_smartcard(monkeypatch, readers_list):
    m_pkg = types.ModuleType('smartcard')
    m_sys = types.ModuleType('smartcard.System')
    m_sys.readers = lambda: readers_list
    m_pkg.System = m_sys
    monkeypatch.setitem(sys.modules, 'smartcard', m_pkg)
    monkeypatch.setitem(sys.modules, 'smartcard.System', m_sys)


def test_pcsc_read_and_auto_fallback_safety(monkeypatch):
    _install_fake_smartcard(monkeypatch, [])
    r_none = nfc_reader.read_card_once(timeout_sec=0, backend='pcsc')
    assert r_none['ok'] is False and r_none['error_code'] == 'no_reader'
    # auto 模式未配置 uart_port 时绝不占用串口回退
    r_auto = nfc_reader.read_card_once(timeout_sec=0, backend='auto', port='')
    assert r_auto['ok'] is False and r_auto['backend'] == 'pcsc'

    last_conns = []

    def make_conn():
        c = _FakePcscConn(uid_hex='04A31234567880')
        last_conns.append(c)
        return c

    _install_fake_smartcard(monkeypatch, [_FakePcscReader('ACR122U PICC', make_conn)])
    r_ok = nfc_reader.read_card_once(timeout_sec=1.0, backend='pcsc')
    assert r_ok['ok'] is True and r_ok['uid'] == '04A31234567880' and r_ok['uid_len'] == 7
    assert r_ok['masked_uid'] == '****7880' and r_ok['backend'] == 'pcsc'
    assert last_conns and all(c.disconnected for c in last_conns)

    # 超时路径：timeout_sec=0 单次探测无卡立即返回且断开连接
    last_conns.clear()
    _install_fake_smartcard(monkeypatch, [_FakePcscReader('ACR122U', lambda: _track(_FakePcscConn(None), last_conns))])
    r_to = nfc_reader.read_card_once(timeout_sec=-3, backend='pcsc')
    assert r_to['ok'] is False and r_to['error_code'] == 'timeout'
    assert all(c.disconnected for c in last_conns)

    # pyscard 未安装分支：彻底清掉模块缓存
    monkeypatch.setitem(sys.modules, 'smartcard', None)
    monkeypatch.setitem(sys.modules, 'smartcard.System', None)
    r_lib = nfc_reader.read_card_once(timeout_sec=0, backend='pcsc')
    assert r_lib['ok'] is False and r_lib['error_code'] == 'no_pyscard'


def _track(obj, lst):
    lst.append(obj)
    return obj


# ---------------------------------------------------------------------------
# 5. Web NFC API 权限与全流程
# ---------------------------------------------------------------------------

def test_nfc_web_api_flow_and_permissions(env):
    client = env['client']

    # 未登录：所有 NFC 路由与 enroll/verify 均 401
    with client.session_transaction() as sess:
        sess.clear()
    assert client.get('/api/biometrics/nfc/cards?subject=张三').status_code == 401
    assert client.post('/api/biometrics/nfc/cards/delete', json={'subject': '张三', 'device_id': 'nfc_' + 'a' * 16}).status_code == 401
    assert client.get('/api/biometrics/nfc/readers').status_code == 401
    assert client.post('/api/biometrics/nfc/read', json={'timeout_sec': 0}).status_code == 401
    assert client.post('/api/biometrics/enroll', json={'subject': '张三', 'modality': 'nfc', 'uid': UID_A}).status_code == 401
    assert client.post('/api/biometrics/verify/mfa', json={'subject': '张三', 'samples': {'nfc': {'uid': UID_A}}}).status_code == 401

    # 非管理员：删除、读卡器读卡与探测、override_policy 均 403
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = 'alice'
    assert client.post('/api/biometrics/nfc/cards/delete', json={'subject': '张三', 'device_id': 'nfc_' + 'a' * 16}).status_code == 403
    assert client.post('/api/biometrics/nfc/read', json={'timeout_sec': 0}).status_code == 403
    assert client.get('/api/biometrics/nfc/readers').status_code == 403
    r403 = client.post('/api/biometrics/verify/mfa', json={
        'subject': '张三', 'override_policy': {'rule': 'all', 'factors': ['nfc']},
        'samples': {'nfc': {'uid': UID_A}},
    })
    assert r403.status_code == 403

    # 管理员：绑定、查询、MFA 核验、解绑
    with client.session_transaction() as sess:
        sess['user'] = 'admin'
    r1 = client.post('/api/biometrics/enroll', json={'subject': 'API张三', 'modality': 'nfc', 'uid': '04:a3:12:34', 'card_label': '蓝色卡'})
    assert r1.status_code == 200, r1.get_json()
    j1 = r1.get_json()
    assert j1['status'] == 'ok' and j1['data']['detail']['label'] == '蓝色卡'
    assert j1['data']['detail']['masked_uid'] == '****1234'
    # 未通过 registry 的 modality specs 污染 9 类生物特征引擎注册表
    mods = client.get('/api/biometrics/modalities').get_json()['data']
    assert 'nfc' not in [m.get('name') for m in mods]
    health = client.get('/api/biometrics/health').get_json()['data']
    assert health['engines'] == len(mods)

    # 一人一卡：给 API张三 绑第二张物理卡 UID_C → 新卡生效即同步注销旧卡 UID_A，名下仍恰好 1 张
    r2 = client.post('/api/biometrics/enroll', json={'subject': 'API张三', 'modality': 'nfc', 'uid': UID_C})
    assert r2.status_code == 200
    assert r2.get_json()['data']['replaced_count'] == 1 and r2.get_json()['data']['one_card_per_subject'] is True
    lst = client.get('/api/biometrics/nfc/cards?subject=API张三').get_json()['data']
    assert isinstance(lst, list) and len(lst) == 1 and lst[0]['device_id'] == nfc_mod.card_slot_device_id(UID_C)

    # 跨人抢绑他人当前有效卡（张三的 UID_C）409，非法卡号 422；抢绑失败不注销李四/张三的卡
    r_conflict = client.post('/api/biometrics/enroll', json={'subject': 'API李四', 'modality': 'nfc', 'uid': UID_C})
    assert r_conflict.status_code == 409 and r_conflict.get_json()['status'] == 'error'
    assert len(client.get('/api/biometrics/nfc/cards?subject=API李四').get_json()['data']) == 0
    r_baduid = client.post('/api/biometrics/enroll', json={'subject': 'API李四', 'modality': 'nfc', 'uid': '00000000'})
    assert r_baduid.status_code in (400, 422) and r_baduid.get_json().get('error')

    # MFA 核验：当前唯一有效卡 UID_C pass，已注销旧卡 UID_A fail，陌生卡 fail
    r_vok = client.post('/api/biometrics/verify/mfa', json={
        'subject': 'API张三', 'override_policy': {'rule': 'all', 'factors': ['nfc']},
        'samples': {'nfc': {'uid': UID_C}},
    })
    assert r_vok.status_code == 200 and r_vok.get_json()['data']['passed'] is True

    r_vrevoked = client.post('/api/biometrics/verify/mfa', json={
        'subject': 'API张三', 'override_policy': {'rule': 'all', 'factors': ['nfc']},
        'samples': {'nfc': {'uid': UID_A}},
    })
    assert r_vrevoked.status_code == 200 and r_vrevoked.get_json()['data']['passed'] is False, '被换卡注销的旧卡仍能过 MFA'

    r_vno = client.post('/api/biometrics/verify/mfa', json={
        'subject': 'API张三', 'override_policy': {'rule': 'all', 'factors': ['nfc']},
        'samples': {'nfc': {'uid': '04CAFEBABE'}},
    })
    assert r_vno.status_code == 200 and r_vno.get_json()['data']['passed'] is False

    r_path = client.post('/api/biometrics/verify/mfa', json={
        'subject': 'API张三', 'override_policy': {'rule': 'all', 'factors': ['voiceprint']},
        'samples': {'voiceprint': {'path': os.path.abspath(__file__)}},
    })
    assert r_path.status_code == 200 and r_path.get_json()['data']['passed'] is False

    # 感应读卡 API：mock 读卡器返回卡号与超时两种分支（HTTP 均 200，由 data.ok 区分）
    with patch('biometrics.nfc_reader.read_card_once', return_value={
        'ok': True, 'uid': UID_B, 'masked_uid': nfc_reader.mask_uid(UID_B), 'uid_len': 6, 'backend': 'pcsc', 'card_kind': 'iso14443',
    }):
        r_rd = client.post('/api/biometrics/nfc/read', json={'timeout_sec': 1, 'backend': 'pcsc'})
        assert r_rd.status_code == 200 and r_rd.get_json()['data']['ok'] is True and r_rd.get_json()['data']['uid'] == UID_B
    with patch('biometrics.nfc_reader.read_card_once', return_value={
        'ok': False, 'error': '3 秒内未感应到有效卡片', 'error_code': 'timeout', 'backend': 'pcsc',
    }):
        r_rto = client.post('/api/biometrics/nfc/read', json={'timeout_sec': 3})
        assert r_rto.status_code == 200 and r_rto.get_json()['data']['ok'] is False
    assert client.post('/api/biometrics/nfc/read', json={'backend': 'bad_backend'}).status_code in (400, 422)

    # 精确解绑：不存在的卡 404；已被换卡注销的旧卡 A 再删也 404；删当前唯一卡 C 成功且名下清空
    missing_del = client.post('/api/biometrics/nfc/cards/delete', json={'subject': 'API张三', 'device_id': 'nfc_' + '0' * 16})
    assert missing_del.status_code == 404
    slot_a = nfc_mod.card_slot_device_id(UID_A)
    del_old = client.post('/api/biometrics/nfc/cards/delete', json={'subject': 'API张三', 'device_id': slot_a})
    assert del_old.status_code == 404
    slot_c = nfc_mod.card_slot_device_id(UID_C)
    del_ok = client.post('/api/biometrics/nfc/cards/delete', json={'subject': 'API张三', 'device_id': slot_c})
    assert del_ok.status_code == 200 and del_ok.get_json()['data']['deleted'] is True
    assert len(del_ok.get_json()['data']['nfc_cards']) == 0

    # 策略 enforce_enrolled 联动：/policy 给已绑卡人设 nfc 因子成功
    r_pol = client.post('/api/biometrics/policy', json={
        'subject': 'API张三', 'factors': ['nfc', 'face'], 'rule': 'all', 'enforce_enrolled': False,
    })
    assert r_pol.status_code == 200


# ---------------------------------------------------------------------------
# 6. 边缘端声纹仅麦克风实采（禁文件导入 + 硬件二次兜底）与 NFC 录入 / 会话核验
# ---------------------------------------------------------------------------

def _synth_voice_wav(seconds=3.0, sr=16000) -> bytes:
    from tests import synthetic
    wav = synthetic.voice_wave(101, speaker=3, seconds=seconds)
    pcm = (np.clip(wav, -1.0, 1.0) * 32767).astype('<i2').tobytes()
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return buf.getvalue()


class _FakeConsoleRepo:
    def __init__(self, store, cap_repo):
        self.bio_store = store
        self.capture_repo = cap_repo

    def names(self):
        return []


class _FakeConsole:
    def __init__(self, cm, store, cap_repo):
        self.config = cm
        self.repo = _FakeConsoleRepo(store, cap_repo)


def test_edge_voice_no_file_import_and_hardware_guard(qapp, env, monkeypatch):
    from sideUI.terminal import mfa_widgets as mw

    # 目录契约：边缘无麦时声纹两类均不可选且说明必须麦克风实采；Web 端不受服务器无麦影响仍支持 WAV；NFC 两端均可选
    monkeypatch.setattr(mw, 'cached_mic_probe', lambda ttl=20.0: {'ok': False, 'detail': '本机无麦克风测试', 'device': ''})
    monkeypatch.setattr('biometrics.hardware.probe_microphone',
                        lambda: {'ok': False, 'detail': '本机无麦克风测试', 'device': ''})
    monkeypatch.setitem(mfa_mod._HW_CACHE, 'mic', None)
    monkeypatch.setitem(mfa_mod._HW_CACHE, 'ts', 0.0)

    cat_edge = mfa_mod.factor_catalog(env['store'], '张三', context='edge', camera_ok=True, config_manager=env['cm'])
    em = {x['key']: x for x in cat_edge}
    assert em['voiceprint']['selectable'] is False and em['voice_challenge']['selectable'] is False
    assert '边缘端不支持导入音频文件' in em['voiceprint']['note']
    assert em['nfc']['selectable'] is True and em['nfc']['enrollable_here'] is True

    cat_web = mfa_mod.factor_catalog(env['store'], '张三', context='web', camera_ok=True, config_manager=env['cm'])
    wm = {x['key']: x for x in cat_web}
    assert wm['voiceprint']['selectable'] is True and 'WAV' in wm['voiceprint']['note']

    # VoiceCapturePanel 源码层面彻底无文件导入入口
    src_vc = inspect.getsource(mw.VoiceCapturePanel)
    assert 'QFileDialog' not in src_vc and '_pick_wav' not in src_vc and 'file_btn' not in src_vc

    vc = mw.VoiceCapturePanel()
    try:
        assert vc.rec_btn.isEnabled() is False
        assert not hasattr(vc, 'file_btn') and not hasattr(vc, '_pick_wav') and not hasattr(vc, 'set_audio_bytes')
        assert '导入 WAV' not in vc.status_label.text() and '麦克风' in vc.status_label.text()
    finally:
        vc.cleanup()
        vc.close()
        vc.deleteLater()
        _flush_qt_deletes(qapp)

    # 录入面板：有 NFC 项且不存在「NFC（导入图像文件）」伪项；无麦强制设置 wav_bytes 也拒绝提交声纹
    panel = mw.FeatureEnrollPanel(
        _FakeConsole(env['cm'], env['store'], env['cap_repo']), initial_subject='张三')
    try:
        datas = [panel.mod_combo.itemData(i) for i in range(panel.mod_combo.count())]
        assert 'nfc' in datas and 'voiceprint' in datas and 'signature' in datas
        texts = [panel.mod_combo.itemText(i) for i in range(panel.mod_combo.count())]
        assert not any('NFC' in t and '导入图像' in t for t in texts)

        idx_nfc = panel.mod_combo.findData('nfc')
        panel.mod_combo.setCurrentIndex(idx_nfc)
        qapp.processEvents()
        assert not panel.nfc_box.isHidden() and panel.sig_box.isHidden() and panel.voice_box.isHidden() and panel.file_box.isHidden()

        # 无麦时即使手工塞入 wav_bytes 也拒绝落库（防绕过）
        panel.mod_combo.setCurrentIndex(panel.mod_combo.findData('voiceprint'))
        panel.subject_combo.setCurrentText('无麦绕过测试员')
        panel.voice_panel.wav_bytes = _synth_voice_wav(3.0)
        panel._submit()
        qapp.processEvents()
        assert '麦克风' in panel.result_label.text()
        assert env['store'].modalities_of('无麦绕过测试员') == []

        # 有麦时现场实采（mock 系统麦克风采集接口）正常录入新版声纹与加密原始样本
        monkeypatch.setattr(mw, 'cached_mic_probe', lambda ttl=20.0: {'ok': True, 'detail': '模拟USB麦克风', 'device': 'MockMic'})
        panel.subject_combo.setCurrentText('有麦录入员')
        with patch('biometrics.hardware.record_microphone', return_value=_synth_voice_wav(3.0, sr=16000)):
            panel.voice_panel._start_record()
            for _ in range(80):
                qapp.processEvents()
                if not panel.voice_panel._recording and panel.voice_panel.wav_bytes is not None:
                    break
                import time as _t
                _t.sleep(0.02)
            qapp.processEvents()
        assert panel.voice_panel.wav_bytes is not None
        panel._submit()
        qapp.processEvents()
        assert '成功' in panel.result_label.text() or env['store'].get_entry('有麦录入员', 'voiceprint') is not None

        # NFC 录入一人一卡换绑与解绑 UI：录入第二张卡后下拉框仍只显示 1 张当前有效卡（旧卡已注销）
        panel.mod_combo.setCurrentIndex(idx_nfc)
        panel.subject_combo.setCurrentText('张三')
        panel.nfc_panel.uid_edit.setText('04:a3:12:34')
        panel.nfc_panel.uid_edit.returnPressed.emit()  # 模拟键盘读卡器自动回车
        assert panel.nfc_panel.uid_hex == UID_A
        assert panel.nfc_panel.uid_edit.text() == ''  # 确认后清空输入框防串卡
        assert panel.nfc_panel.label_edit is not None
        panel.nfc_panel.label_edit.setText('终端蓝卡')
        panel._submit()
        qapp.processEvents()
        assert nfc_mod.verify_nfc_for_subject(env['store'], '张三', {'uid': UID_A})['passed'] is True
        assert panel.nfc_bound_combo.count() == 1

        panel.nfc_panel.uid_edit.setText(UID_B)
        panel.nfc_panel.confirm_btn.click()
        panel.nfc_panel.label_edit.setText('终端白卡')
        panel._submit()
        qapp.processEvents()
        assert panel.nfc_bound_combo.count() == 1
        assert '终端白卡' in panel.nfc_bound_combo.itemText(0)
        assert nfc_mod.verify_nfc_for_subject(env['store'], '张三', {'uid': UID_A})['passed'] is False
        assert nfc_mod.verify_nfc_for_subject(env['store'], '张三', {'uid': UID_B})['passed'] is True
        assert '一人一卡' in panel.result_label.text() or '唯一有效卡' in panel.result_label.text()

        # 解绑当前唯一有效卡后下拉框清空
        panel.nfc_bound_combo.setCurrentIndex(0)
        panel._unbind_selected_nfc()
        qapp.processEvents()
        assert panel.nfc_bound_combo.count() == 0
        assert len(nfc_mod.list_nfc_cards(env['store'], '张三')) == 0
    finally:
        panel.cleanup()
        panel.close()
        panel.deleteLater()
        _flush_qt_deletes(qapp)


def test_mfa_session_dialog_nfc_swipe_auto_verify_and_latch(qapp, env, monkeypatch):
    from sideUI.terminal import mfa_widgets as mw

    store, cap_repo = env['store'], env['cap_repo']
    ps = mfa_mod.PolicyStore(store)
    assert _bind(store, cap_repo, '刷卡李四', UID_A, '李四门禁卡')['ok']
    # all 规则：人脸 + NFC；刷脸已通过 pre_results 锁存后，只需刷本人卡
    ps.save('刷卡李四', ['nfc', 'face'], rule='all', enforce_enrolled=False)
    host = QWidget()
    dlg = mw.MfaSessionDialog(
        host, '刷卡李四', env['service'], store, env['cm'],
        pre_results={'face': {'factor': 'face', 'label': '人脸', 'state': 'pass', 'passed': True, 'score': 0.99, 'reason': '人脸已通过'}},
        timeout_sec=30.0,
    )
    try:
        dlg.show()
        qapp.processEvents()
        assert 'nfc' in dlg._card_widgets
        nfc_ref = dlg._card_widgets['nfc']
        nc = nfc_ref['nfc_panel']
        assert '导入' not in nc.uid_edit.placeholderText()  # 边缘 NFC 也没有文件导入

        # 非本人卡核验 → 不通过、不关闭弹窗、可继续重刷（模拟键盘 HID 读卡器按键突发输入）
        # 不依赖 PySide6.QtTest（树莓派 apt 版 PySide6 无 libQt6Test）
        from PySide6.QtCore import QEvent, Qt as _Qt
        from PySide6.QtGui import QKeyEvent as _QKeyEvent

        def _hid_type(widget, text):
            widget.setFocus()
            for ch in text:
                ev = _QKeyEvent(QEvent.Type.KeyPress, ord(ch.upper()),
                                _Qt.KeyboardModifier.NoModifier, ch)
                qapp.sendEvent(widget, ev)

        emitted = []
        dlg.verified.connect(emitted.append)
        nc.uid_edit.clear()
        _hid_type(nc.uid_edit, UID_C.replace(':', ''))
        assert nc.uid_edit.text() == UID_C.replace(':', '')
        nc.confirm_from_input()
        qapp.processEvents()
        assert dlg.result() != 1 and emitted == []
        assert 'nfc' not in dlg._passed

        # 键盘读卡器刷本人卡回车 → 自动提交并通过（all 里 face 已 pre_results 锁存）
        nc.uid_edit.clear()
        _hid_type(nc.uid_edit, '04A31234')
        assert nc.uid_edit.text() == '04A31234'
        nc.uid_edit.returnPressed.emit()
        qapp.processEvents()
        assert dlg.result() == 1 and len(emitted) == 1 and emitted[0]['subject'] == '刷卡李四'
    finally:
        dlg.close()
        dlg.deleteLater()
        host.close()
        host.deleteLater()
        _flush_qt_deletes(qapp)

    # 纯 NFC 单因子策略已被安全策略禁止保存
    with pytest.raises(ValueError):
        ps.save('纯刷卡王五', ['nfc'], rule='any', enforce_enrolled=True)
    with pytest.raises(ValueError):
        ps.save('纯刷卡王五', ['nfc'], rule='all', enforce_enrolled=True)

    # 外接读卡器后台感应回调在合法 all 组合（face 已锁存 + nfc）下自动完成核验
    UID_W = '04CAFE2026'
    assert _bind(store, cap_repo, '刷卡王五2', UID_W, '王五卡')['ok']
    ps.save('刷卡王五2', ['nfc', 'face'], rule='all', enforce_enrolled=False)
    host3 = QWidget()
    dlg3 = mw.MfaSessionDialog(
        host3, '刷卡王五2', env['service'], store, env['cm'],
        pre_results={'face': {'factor': 'face', 'label': '人脸', 'state': 'pass',
                              'passed': True, 'score': 0.98, 'reason': '人脸已通过'}},
        timeout_sec=30.0)
    try:
        dlg3.show()
        qapp.processEvents()
        nc3 = dlg3._card_widgets['nfc']['nfc_panel']
        em3 = []
        dlg3.verified.connect(em3.append)
        # 模拟外接读卡器后台感应完成回调（非手动输入）
        nc3._on_read_done({'ok': True, 'uid': UID_W, 'card_kind': 'iso14443', 'backend': 'pcsc'})
        qapp.processEvents()
        assert dlg3.result() == 1 and len(em3) == 1
    finally:
        dlg3.close()
        dlg3.deleteLater()
        host3.close()
        host3.deleteLater()
        _flush_qt_deletes(qapp)


# ---------------------------------------------------------------------------
# 7. Web 严格 CSP 与 NFC UI 静态契约
# ---------------------------------------------------------------------------

def test_web_mfa_html_and_js_contract():
    root = Path(__file__).resolve().parents[1]
    html = (root / 'web_admin' / 'templates' / 'features.html').read_text(encoding='utf-8')
    js = (root / 'web_admin' / 'static' / 'js' / 'pages' / 'mfa_admin.js').read_text(encoding='utf-8')

    assert 'data-mfa-tab="nfc"' in html and 'id="mfaTabNfc"' in html
    assert 'id="mfaNfcUidInput"' in html and 'id="mfaNfcBoundList"' in html and 'id="mfaVerifyNfcBtn"' in html
    assert "nfc: 'mfaTabNfc'" in js
    assert '内联' in js.splitlines()[0] or 'script-src' in js.splitlines()[0]

    # Web 声纹 WAV 导入保留；边缘声纹无导入入口（由前面的源码检查保证）
    assert 'id="mfaVoiceFileInput"' in html and 'id="mfaVerifyVoiceFile"' in html

    # 指纹手型选指：左右手切换 + 五指指尖可点击，并与精确下拉框联动
    assert 'id="mfaFpHandStage"' in html and 'data-hand="right"' in html
    assert 'id="mfaFpHandLeft"' in html and 'id="mfaFpHandRight"' in html
    for _finger in ('thumb', 'index', 'middle', 'ring', 'little'):
        assert f'data-fp-finger="{_finger}"' in html
    assert 'function bindFpHandPicker' in js and 'function syncFpHandPicker' in js
    assert 'function setFpHand' in js and 'function selectFpSlot' in js

    # 多因子卡片区域内零内联事件属性
    i0 = html.index('id="mfaAdminCard"')
    i1 = html.index('id="sampleGuideModal"')
    block = html[i0:i1]
    inline_ev = re.findall(r'\son[a-z]+\s*=', block, flags=re.IGNORECASE)
    assert inline_ev == []

    # JS 中所有 $('xxx') 字面 id 均能在 HTML 找到（动态生成的 mfaCb_xxx 复选框除外）
    ids = set(re.findall(r"\$\('([A-Za-z0-9_]+)'\)", js))
    for x in sorted(ids):
        if x.startswith('mfaCb_'):
            continue
        assert f'id="{x}"' in html, f'JS 引用了不存在的 DOM id: {x}'
