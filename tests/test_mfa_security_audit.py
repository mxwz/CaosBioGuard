"""v0.10.29-dev 安全与并发审计回归测试。

锁定本轮审计发现并已修复的真实缺陷：
1. fusion 多后端全部跳过时 ``service.enroll`` 仍报 ok=True，绝不能把原始样本绑到旧模板；
2. ``service.enroll`` 返回 ok=False 但已发生部分写库时必须回滚；纯质量拒绝零写库时不误报回滚；
3. NFC 同卡并发绑定给不同人员（多线程 + 跨 SQLite 连接模拟跨进程）必须严格一卡一人；
4. NFC 读卡互斥锁防止并发打开读卡器抢帧，轮询遇忙立即跳过；
5. 随机口令挑战不能被错误 subject 恶意提前烧掉，且本人正常消费后一次性失效；
6. ``voice_challenge`` 因子在缺失口令文本时拒绝降级为自由声纹比对；
7. 数值设置与阈值校准接口对非数字/NaN/Inf 输入返回 400 JSON 而非 HTML 500；
8. ``PolicyStore.list_all`` 与 ``evaluate_factors`` 对未知/历史因子键免疫 KeyError；
9. 多因子弹窗在 ``any`` 规则且会话预通过结果已满足时自动放行，``all`` 未齐时不误放行。
"""

from __future__ import annotations

import base64
import io
import os
import sqlite3
import threading
import time
import wave

import numpy as np
import pytest
from cryptography.fernet import Fernet
from flask import Flask

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from biometrics import BioSample, BioTemplateStore, BiometricService, build_biometric_registry
from biometrics import mfa as mfa_mod
from biometrics import nfc as nfc_mod
from biometrics import nfc_reader
from biometrics import voice_challenge as vc
from biometrics.capture_store import CaptureRepository
from biometrics.enroll_tx import enroll_with_capture
from biometrics.service import EnrollResult
from biometrics.types import BioTemplate


@pytest.fixture(scope='module')
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp) -> None:
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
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
            return {'token': 'audit-test-token'}

        def get_section(self, name):
            return dict(self.sec.get(name, {}))

        def set_section(self, name, values):
            self.sec.setdefault(name, {}).update(values)

        def get_encryption_key(self):
            return key

    cm = CM()
    store = BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'), config_manager=cm)
    cap_repo = CaptureRepository(str(tmp_path / 'dd' / 'capture_versions.db'), config_manager=cm)
    registry = build_biometric_registry(config_manager=cm)
    service = BiometricService(registry, store, config_manager=cm)

    app = Flask(__name__)
    app.secret_key = 'audit-test-secret'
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


def _mk_tmpl(tag: float, quality: float) -> BioTemplate:
    return BioTemplate(modality='signature', version=1,
                       arrays={'v': np.array([tag, quality], dtype=np.float32)},
                       meta={'tag': tag}, quality=quality)


def _valid_wav_b64(seconds: float = 0.5, sr: int = 16000) -> str:
    pcm = (0.1 * np.sin(2 * np.pi * 440 * np.arange(int(sr * seconds)) / sr) * 32767).astype('<i2')
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return base64.b64encode(buf.getvalue()).decode('ascii')


def _count_rows(db_path: str, table: str, where: str, args: tuple) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute(f'SELECT COUNT(*) FROM {table} WHERE {where}', args).fetchone()[0])
    finally:
        conn.close()


def test_fusion_zero_write_does_not_bind_capture_to_old_template(env):
    store, cap_repo = env['store'], env['cap_repo']
    old_t = _mk_tmpl(1.0, 0.95)
    assert store.save('u_fusion', old_t, device_id='dev1', replace_lower_quality=True, backend='model')
    old_digest = store.get_entry('u_fusion', 'signature', device_id='dev1').template.digest()

    class FakeService:
        def enroll(self, *a, **kw):
            # 模拟 fusion 分支：所有 backend 因质量低于旧模板被跳过，saved_backends=[] 但 ok=True
            return EnrollResult(ok=True, subject='u_fusion', modality='signature', quality=0.5,
                                samples=1, template_bytes=16, issues=[],
                                detail={'backends': [], 'fusion': True, 'saved': True})

    out = enroll_with_capture(FakeService(), store, cap_repo, 'u_fusion', 'signature',
                              [object()], b'raw-bytes', device_id='dev1')
    assert out['ok'] is False and out['code'] == 422 and out['rolled_back'] is False
    assert _count_rows(cap_repo.db_path, 'bio_capture_versions', 'subject=? AND modality=?', ('u_fusion', 'signature')) == 0
    assert store.get_entry('u_fusion', 'signature', device_id='dev1').template.digest() == old_digest


def test_enroll_ok_false_partial_write_rolls_back_and_clean_reject_noop(env):
    store, cap_repo = env['store'], env['cap_repo']
    old_t = _mk_tmpl(1.0, 0.60)
    assert store.save('u_part', old_t, device_id='dev1', replace_lower_quality=True, backend='model')
    old_digest = store.get_entry('u_part', 'signature', device_id='dev1').template.digest()

    class PartialFailService:
        def enroll(self, subject, modality, samples, device_id='dev1', **kw):
            store.save(subject, _mk_tmpl(2.0, 0.95), device_id=device_id,
                       replace_lower_quality=True, backend='model')
            return EnrollResult(ok=False, subject=subject, modality=modality,
                                issues=['第二后端写入异常'], detail={'saved': False})

    out = enroll_with_capture(PartialFailService(), store, cap_repo, 'u_part', 'signature',
                              [object()], b'raw', device_id='dev1')
    assert out['ok'] is False and out['code'] == 500 and out['rolled_back'] is True
    assert store.get_entry('u_part', 'signature', device_id='dev1').template.digest() == old_digest
    assert _count_rows(cap_repo.db_path, 'bio_capture_versions', 'subject=?', ('u_part',)) == 0

    class CleanRejectService:
        def enroll(self, subject, modality, samples, **kw):
            return EnrollResult(ok=False, subject=subject, modality=modality,
                                issues=['质量分 0.20 低于 0.45'])

    out2 = enroll_with_capture(CleanRejectService(), store, cap_repo, 'u_part', 'signature',
                               [object()], b'raw2', device_id='dev1')
    assert out2['ok'] is False and out2['code'] == 422 and out2['rolled_back'] is False
    assert store.get_entry('u_part', 'signature', device_id='dev1').template.digest() == old_digest


def test_nfc_concurrent_bind_and_cross_connection_unique_owner(env):
    store, cap_repo = env['store'], env['cap_repo']
    uid = '04CAFE1234'
    slot = nfc_mod.card_slot_device_id(uid)

    def try_bind(subj):
        return nfc_mod.enroll_nfc_card(
            store, cap_repo, subj, [BioSample('nfc', {'uid': uid})], require_capture=True)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = [ex.submit(try_bind, '并发甲' if i % 2 == 0 else '并发乙') for i in range(24)]
        outs = [f.result() for f in futs]
    ok_subjects = {('并发甲' if i % 2 == 0 else '并发乙') for i, o in enumerate(outs) if o['ok']}
    assert len(ok_subjects) == 1, f'一卡只能归属一人（本人幂等重绑允许，禁止出现两人均成功）: {ok_subjects}'
    assert all(o['code'] == 409 for o in outs if not o['ok'])

    n_rows = _count_rows(store.db_path, 'bio_templates', 'modality=? AND device_id=?', ('nfc', slot))
    assert n_rows == 1
    cnt_a = len(nfc_mod.list_nfc_cards(store, '并发甲'))
    cnt_b = len(nfc_mod.list_nfc_cards(store, '并发乙'))
    assert (cnt_a == 1 and cnt_b == 0) or (cnt_a == 0 and cnt_b == 1)

    # 跨连接（等价跨进程绕过 Python 锁）直接 INSERT 同卡槽必须被部分唯一索引拒绝
    conn = sqlite3.connect(store.db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                'INSERT INTO bio_templates (subject, modality, device_id, backend, template, digest, '
                'created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)',
                ('另一个进程的人', 'nfc', slot, 'model', b'x', 'd', time.time(), time.time()),
            )
        conn.rollback()
    finally:
        conn.close()


def test_nfc_reader_mutex_serializes_and_poll_skips_when_busy(monkeypatch):
    active = {'now': 0, 'max': 0, 'calls': 0}
    mu = threading.Lock()

    def slow_read(timeout, reader_name):
        with mu:
            active['now'] += 1
            active['calls'] += 1
            active['max'] = max(active['max'], active['now'])
        time.sleep(0.35)
        with mu:
            active['now'] -= 1
        return {'ok': True, 'uid': '04A31234', 'backend': 'pcsc'}

    monkeypatch.setattr(nfc_reader, '_read_pcsc_once', slow_read)
    results = []
    t1 = threading.Thread(target=lambda: results.append(
        nfc_reader.read_card_once(timeout_sec=1.0, backend='pcsc')), daemon=True)
    t1.start()
    time.sleep(0.06)  # 确保 t1 已进入慢速读卡并持有锁

    t0 = time.monotonic()
    r_busy = nfc_reader.read_card_once(timeout_sec=0, backend='pcsc')
    elapsed = time.monotonic() - t0
    assert r_busy['ok'] is False and r_busy['error_code'] == 'reader_busy'
    assert elapsed < 0.2, f'轮询遇忙未立即返回，耗时 {elapsed:.3f}s'

    r_second = nfc_reader.read_card_once(timeout_sec=1.0, backend='pcsc')
    t1.join(timeout=2.0)
    assert r_second['ok'] is True and len(results) == 1 and results[0]['ok'] is True
    assert active['max'] == 1 and active['calls'] == 2, f'读卡硬件被并发进入: {active}'


def test_challenge_wrong_subject_cannot_burn_challenge(env, monkeypatch):
    client = env['client']
    r_issue = client.post('/api/biometrics/voice/challenge', json={'subject': '受害者甲', 'length': 6})
    assert r_issue.status_code == 200
    d = r_issue.get_json()['data']
    cid = d['challenge_id']

    # 避免真实音频推理，仅观测口令消费边界（subject 不匹配在 evaluate 之前即拦截）
    monkeypatch.setattr(mfa_mod, 'evaluate_factors', lambda *a, **kw: {
        'configured': True, 'passed': True, 'done': True, 'missing': [],
        'results': {}, 'reason': 'mocked',
    })
    fake_audio = _valid_wav_b64()

    r_burn = client.post('/api/biometrics/verify/mfa', json={
        'subject': '攻击者乙', 'challenge_id': cid,
        'override_policy': {'factors': ['voice_challenge'], 'rule': 'all'},
        'samples': {'voice_challenge': {'audio_base64': fake_audio}},
    })
    assert r_burn.status_code == 409 and '其他人员' in r_burn.get_json()['error']

    # 受害者本人的原口令未被烧掉，仍可正常消费一次
    r_ok = client.post('/api/biometrics/verify/mfa', json={
        'subject': '受害者甲', 'challenge_id': cid,
        'override_policy': {'factors': ['voice_challenge'], 'rule': 'all'},
        'samples': {'voice_challenge': {'audio_base64': fake_audio}},
    })
    assert r_ok.status_code == 200 and r_ok.get_json()['data']['passed'] is True

    # 消费后重放同一 challenge_id 立即失效
    r_replay = client.post('/api/biometrics/verify/mfa', json={
        'subject': '受害者甲', 'challenge_id': cid,
        'override_policy': {'factors': ['voice_challenge'], 'rule': 'all'},
        'samples': {'voice_challenge': {'audio_base64': fake_audio}},
    })
    assert r_replay.status_code == 409 and '已使用' in r_replay.get_json()['error']


def test_voice_challenge_factor_never_degrades_without_digits(env, monkeypatch):
    def forbidden(*a, **kw):
        raise AssertionError('缺少 challenge_digits 时绝不能调用 verify_voice_factor')

    monkeypatch.setattr(vc, 'verify_voice_factor', forbidden)
    sample = BioSample.audio(np.zeros(1600, dtype=np.float32), 16000)
    out = mfa_mod.evaluate_factors(
        env['service'], env['store'], 'u_vc', {'voice_challenge': sample},
        policy={'configured': True, 'enabled': True, 'rule': 'all', 'factors': ['voice_challenge']},
        challenge_digits=None,
    )
    assert out['passed'] is False and out['done'] is True
    r = out['results']['voice_challenge']
    assert r['passed'] is False and r['state'] == 'fail' and '防回放' in r['reason']


def test_numeric_inputs_return_400_json(env):
    client = env['client']
    for body in (
        {'voice_threshold': 'abc'}, {'voice_threshold': 'nan'}, {'voice_threshold': 'inf'},
        {'content_threshold': 'bad'}, {'challenge_length': 'xyz'},
    ):
        r = client.post('/api/biometrics/settings/voice', json=body)
        assert r.status_code == 400 and r.get_json()['status'] == 'error', (body, r.status_code, r.data[:80])
    assert 'Biometrics' not in env['cm'].sec or not env['cm'].sec['Biometrics']

    for body in (
        {'target_far': 'bad', 'genuine_scores': [0.9], 'impostor_scores': [0.1]},
        {'target_far': 'nan', 'genuine_scores': [0.9], 'impostor_scores': [0.1]},
        {'genuine_scores': ['x'], 'impostor_scores': [0.1]},
        {'genuine_scores': [0.9], 'impostor_scores': []},
        {'genuine_scores': list(range(60000)), 'impostor_scores': [0.1]},
    ):
        r = client.post('/api/biometrics/voice/calibrate', json=body)
        assert r.status_code == 400 and r.get_json()['status'] == 'error', (str(body)[:60], r.status_code)

    r_ok = client.post('/api/biometrics/voice/calibrate', json={
        'genuine_scores': [0.92, 0.88, 0.9], 'impostor_scores': [0.2, 0.3, 0.25],
    })
    assert r_ok.status_code == 200 and r_ok.get_json()['status'] == 'ok'


def test_policy_unknown_factor_keys_are_filtered_and_safe(env):
    store = env['store']
    ps = mfa_mod.PolicyStore(store)
    ps.save('u_pol', ['signature'], rule='all', enforce_enrolled=False)
    with store._lock, store._conn() as conn:
        conn.execute(
            "UPDATE bio_auth_policies SET factors_json='[\"signature\", \"legacy_x\"]' WHERE subject=?",
            ('u_pol',),
        )
        conn.commit()
    row = next(p for p in ps.list_all() if p['subject'] == 'u_pol')
    assert row['factors'] == ['signature']

    out = mfa_mod.evaluate_factors(
        env['service'], store, 'u_pol', {},
        policy={'configured': True, 'enabled': True, 'rule': 'all', 'factors': ['signature', 'legacy_x']},
    )
    assert out['factors'] == ['signature'] and out['missing'] == ['signature']

    out2 = mfa_mod.evaluate_factors(
        env['service'], store, 'u_pol', {},
        policy={'configured': True, 'enabled': True, 'factors': ['only_unknown']},
    )
    assert out2['configured'] is False and out2['passed'] is False


def test_mfa_dialog_pre_results_any_auto_pass_all_waits(qapp, env):
    from PySide6.QtWidgets import QDialog, QWidget
    from sideUI.terminal import mfa_widgets as mw

    store, cm = env['store'], env['cm']
    mfa_mod.PolicyStore(store).save('u_any', ['face', 'signature'], rule='any', enforce_enrolled=False)
    host = QWidget()
    dlg = mw.MfaSessionDialog(
        host, 'u_any', env['service'], store, cm,
        pre_results={'face': {'factor': 'face', 'label': '人脸', 'passed': True, 'score': 0.93}},
        timeout_sec=30.0,
    )
    em = []
    dlg.verified.connect(em.append)
    dlg.show()
    deadline = time.time() + 1.5
    while not em and time.time() < deadline:
        qapp.processEvents()
        time.sleep(0.02)
    assert len(em) == 1 and em[0]['subject'] == 'u_any'
    assert 'face' in em[0]['results']
    assert dlg.result() == QDialog.DialogCode.Accepted
    assert not dlg._tick_timer.isActive()
    dlg.close()
    dlg.deleteLater()
    host.deleteLater()
    _flush_qt(qapp)

    # all 规则只有人脸、还差 NFC：绝不自动放行
    mfa_mod.PolicyStore(store).save('u_all', ['face', 'nfc'], rule='all', enforce_enrolled=False)
    host2 = QWidget()
    dlg2 = mw.MfaSessionDialog(
        host2, 'u_all', env['service'], store, cm,
        pre_results={'face': {'factor': 'face', 'label': '人脸', 'passed': True, 'score': 0.93}},
        timeout_sec=30.0,
    )
    em2 = []
    dlg2.verified.connect(em2.append)
    dlg2.show()
    for _ in range(10):
        qapp.processEvents()
        time.sleep(0.02)
    assert em2 == [] and dlg2.result() == 0 and dlg2._tick_timer.isActive()
    dlg2.close()
    dlg2.deleteLater()
    host2.deleteLater()
    _flush_qt(qapp)
