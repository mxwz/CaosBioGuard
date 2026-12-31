"""指纹性能优化配置、精确等价性与厂商 SDK 比对回退测试。"""
from __future__ import annotations

import base64
from dataclasses import replace

import numpy as np
from cryptography.fernet import Fernet

from biometrics.engines.fingerprint import FingerprintEngine
from biometrics.fingerprint_perf import load_perf_config
from biometrics.fingerprint_collectors.zkteco_live20r import ZKTecoLive20RDriver
from biometrics.service import BiometricService
from biometrics.store import BioTemplateStore, TemplateCipher
from biometrics.types import BioSample, BioTemplate
from tests.synthetic import fingerprint_image


class _CM:
    def __init__(self, sec):
        self.sec = sec

    def get_section(self, name):
        return dict(self.sec.get(name) or {})


def test_fingerprint_perf_config_defaults_overrides_and_clamp():
    d = load_perf_config(None)
    assert d['fingerprint_fast_quality'] is True
    assert d['fingerprint_fast_compare'] is True
    assert d['fingerprint_watch_release_sec'] == 0.5
    assert d['fingerprint_task_priority'] is True

    cm = _CM({'Biometrics': {
        'fingerprint_fast_quality': 'false',
        'fingerprint_fast_compare': '0',
        'fingerprint_watch_release_sec': '99',
        'fingerprint_task_priority': 'off',
    }})
    c = load_perf_config(cm)
    assert c['fingerprint_fast_quality'] is False
    assert c['fingerprint_fast_compare'] is False
    assert c['fingerprint_watch_release_sec'] == 10.0
    assert c['fingerprint_task_priority'] is False
    bad = load_perf_config(_CM({'Biometrics': {'fingerprint_watch_release_sec': 'abc'}}))
    assert bad['fingerprint_watch_release_sec'] == 0.5


def test_fingerprint_fast_quality_and_compare_exact_equivalence():
    img_a = fingerprint_image(1)
    img_b = fingerprint_image(1, noise=5.0)  # 同源带不同噪声，模拟两次按压
    sa, sb = BioSample.image(img_a), BioSample.image(img_b)
    old = FingerprintEngine(fast_quality=False, fast_compare=False)
    new = FingerprintEngine(fast_quality=True, fast_compare=True)

    ra_old, ta_old = old.quality_and_extract(sa)
    ra_new, ta_new = new.quality_and_extract(sa)
    assert ra_old.passed and ra_new.passed
    assert abs(ra_old.score - ra_new.score) < 1e-9
    assert ta_old is not None and ta_new is not None
    assert np.array_equal(ta_old.arrays['minutiae'], ta_new.arrays['minutiae'])
    assert np.allclose(ta_old.arrays['orient_hist'], ta_new.arrays['orient_hist'])

    rb_old, tb_old = old.quality_and_extract(sb)
    rb_new, tb_new = new.quality_and_extract(sb)
    assert rb_old.passed and rb_new.passed
    assert np.array_equal(tb_old.arrays['minutiae'], tb_new.arrays['minutiae'])
    # 两个方向后端起终点完全相同：分数必须逐位一致（仅浮点误差级别）
    c_old = old.compare(ta_old, tb_old)
    c_new = new.compare(ta_new, tb_new)
    assert abs(c_old - c_new) < 1e-9
    c_old2 = old.compare(ta_old, ta_old)
    c_new2 = new.compare(ta_new, ta_new)
    assert abs(c_old2 - c_new2) < 1e-9


def test_collector_schema_has_match_backend_select():
    drv = ZKTecoLive20RDriver()
    names = {p['name']: p for p in drv.param_schema()}
    assert 'match_backend' in names
    assert names['match_backend']['default'] == 'local'
    vals = {o['value'] for o in names['match_backend']['options']}
    assert {'local', 'sdk'} <= vals
    p = drv.normalize_params({'match_backend': 'sdk', 'unknown': 1})
    assert p['match_backend'] == 'sdk' and 'unknown' not in p
    assert drv.normalize_params({'match_backend': 'evil'})['match_backend'] == 'local'


def test_sdk_match_backend_uses_cached_sdk_template_and_falls_back(tmp_path, monkeypatch):
    from biometrics import fingerprint_sdk as sdk
    key = Fernet.generate_key()
    store = BioTemplateStore(str(tmp_path / 'b.db'), cipher=TemplateCipher(key))
    img = fingerprint_image(2)
    sample = BioSample.image(img)
    probe_engine = FingerprintEngine()
    report, tpl = probe_engine.quality_and_extract(sample)
    assert report.passed and tpl is not None
    tpl.meta['sdk_template_b64'] = base64.b64encode(b'enrolled-sdk-tpl').decode()
    assert store.save('alice', tpl, device_id='admin', backend='model')

    svc = BiometricService(store=store, config_manager=None)
    # 默认 local：结果来自本机算法，不调用 SDK
    monkeypatch.setattr(sdk, 'active_match_backend', lambda: 'local')
    called = {'verify': 0}
    monkeypatch.setattr(sdk, 'verify', lambda a, b: called.__setitem__('verify', called['verify'] + 1) or 900)
    r_local = svc.match_one('fingerprint', sample, device_id='admin', require_liveness=False)
    assert r_local.passed is True
    assert (r_local.details or {}).get('backend') != 'vendor_sdk'
    assert called['verify'] == 0

    # 启用 sdk 且 SDK 可用：走 vendor_sdk；查询/比对用缓存的 sdk 模板
    monkeypatch.setattr(sdk, 'active_match_backend', lambda: 'sdk')
    monkeypatch.setattr(sdk, 'available', lambda: True)
    monkeypatch.setattr(sdk, 'last_error', lambda: '')
    monkeypatch.setattr(sdk, 'extract_from_bgr', lambda _img: b'probe-sdk-tpl')
    seen = []
    monkeypatch.setattr(sdk, 'verify', lambda a, b: (seen.append((a, b)), 800)[1])
    r_sdk = svc.match_one('fingerprint', sample, device_id='admin', require_liveness=False)
    assert r_sdk.passed is True and r_sdk.subject == 'alice'
    assert (r_sdk.details or {}).get('backend') == 'vendor_sdk'
    assert (r_sdk.details or {}).get('sdk_score') == 800
    assert seen == [(b'probe-sdk-tpl', b'enrolled-sdk-tpl')]

    # SDK 不可用：即使选择 sdk 也自动回退本机算法
    monkeypatch.setattr(sdk, 'available', lambda: False)
    monkeypatch.setattr(sdk, 'last_error', lambda: 'missing lib')
    r_fb = svc.match_one('fingerprint', sample, device_id='admin', require_liveness=False)
    assert r_fb.passed is True
    assert (r_fb.details or {}).get('backend') != 'vendor_sdk'


def test_sdk_worker_probe_is_isolated_and_graceful():
    """真实启动隔离工作进程探测：无论当前平台是否可用，都不能抛异常/崩溃主进程。"""
    from biometrics import fingerprint_sdk as sdk
    sdk.reset_backend_for_test()
    try:
        ok = sdk.available()
        assert isinstance(ok, bool)
        assert isinstance(sdk.last_error(), str)
        # 可用性为 False 时，提取/比对调用应快速安全降级而不是崩溃
        if not ok:
            assert sdk.extract_from_gray(b'\x00' * (300 * 400), 300, 400) is None
            assert sdk.verify(b'a', b'b') == -1
    finally:
        sdk.reset_backend_for_test()


def test_sdk_mixed_legacy_pool_falls_back_whole_local(monkeypatch):
    """1:N 候选池混有未缓存 SDK 模板的旧指纹时，整体回退本机算法，不能漏掉旧用户。"""
    from biometrics import fingerprint_sdk as sdk
    svc = BiometricService(store=None, config_manager=None)
    img = fingerprint_image(3)
    report, tpl = svc.registry.resolve('fingerprint').quality_and_extract(BioSample.image(img))
    assert report.passed and tpl is not None
    tpl.meta['sdk_template_b64'] = base64.b64encode(b'alice-sdk').decode()
    legacy = replace(tpl, meta={})
    sample = BioSample.image(img, sdk_template_b64=base64.b64encode(b'probe-sdk').decode())
    monkeypatch.setattr(sdk, 'available', lambda: True)
    calls = []
    monkeypatch.setattr(sdk, 'verify', lambda a, b: calls.append((a, b)) or 900)
    res = svc._match_fingerprint_sdk(sample, None, [('alice', tpl), ('bob', legacy)], None, None)
    assert res is None
    # 发现旧模板后不应再进行任何 SDK 比对（避免只覆盖部分候选池）
    assert calls == []
