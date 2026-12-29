"""多因子策略、声纹口令挑战、声纹嵌入区分度与 enroll 原子回滚的离线回归测试。

全部使用合成数据与模型自身分布采样，不依赖网络、外部 TTS 文件或麦克风硬件。
"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import tempfile
import wave
from pathlib import Path

import cv2
import numpy as np
import pytest
from flask import Flask

from biometrics import BioSample, BioTemplateStore, BiometricService, build_biometric_registry
from biometrics.capture_store import CaptureRepository
from biometrics.enroll_tx import enroll_with_capture
from biometrics.engines.voiceprint import VOICE_BACKEND_V2, VoiceprintEngine
from biometrics.fusion import evaluate_thresholds
from biometrics.mfa import PolicyStore, evaluate_factors, factor_catalog
from biometrics import voice_challenge as vc
from tests import synthetic


def _wav_bytes(wav: np.ndarray, sr: int = 16000) -> bytes:
    pcm = np.clip(wav, -1.0, 1.0)
    pcm16 = (pcm * 32767.0).astype('<i2')
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sr))
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _b64_wav(wav: np.ndarray, sr: int = 16000) -> str:
    return base64.b64encode(_wav_bytes(wav, sr)).decode('ascii')


def _voice_sample(seed: int, speaker: int, seconds: float = 2.2) -> BioSample:
    return BioSample.audio(synthetic.voice_wave(seed, speaker=speaker, seconds=seconds), 16000)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '1')
    # 注入固定 Fernet key，保证允许加密的临时环境密钥一致
    from cryptography.fernet import Fernet
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', Fernet.generate_key().decode())
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', key)

    class CM:
        def __init__(self):
            self.sec = {}

        def get_web_admin_config(self):
            return {'token': 'mfa-test-token'}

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
    app.secret_key = 'test-secret'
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


# ---------------------------------------------------------------------------
# 1. 声纹 v2 嵌入区分度与旧模板隔离
# ---------------------------------------------------------------------------

def test_voiceprint_v2_discrimination_and_legacy_isolation(env):
    engine = VoiceprintEngine()
    t_probe = engine.extract(_voice_sample(1, 1))
    assert t_probe.meta['feature_backend'] == VOICE_BACKEND_V2 and t_probe.version == 2
    # 跨周期/跨基频合成音高差异明显的说话人（speaker 1/2/3 vs 5/6/7）可清晰区分
    pairs_spk = [1, 2, 3]
    same_scores, diff_scores = [], []
    for sp in pairs_spk:
        a = engine.extract(_voice_sample(10 + sp, sp))
        b = engine.extract(_voice_sample(20 + sp, sp))
        same_scores.append(engine.compare(a, b))
        for other in (5, 6, 7):
            c = engine.extract(_voice_sample(30 + other, other))
            diff_scores.append(engine.compare(a, c))
    ev = evaluate_thresholds(same_scores, diff_scores)
    assert ev['eer'] < 0.05, f'声纹同人/异人应当可区分: {ev["eer"]}'
    thr = engine.threshold
    assert all(s >= thr for s in same_scores)
    assert sum(1 for s in diff_scores if s >= thr) / len(diff_scores) < 0.05

    # 1:N 检索：通过带 HybridEngine 的 service 存储与检索（验证 backend='model' 路由列一致）
    assert env['service'].enroll('声纹人A', 'voiceprint', [_voice_sample(5, 1)], device_id='WEB').ok
    v1n = env['service'].match_one('voiceprint', _voice_sample(6, 1), device_id=None,
                                  require_liveness=False)
    assert v1n.passed and v1n.subject == '声纹人A'
    # 聚合多个样本后 version/feature_backend 仍保留（基类 aggregate 会丢 meta）
    agg = engine.aggregate([engine.extract(_voice_sample(40, 2)), engine.extract(_voice_sample(41, 2))])
    assert agg.meta['vp_version'] == 2 and agg.meta['feature_backend'] == VOICE_BACKEND_V2

    # 旧版模板与新模板不混比（即使塞回 v2 的向量形状也返回 0）
    legacy = engine.extract(_voice_sample(1, 1))
    legacy.meta = {'backend': 'model'}  # 模拟经 HybridEngine 保存的旧版模板（无 vp_version）
    assert engine.compare(engine.extract(_voice_sample(2, 1)), legacy) == 0.0


# ---------------------------------------------------------------------------
# 2. enroll 原子回滚
# ---------------------------------------------------------------------------

def _enroll_palm(env, subject='原子测试', device_id='WEB', seed=1):
    s = BioSample.image(synthetic.palmprint_image(seed))
    raw = f'raw-image-bytes-{seed}'.encode() * 10
    return enroll_with_capture(
        env['service'], env['store'], env['cap_repo'], subject, 'palmprint',
        [s], raw, device_id=device_id, min_quality=0.1,
    )


def _all_template_rows(store, subject, modality):
    with store._conn() as conn:
        return [dict(r) for r in conn.execute(
            'SELECT * FROM bio_templates WHERE subject=? AND modality=? ORDER BY device_id, backend',
            (subject, modality),
        ).fetchall()]


def _all_capture_rows(cap_repo, subject, modality):
    with cap_repo._conn() as conn:
        return [dict(r) for r in conn.execute(
            'SELECT * FROM bio_capture_versions WHERE subject=? AND modality=? ORDER BY device_id, version',
            (subject, modality),
        ).fetchall()]


def test_atomic_rollback_when_no_previous_template(env, monkeypatch):
    cap_repo = env['cap_repo']

    def fail_after_commit(subject, modality, image_bytes, template, device_id='admin', **kw):
        # 模拟最恶劣情况：save_capture 内部已 commit 新行，随后读取校验抛错
        real_save.__globals__  # noqa: B018
        raise RuntimeError('模拟 get_version 读取失败')

    real_save = cap_repo.save_capture

    def real_then_raise(subject, modality, image_bytes, template, device_id='admin', **kw):
        real_save(subject, modality, image_bytes, template, device_id=device_id, **kw)
        raise RuntimeError('模拟 commit 后 get_version 返回 None')

    monkeypatch.setattr(cap_repo, 'save_capture', real_then_raise)
    out = _enroll_palm(env)
    assert out['ok'] is False and out['code'] == 500 and out['rolled_back'] is True
    assert '已回滚' in out['error']
    assert _all_template_rows(env['store'], '原子测试', 'palmprint') == []
    assert _all_capture_rows(cap_repo, '原子测试', 'palmprint') == []


def test_atomic_rollback_restores_higher_quality_and_multiple_backends_and_capture(env, monkeypatch):
    store, cap_repo = env['store'], env['cap_repo']
    # 预置两个不同 backend 的旧模板（含一个更高质量）和激活采集版本
    s = BioSample.image(synthetic.palmprint_image(1))
    eng = env['registry'].resolve('palmprint')
    t_hi = eng.extract(s)
    t_hi.quality = 0.99
    t_lo = eng.extract(s)
    t_lo.quality = 0.55
    t_hi.meta['backend'] = 'vendor-sdk'
    store.save('张三', t_hi, device_id='WEB', backend='vendor-sdk', replace_lower_quality=False)
    store.save('张三', t_lo, device_id='WEB', backend='model', replace_lower_quality=False)
    cap_repo.save_capture('张三', 'palmprint', b'ORIGINAL-CAPTURE-BYTES', t_hi,
                          device_id='WEB', image_mime='image/png')

    before_t = _all_template_rows(store, '张三', 'palmprint')
    before_c = _all_capture_rows(cap_repo, '张三', 'palmprint')
    assert len(before_t) == 2 and len(before_c) == 1

    real_save = cap_repo.save_capture

    def real_then_raise(subject, modality, image_bytes, template, device_id='admin', **kw):
        real_save(subject, modality, image_bytes, template, device_id=device_id, **kw)
        raise RuntimeError('模拟 commit 后读取版本失败')

    monkeypatch.setattr(cap_repo, 'save_capture', real_then_raise)
    # 用更高分新样本触发覆盖旧 model 模板（写出不同 backend 或覆盖原 backend 行）
    out = enroll_with_capture(
        env['service'], store, cap_repo, '张三', 'palmprint',
        [BioSample.image(synthetic.palmprint_image(42))], b'NEW-CAPTURE',
        device_id='WEB', min_quality=0.1, replace_lower_quality=True,
    )
    assert out['ok'] is False and out['code'] == 500 and out['rolled_back'] is True
    after_t = _all_template_rows(store, '张三', 'palmprint')
    after_c = _all_capture_rows(cap_repo, '张三', 'palmprint')
    assert after_t == before_t, '模板行（含 id/密文/digest/quality/backend）必须逐字节恢复'
    assert after_c == before_c, '采集版本行（含激活态与密文）必须逐字节恢复'
    active = cap_repo.active_version('张三', 'palmprint', 'WEB')
    assert active is not None and active.image_bytes == b'ORIGINAL-CAPTURE-BYTES'


def test_http_enroll_rollback_and_success_contract(env, monkeypatch):
    # HTTP 层：成功时 200 + capture 版本可查；失败时返回原契约 {'status': 'error', 'error': ...}
    img = synthetic.fingerprint_image(5)
    ok, buf = cv2.imencode('.png', img)
    assert ok
    r = env['client'].post(
        '/api/biometrics/enroll',
        data={'subject': 'http-user', 'modality': 'fingerprint',
              'file': (io.BytesIO(buf.tobytes()), 'fp.png')},
        content_type='multipart/form-data',
    )
    assert r.status_code == 200 and r.get_json()['data']['ok'] is True
    before_t = _all_template_rows(env['store'], 'http-user', 'fingerprint')
    before_c = _all_capture_rows(env['cap_repo'], 'http-user', 'fingerprint')
    assert len(before_t) == 1 and len(before_c) == 1

    # 第二次录入触发 save_capture 抛错 -> 500 且恢复第一次的原模板与原激活样本
    orig_obj = env['cap_repo']

    # blueprint 内部的 capture_repo 闭包变量通过路由函数闭包获取，以便注入故障
    bp_mod_capture = None
    rules = [r_ for r_ in env['app'].url_map.iter_rules() if r_.rule.endswith('/biometrics/enroll')]
    assert rules
    view = env['app'].view_functions[rules[0].endpoint]
    for cell in view.__closure__ or ():
        if hasattr(cell.cell_contents, 'save_capture'):
            bp_mod_capture = cell.cell_contents
            break
    assert bp_mod_capture is not None
    monkeypatch.setattr(bp_mod_capture, 'save_capture',
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError('disk full')))

    img2 = synthetic.fingerprint_image(99)
    _, buf2 = cv2.imencode('.png', img2)
    r2 = env['client'].post(
        '/api/biometrics/enroll',
        data={'subject': 'http-user', 'modality': 'fingerprint',
              'file': (io.BytesIO(buf2.tobytes()), 'fp.png')},
        content_type='multipart/form-data',
    )
    assert r2.status_code == 500
    body = r2.get_json()
    assert body['status'] == 'error' and '已回滚' in body['error']
    assert _all_template_rows(env['store'], 'http-user', 'fingerprint') == before_t
    assert _all_capture_rows(env['cap_repo'], 'http-user', 'fingerprint') == before_c
    assert orig_obj is not None


# ---------------------------------------------------------------------------
# 3. 多因子策略校验、规则、兼容性、声纹挑战绑定
# ---------------------------------------------------------------------------

def _enroll_voice(env, subject, speaker, seed=11):
    return env['service'].enroll(subject, 'voiceprint', [_voice_sample(seed, speaker)], device_id='WEB')


def _enroll_sig(env, subject, seed=1):
    a, img = synthetic.signature_strokes(seed)
    return env['service'].enroll(subject, 'signature', [BioSample.strokes(a, image=img)], device_id='WEB')


def test_policy_validation_and_legacy_default(env):
    ps = PolicyStore(env['store'])
    assert ps.effective('未配置人')['configured'] is False
    out = evaluate_factors(env['service'], env['store'], '未配置人', {})
    assert out['configured'] is False and out['passed'] is False

    with pytest.raises(ValueError):
        ps.save('张三', [], 'all')
    with pytest.raises(ValueError):
        ps.save('张三', ['face', 'not-a-modality'], 'all')
    with pytest.raises(ValueError):
        ps.save('张三', ['voice_challenge', 'voiceprint'], 'all')
    with pytest.raises(ValueError):
        ps.save('张三', ['face'], 'or')
    # 未录入对应模板的人不能被保存为启用策略（防止把自己锁在门外）
    with pytest.raises(ValueError, match='尚未录入'):
        ps.save('张三', ['signature'], 'all')

    # 录入签名后可配置纯签名因子（单因子非人脸）
    assert _enroll_sig(env, '张三').ok
    saved = ps.save('张三', ['signature'], 'all')
    assert saved['factors'] == ['signature'] and saved['enabled'] is True
    assert ps.effective('张三')['configured'] is True
    # 删除策略恢复默认人脸单因子
    assert ps.delete('张三') is True
    assert ps.effective('张三')['configured'] is False


def test_signature_plus_voice_all_and_any_rules(env):
    """声纹模板可正常录入供数字口令使用，但自由朗读 voiceprint 严禁作为认证因子（all/any/脏库均拒绝）。"""
    import json as _json
    _enroll_sig(env, '李四', seed=1)
    _enroll_voice(env, '李四', speaker=2)
    ps = PolicyStore(env['store'])
    a_ok, _ = synthetic.signature_strokes(1)

    # 持久化保存一律拒绝自由朗读声纹（不受 enforce_enrolled / enforce_live_drivers 影响）
    for rule in ('all', 'any'):
        with pytest.raises(ValueError):
            ps.save('李四', ['signature', 'voiceprint'], rule=rule)
        with pytest.raises(ValueError):
            ps.save('李四', ['voiceprint'], rule=rule, enforce_enrolled=False, enforce_live_drivers=False)

    # 模拟数据库被手工塞入旧版自由朗读策略：评估层也 fail-closed，连 pre_results 已通过也不放行
    dirty_pol = {'subject': '李四', 'configured': True, 'enabled': True,
                 'rule': 'all', 'factors': ['signature', 'voiceprint']}
    r_dirty = evaluate_factors(env['service'], env['store'], '李四', {
        'signature': BioSample.strokes(a_ok),
    }, policy=dirty_pol, config_manager=env['cm'],
        pre_results={
            'signature': {'factor': 'signature', 'passed': True, 'score': 0.95},
            'voiceprint': {'factor': 'voiceprint', 'passed': True, 'score': 0.99},
        })
    assert r_dirty['passed'] is False and r_dirty['done'] is True
    assert '数字口令' in r_dirty['reason']

    # 正例：数字口令声纹 voice_challenge 与签名组合策略允许保存（不触发自由朗读禁用）
    saved_vc = ps.save('李四', ['signature', 'voice_challenge'], rule='all')
    assert saved_vc['factors'] == ['signature', 'voice_challenge']


def test_voice_challenge_content_model_and_binding(env, monkeypatch):
    # 纯静音与空口令拒绝
    r_sil = vc.score_content(np.zeros(32000, dtype=np.float32), 16000, '123456')
    assert r_sil['passed'] is False
    assert vc.score_content(np.ones(16000, dtype=np.float32) * 0.2, 16000, '')['passed'] is False

    # 用真实 HMM 模型发射分布合成 6 位口令观测序列 X（不依赖外部 TTS 文件）
    mus, vas, _, _ = vc.load_model()
    rng = np.random.default_rng(7)

    def synth_X(digits):
        S = 8
        feats = []
        for ch in digits:
            d = int(ch)
            for s in range(S):
                # 每状态生成约 5 帧符合该高斯的发射观测
                feats.append(rng.normal(mus[d, s], np.sqrt(vas[d, s]), size=(5, 25)))
        return np.concatenate(feats, axis=0).astype(np.float32), np.array  # noqa

    # 直接测解码层 _viterbi_seg_scores（特征层已由 compress_pauses 单独测过）
    for digits in ('731902', '405821', '918273'):
        X, _ = synth_X(digits)
        ll, pred = vc._viterbi_seg_scores(X, mus, vas, len(digits))
        target_llr = float(np.mean([
            ll[p, int(digits[p])] - max(ll[p, k] for k in range(10) if k != int(digits[p]))
            for p in range(len(digits))
        ]))
        # 换另一组完全不同随机口令（模拟拿录音重放其他挑战）
        other = '2' * len(digits) if digits != '2' * len(digits) else '5' * len(digits)
        other = ''.join(str((int(c) + 3) % 10) for c in digits)
        other_llr = float(np.mean([
            ll[p, int(other[p])] - max(ll[p, k] for k in range(10) if k != int(other[p]))
            for p in range(len(other))
        ]))
        assert target_llr >= -2.6
        assert other_llr < -2.6

    # 核验绑定：录入 speaker=2 声纹；他人 speaker=5 即使口令内容全对也不能通过
    _enroll_voice(env, '王五', speaker=2)
    fake_content_ok = {'passed': True, 'score': -0.5, 'threshold': -2.6, 'reason': ''}
    monkeypatch.setattr(vc, 'score_content', lambda *a, **k: dict(fake_content_ok))
    out_impostor = vc.verify_voice_factor(
        env['service'], env['store'], '王五', _voice_sample(51, speaker=5).data,
        target_digits='123456',
    )
    assert out_impostor['passed'] is False and out_impostor['voice_passed'] is False
    out_owner = vc.verify_voice_factor(
        env['service'], env['store'], '王五', _voice_sample(52, speaker=2).data,
        target_digits='123456',
    )
    assert out_owner['passed'] is True and out_owner['content_passed'] is True

    # 未传口令内容（target_digits=None 是自由声纹模式；target_digits 传但 score_content 不通过时拒绝）
    monkeypatch.setattr(vc, 'score_content', lambda *a, **k: {
        'passed': False, 'score': -8.0, 'threshold': -2.6, 'reason': '口令内容不匹配'})
    out_replay = vc.verify_voice_factor(
        env['service'], env['store'], '王五', _voice_sample(53, speaker=2).data,
        target_digits='654321',
    )
    assert out_replay['passed'] is False and out_replay['reason']


def test_api_permissions_single_use_challenge_and_calibration(env):
    client = env['client']
    # 非管理员登录会话不能修改因子策略或阈值
    with client.session_transaction() as sess:
        sess['user'] = 'normal_user'
    assert client.post('/api/biometrics/policy', json={
        'subject': 'normal_user', 'factors': ['signature'], 'rule': 'all',
    }).status_code == 403
    assert client.post('/api/biometrics/settings/voice', json={'voice_threshold': 0.8}).status_code == 403
    assert client.post('/api/biometrics/voice/calibrate', json={
        'genuine_scores': [0.9], 'impostor_scores': [0.1],
    }).status_code == 403

    # admin session 恢复可用
    with client.session_transaction() as sess:
        sess['user'] = 'admin'
    assert client.post('/api/biometrics/settings/voice', json={'voice_threshold': 0.75}).status_code == 200
    assert env['cm'].get_section('Biometrics')['voiceprint_threshold'] == '0.7500'

    # 可用因子接口：edge 无麦时声纹不可勾选但签名可用
    import biometrics.mfa as mfa_mod
    orig_mic = mfa_mod.probe_mic_cached
    mfa_mod.probe_mic_cached = lambda ttl=5.0: {'ok': False, 'detail': '无麦克风', 'device': '—'}
    try:
        cat = client.get('/api/biometrics/factors?context=edge').get_json()['data']['factors']
        fmap = {f['key']: f for f in cat}
        assert fmap['signature']['selectable'] is True
        assert fmap['voice_challenge']['selectable'] is False
        assert fmap['voice_challenge']['hardware_detail'] == '无麦克风'
    finally:
        mfa_mod.probe_mic_cached = orig_mic

    # 一次性口令：verify/mfa 用同一 challenge_id 第二次提交返回 409
    _enroll_voice(env, '赵六', speaker=4)
    pol_r = client.post('/api/biometrics/policy', json={
        'subject': '赵六', 'factors': ['voice_challenge'], 'rule': 'all',
    })
    assert pol_r.status_code == 200, pol_r.get_data(as_text=True)

    ch = client.post('/api/biometrics/voice/challenge', json={'subject': '赵六'}).get_json()['data']
    assert len(ch['digits']) == 6 and ch['challenge_id']

    import biometrics.voice_challenge as vcm
    orig_sc = vcm.score_content
    vcm.score_content = lambda src, sr=None, target_digits='', content_threshold=-2.6, model_path=None: (
        {'passed': target_digits == ch['digits'], 'score': -0.8 if target_digits == ch['digits'] else -9.0,
         'threshold': content_threshold, 'reason': '' if target_digits == ch['digits'] else '口令不匹配'}
    )
    try:
        wav_b64 = _b64_wav(synthetic.voice_wave(71, speaker=4, seconds=2.5))
        body = {'subject': '赵六', 'challenge_id': ch['challenge_id'],
                'samples': {'voice_challenge': {'audio_base64': wav_b64}}}
        r1 = client.post('/api/biometrics/verify/mfa', json=body)
        assert r1.status_code == 200 and r1.get_json()['data']['passed'] is True
        # 重放同一个 challenge_id + 同一段录音 -> 409 拒绝
        r2 = client.post('/api/biometrics/verify/mfa', json=body)
        assert r2.status_code == 409
    finally:
        vcm.score_content = orig_sc

    # 校准接口基于同人/异人分数直接返回 EER 与推荐阈值，apply=True 落配置
    rc = client.post('/api/biometrics/voice/calibrate', json={
        'genuine_scores': [0.85, 0.88, 0.9, 0.92], 'impostor_scores': [0.2, 0.3, 0.4],
        'apply': True,
    }).get_json()
    assert rc['status'] == 'ok' and rc['data']['calibration']['eer'] == 0.0
    assert rc['data']['applied'] is True
