"""方案 A 签名精度与四通道独立建模回归测试（v0.10.33-dev）。

覆盖：
1. mouse / touchpad / touch / pen 四通道独立归档、互不混样、加密模板持久化；
2. 停顿与总跨度用时解耦（净落笔节奏与笔内速度突出），不误判抬笔休息的人；
3. 逐笔速度剖面单调对齐（sspeed）与旧模板回退兼容；
4. 触屏接触面积（r）仅双端有效时以小权重参与，鼠标/触控板恒不参与；
5. 校准 medoid 参照、离群样本识别提示、2/3 次统一绿灯线与 amber 警告档；
6. 个人化自适应阈值规则与 match_one / 登录 / 跨通道核验链路一致性。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from unittest import mock

import numpy as np
import pytest

from biometrics.engines.signature import (
    INPUT_CHANNELS, SignatureEngine, canonical_input_type,
)
from biometrics.service import BiometricService
from biometrics.signature_workflow import (
    CHANNEL_LABELS, evaluate_signature_candidate, sample_from_signature_dict,
    validate_and_build_signature_bundle,
)
from biometrics.store import BioTemplateStore
from biometrics.types import BioSample, BioTemplate


def _bezier(ctrl, n=160):
    ctrl = np.asarray(ctrl, dtype=np.float64)
    t = np.linspace(0.0, 1.0, n)[:, None]
    return ((1 - t) ** 3 * ctrl[0] + 3 * (1 - t) ** 2 * t * ctrl[1]
            + 3 * (1 - t) * t ** 2 * ctrl[2] + t ** 3 * ctrl[3])


def hand_strokes(style: int = 2, variant: int = 0, input_type: str = 'mouse',
                 tempo: float = 1.0, aspect_bias: float = 1.0):
    """与 test_signature_flow 同分布的带自然形变模拟签名（自包含辅助函数）。"""
    srng = np.random.default_rng(1000 + style * 37)
    count = 3 + (style % 3)
    base_strokes = []
    for s in range(count):
        x0 = 90 + s * (820 / max(count, 1)) + srng.uniform(-25, 25)
        y0 = srng.uniform(70, 290)
        dx = srng.uniform(130, 260)
        dy = srng.uniform(-110, 110)
        base_strokes.append(np.array([
            (x0, y0),
            (x0 + dx * 0.3, y0 + srng.uniform(-140, 140)),
            (x0 + dx * 0.7, y0 + srng.uniform(-140, 140)),
            (x0 + dx, y0 + dy),
        ]))

    vr = np.random.default_rng(style * 10007 + variant * 131 + 17)
    angle = math.radians(vr.normal(0, 2.8))
    slant = vr.normal(0, 0.045)
    sx = vr.uniform(0.92, 1.08) * aspect_bias
    sy = vr.uniform(0.92, 1.08)
    rot = np.array([[math.cos(angle), -math.sin(angle)],
                    [math.sin(angle), math.cos(angle)]])
    hz = {'mouse': 95.0, 'touch': 60.0, 'pen': 133.0}.get(input_type, 90.0)
    if input_type == 'touch':
        tempo *= 1.18
    elif input_type == 'pen':
        tempo *= 0.94
    phase0 = vr.uniform(0, 6.28)

    pts = []
    t = 0.0
    for s_idx, base in enumerate(base_strokes):
        jittered = base.copy()
        jittered[:, 0] *= sx
        jittered[:, 1] *= sy
        jittered[:, 1] += jittered[:, 0] * slant * 0.25
        jittered += vr.normal(0, 11.0, jittered.shape)
        dense = _bezier(jittered) @ rot.T
        seg_len = float(np.linalg.norm(np.diff(dense, axis=0), axis=1).sum())
        dur = max(0.16, (0.20 + seg_len / 2100.0) * tempo * vr.uniform(0.88, 1.12))
        n = max(12, int(dur * hz * vr.uniform(0.92, 1.08)))
        u = np.linspace(0, 1, n)
        u_param = np.clip(u + 0.06 * math.sin(phase0 + s_idx) * np.sin(np.pi * u), 0, 1)
        dist = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(dense, axis=0), axis=1))]
        target = u_param * dist[-1]
        xx = np.interp(target, dist, dense[:, 0])
        yy = np.interp(target, dist, dense[:, 1])
        for i in range(n):
            t += dur / n
            item = {'x': float(xx[i]), 'y': float(yy[i]), 't': round(t, 4), 'stroke': s_idx}
            if input_type == 'pen':
                item['pressure'] = float(np.clip(0.45 + 0.28 * math.sin(u[i] * math.pi)
                                                 + vr.normal(0, 0.05), 0.05, 0.95))
            pts.append(item)
        if s_idx < count - 1:
            t += max(0.02, float(vr.normal(0.13 * tempo, 0.03)))

    arr = np.array([[p['x'], p['y']] for p in pts])
    mn = arr.min(axis=0)
    span = arr.max(axis=0) - mn
    scale = min(820.0 / max(float(span[0]), 1.0), 300.0 / max(float(span[1]), 1.0))
    for p in pts:
        p['x'] = round(float((p['x'] - mn[0]) * scale + 90), 3)
        p['y'] = round(float((p['y'] - mn[1]) * scale + 50), 3)
    return pts


def signature_sample(style=2, variant=0, input_type='mouse', **kw):
    return BioSample.strokes(hand_strokes(style, variant, input_type, **kw),
                             input_type=input_type, t_unit='s')


def sample_dict(style=2, variant=0, input_type='mouse', **kw):
    return {'strokes': hand_strokes(style, variant, input_type, **kw),
            'input_type': input_type, 't_unit': 's', 'canvas_w': 1000, 'canvas_h': 400}


def _test_config(tmp_path):
    from cryptography.fernet import Fernet
    key = Fernet.generate_key().decode()

    class _Cfg:
        def __init__(self, base):
            self.base = Path(base)

        def get_encryption_key(self):
            return key

        def get_section(self, section):
            return {}

        def get_web_admin_config(self):
            return {}

    return _Cfg(tmp_path)


def _ch_dict(style=2, variant=0, channel='touchpad', **kw):
    """构造指定归档通道的样本字典（touchpad 在浏览器里表现为 mouse 轨迹，但显式标注通道）。"""
    base_type = 'mouse' if channel == 'touchpad' else channel
    d = sample_dict(style, variant, base_type, **kw)
    d['input_type'] = channel
    for p in d['strokes']:
        p['input_type'] = channel
    return d


def _service_with_store(tmp_path):
    cfg = _test_config(tmp_path)
    (tmp_path / 'dd').mkdir(parents=True, exist_ok=True)
    store = BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'), config_manager=cfg)
    service = BiometricService(store=store, config_manager=cfg)
    return service, store, cfg


class TestFourChannels:
    def test_touchpad_canonical_and_labels(self):
        assert canonical_input_type('touchpad') == 'touchpad'
        assert canonical_input_type('trackpad') == 'touchpad'
        assert canonical_input_type('mouse') == 'mouse'
        assert tuple(INPUT_CHANNELS) == ('mouse', 'touchpad', 'touch', 'pen')
        assert CHANNEL_LABELS['mouse'] == '鼠标'
        assert CHANNEL_LABELS['touchpad'] == '触控板'

    def test_multichannel_bundle_and_encrypted_store_routing(self, tmp_path):
        bundle = {
            'policy': 'smart',
            'channels': {
                'mouse': [_ch_dict(2, v, 'mouse') for v in range(3)],
                'touchpad': [_ch_dict(2, v + 10, 'touchpad') for v in range(3)],
            },
        }
        samples, summary = validate_and_build_signature_bundle(bundle)
        assert len(samples) == 6
        assert summary['channels']['mouse']['count'] == 3
        assert summary['channels']['touchpad']['count'] == 3
        tp_samples = [s for s in samples if (s.meta or {}).get('input_type') == 'touchpad']
        assert len(tp_samples) == 3

        service, store, cfg = _service_with_store(tmp_path)
        res = service.enroll('bob', 'signature', samples, device_id='admin',
                             min_samples=1, replace_lower_quality=True)
        assert res.ok, res.issues

        # 重新打开同一加密 SQLite 磁盘文件，验证 touchpad 通道独立持久化
        store2 = BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'), config_manager=cfg)
        saved = store2.load('bob', 'signature')
        assert saved is not None
        assert saved.meta['channels']['mouse']['count'] == 3
        assert saved.meta['channels']['touchpad']['count'] == 3

        eng = SignatureEngine()
        tp_probe = eng.extract(sample_from_signature_dict(_ch_dict(2, 22, 'touchpad')))
        det_tp = eng.compare_detail(tp_probe, saved)
        assert det_tp['matched_channel'] == 'touchpad' and det_tp['cross_channel'] is False
        assert det_tp['score'] >= 0.60

        m_probe = eng.extract(sample_from_signature_dict(_ch_dict(2, 22, 'mouse')))
        det_m = eng.compare_detail(m_probe, saved)
        assert det_m['matched_channel'] == 'mouse' and det_m['cross_channel'] is False

        # 未录入 pen 基准：跨通道参考比对且绝不启用个人化放宽
        pen_probe = eng.extract(signature_sample(2, 33, 'pen'))
        det_pen = eng.compare_detail(pen_probe, saved)
        assert det_pen['cross_channel'] is True
        assert eng.personal_threshold(saved, 0.60, allow_relax=False) == 0.60

    def test_bundle_rejects_channel_label_mismatch(self):
        bad = {'policy': 'smart', 'channels': {
            'touchpad': [_ch_dict(2, 0, 'mouse'), _ch_dict(2, 1, 'mouse')]
        }}
        # _ch_dict channel='mouse' 所有点与顶层均为 mouse，放进 touchpad 通道应拒绝
        with pytest.raises(ValueError):
            validate_and_build_signature_bundle(bad)


class TestPauseAndStrokeSpeed:
    def test_stroke_pause_stretch_does_not_crush_identity_score(self):
        eng = SignatureEngine()
        ref = eng.extract(signature_sample(2, 0, 'mouse'))
        base = hand_strokes(2, 0, 'mouse')
        pts = []
        shift = 0.0
        prev_sid = base[0]['stroke']
        for p in base:
            sid = p['stroke']
            if sid != prev_sid:
                shift += 20.0  # 每笔之间抬笔停 20 秒去想下一笔怎么写
                prev_sid = sid
            q = dict(p, t=p['t'] + shift)
            pts.append(q)
        slow_t = eng.extract(BioSample.strokes(pts, input_type='mouse'))
        detail = eng.compare_detail(slow_t, ref)
        # 旧版仅拉长停顿时 rhythm 掉到 0.47、总分 0.852；停顿解耦后应保持 >=0.88
        assert detail['score'] >= 0.88
        assert detail['rhythm_score'] >= 0.70
        # 反馈文案不再拿墙钟总跨度误指责“书写速度偏慢/偏快”
        assert not any(('偏慢' in t or '偏快' in t) for t in detail['feedback'])

    def test_sspeed_matrix_persisted_and_legacy_fallback_works(self):
        eng = SignatureEngine()
        ts = [eng.extract(signature_sample(2, v, 'mouse')) for v in range(3)]
        for t in ts:
            s_arr = t.arrays.get('mouse__0__sspeed')
            assert s_arr is not None and s_arr.ndim == 2 and s_arr.shape[1] == 16

        agg = eng.aggregate(ts)
        decoded = BioTemplate.decode(agg.encode())
        groups = eng._v3_groups(decoded)
        assert len(groups['mouse']) == 3
        assert all('sspeed' in ex for ex in groups['mouse'])

        # 模拟旧模板无 sspeed：从解码模板去掉 sspeed 键后仍能正常比对
        legacy_arr = {k: v for k, v in decoded.arrays.items() if not k.endswith('__sspeed')}
        legacy_t = BioTemplate(modality='signature', version=3, arrays=legacy_arr,
                               meta=decoded.meta, quality=decoded.quality)
        det = eng.compare_detail(ts[0], legacy_t)
        assert 0.0 <= det['score'] <= 1.0


class TestTouchArea:
    @staticmethod
    def _touch_r_dict(vary: bool, variant: int = 0):
        d = sample_dict(2, variant, 'touch')
        for i, p in enumerate(d['strokes']):
            p['r'] = (22.0 + 5.0 * math.sin(i * 0.07)) if vary else 22.0
        return d

    def test_area_only_used_when_both_sides_valid_and_touch_channel(self):
        eng = SignatureEngine()
        vary_t = eng.extract(sample_from_signature_dict(self._touch_r_dict(True, 0)))
        vary_t2 = eng.extract(sample_from_signature_dict(self._touch_r_dict(True, 1)))
        flat_t = eng.extract(sample_from_signature_dict(self._touch_r_dict(False, 0)))
        assert 'touch__0__area' in vary_t.arrays
        assert 'touch__0__area' not in flat_t.arrays  # 恒定占位半径不参与

        d_both = eng.compare_detail(vary_t, vary_t2)
        assert d_both['area_score'] is not None
        d_one = eng.compare_detail(vary_t, flat_t)
        assert d_one['area_score'] is None  # 仅单端有效时不启用

        # 即使 mouse / touchpad 点里带了 r 字段也不产生 area 特征
        m = _ch_dict(2, 0, 'touchpad')
        for p in m['strokes']:
            p['r'] = 25.0
        tm = eng.extract(sample_from_signature_dict(m))
        assert not any(k.endswith('__area') for k in tm.arrays)


class TestCalibrationGatesAndMedoid:
    @staticmethod
    def _run_with_pair_map(pair_map, ex0, ex1, cand):
        eng = SignatureEngine()
        orig_extract = SignatureEngine.extract
        tmpl_idx = {}

        def fake_extract(self, s):
            t = orig_extract(self, s)
            tmpl_idx[id(t)] = 0 if s is ex0 else (1 if s is ex1 else 2)
            return t

        def fake_cmp(self, a, b):
            ia = tmpl_idx.get(id(a), 0)
            ib = tmpl_idx.get(id(b), 0)
            return pair_map.get((min(ia, ib), max(ia, ib)), 1.0)

        with mock.patch.object(SignatureEngine, 'extract', fake_extract), \
                mock.patch.object(SignatureEngine, 'compare', fake_cmp):
            return evaluate_signature_candidate(eng, 'mouse', [ex0, ex1], cand, policy='smart')

    def test_uniform_green_gate_and_amber_warning_for_borderline_scores(self):
        s1 = sample_from_signature_dict(_ch_dict(2, 0, 'mouse'))
        s2 = sample_from_signature_dict(_ch_dict(2, 1, 'mouse'))
        s3 = sample_from_signature_dict(_ch_dict(2, 2, 'mouse'))

        # 模拟 3 次两两分为 0.55, 0.62, 0.69（平均 0.62、最低 0.55）：绝不能绿灯 calibrated
        r = self._run_with_pair_map({(0, 1): 0.55, (0, 2): 0.62, (1, 2): 0.69}, s1, s2, s3)
        summary = r['channel_summary']
        assert summary['mean_pairwise'] == pytest.approx(0.62, abs=0.01)
        assert summary['min_pairwise'] == 0.55
        assert summary['level'] != 'calibrated'
        assert summary['warning'] is True and summary['level'] == 'warning'
        assert summary['can_finish'] is True and summary['recommended_more'] is True
        assert '一致性偏低' in summary['message']
        assert '阈值' in summary['message']

    def test_outlier_identified_and_medoid_reference_not_worst(self):
        eng = SignatureEngine()
        # 0 和 1 非常相似（同一人变体 0,1），中间样本换成另一个人的字形风格当离群样本
        ex_good0 = sample_from_signature_dict(_ch_dict(2, 0, 'mouse'))
        ex_outlier = sample_from_signature_dict(_ch_dict(7, 0, 'mouse'))
        cand_good1 = sample_from_signature_dict(_ch_dict(2, 1, 'mouse'))
        # 把离群样本放中间位置 index=1，确认指出的正是“第 2 次”且 medoid 不选它
        r = evaluate_signature_candidate(eng, 'mouse', [ex_good0, ex_outlier], cand_good1, policy='smart')
        summary = r['channel_summary']
        assert r['candidate_ok'] is True
        assert summary['count'] == 3
        assert summary['outlier_index'] == 1 and summary['outlier_no'] == 2
        assert summary['level'] != 'calibrated'
        assert '第 2 次' in summary['message']
        assert summary['medoid_index'] == 0
        assert summary['candidate_to_medoid'] >= 0.70

    def test_outlier_index_deterministic_middle_slot(self):
        ex0 = sample_from_signature_dict(_ch_dict(2, 0, 'mouse'))
        ex1 = sample_from_signature_dict(_ch_dict(2, 1, 'mouse'))
        cand2 = sample_from_signature_dict(_ch_dict(2, 2, 'mouse'))
        # 中间样本（index=1）与两边都低，两边彼此高：0.82 - 0.57 = 0.25 >= 0.12
        eng = SignatureEngine()
        from biometrics.signature_workflow import _channel_summary, signature_calibration_settings
        orig_extract = SignatureEngine.extract
        idx_of_sample = {id(ex0): 0, id(ex1): 1, id(cand2): 2}
        tmpl_idx = {}

        def fake_extract(self, s):
            t = orig_extract(self, s)
            tmpl_idx[id(t)] = idx_of_sample[id(s)]
            return t

        pmap = {(0, 1): 0.56, (0, 2): 0.82, (1, 2): 0.58}

        def fake_cmp(self, a, b):
            ia, ib = tmpl_idx[id(a)], tmpl_idx[id(b)]
            return pmap.get((min(ia, ib), max(ia, ib)), 1.0)

        settings = signature_calibration_settings(None)
        with mock.patch.object(SignatureEngine, 'extract', fake_extract), \
                mock.patch.object(SignatureEngine, 'compare', fake_cmp):
            summary = _channel_summary(eng, 'mouse', [ex0, ex1, cand2], 'smart', settings)
        assert summary['outlier_index'] == 1 and summary['outlier_no'] == 2
        assert '第 2 次' in summary['message']
        assert summary['level'] == 'warning' and summary['can_finish'] is True

    def test_green_gate_requires_min_above_058_even_with_mean_above_068(self):
        s1 = sample_from_signature_dict(_ch_dict(2, 0, 'mouse'))
        s2 = sample_from_signature_dict(_ch_dict(2, 1, 'mouse'))
        s3 = sample_from_signature_dict(_ch_dict(2, 2, 'mouse'))
        # 均值 0.74 超过 0.68 但最低仅 0.52：低于统一绿灯下限，也不能提交
        r = self._run_with_pair_map({(0, 1): 0.52, (0, 2): 0.85, (1, 2): 0.85}, s1, s2, s3)
        summary = r['channel_summary']
        assert summary['mean_pairwise'] >= 0.68
        assert summary['min_pairwise'] == 0.52
        assert summary['level'] != 'calibrated' and summary['can_finish'] is False
        assert summary['level'] == 'inconsistent'


class TestPersonalThresholdAndService:
    def test_personal_threshold_bounds_and_reliability_rules(self):
        eng = SignatureEngine()

        def tmpl_with(channels):
            return BioTemplate(modality='signature', meta={'channels': channels})

        # 高自一致 0.90 -> 分段积极收紧（约 0.674，远低于 0.70 硬上限）
        t_high = tmpl_with({'mouse': {'count': 3, 'pairwise_mean': 0.90, 'pairwise_min': 0.85}})
        assert eng.personal_threshold(t_high, 0.60) == pytest.approx(0.6743, abs=0.001)
        # 中等偏低自一致 0.62（最低 0.58 仍健康）-> 小幅下探约 0.572，绝不跌破 0.56
        t_low = tmpl_with({'mouse': {'count': 2, 'pairwise_mean': 0.62, 'pairwise_min': 0.58}})
        th_low = eng.personal_threshold(t_low, 0.60)
        assert th_low == pytest.approx(0.572, abs=0.001) and th_low >= 0.56
        # 极低均值即便下探也守住 >=0.56 硬下限
        t_extreme_low = tmpl_with({'mouse': {'count': 2, 'pairwise_mean': 0.50, 'pairwise_min': 0.57}})
        assert eng.personal_threshold(t_extreme_low, 0.60) >= 0.56
        # 单样本无一致性统计 -> 不动
        t_single = tmpl_with({'mouse': {'count': 1}})
        assert eng.personal_threshold(t_single, 0.60) == 0.60
        # 最低两两 <0.56 的脆弱基准 -> 不做自适应放宽
        t_fragile = tmpl_with({'mouse': {'count': 3, 'pairwise_mean': 0.65, 'pairwise_min': 0.52}})
        assert eng.personal_threshold(t_fragile, 0.60) == 0.60
        # 跨通道不放宽
        assert eng.personal_threshold(t_high, 0.60, allow_relax=False) == 0.60

    def test_match_one_and_login_apply_personal_threshold_consistently(self, tmp_path):
        from web_admin.features_api import verify_signature_login

        service, store, cfg = _service_with_store(tmp_path)
        samples = [sample_from_signature_dict(_ch_dict(2, v, 'mouse')) for v in range(3)]
        res = service.enroll('carol', 'signature', samples, device_id='admin',
                             min_samples=1, replace_lower_quality=True)
        assert res.ok, res.issues

        probe_d = _ch_dict(2, 9, 'mouse')
        probe = sample_from_signature_dict(probe_d)
        r1 = service.match_one('signature', probe, require_liveness=True)
        assert r1.passed is True
        assert 'personal_threshold' in r1.details and 'base_threshold' in r1.details
        assert r1.details['base_threshold'] == pytest.approx(0.60, abs=1e-4)
        assert r1.threshold == r1.details['personal_threshold']
        assert r1.passed == (r1.score >= r1.threshold)

        # 跨通道 probe（触摸屏）跟 mouse 基准比：不放宽个人阈值
        touch_d = _ch_dict(2, 9, 'touch')
        touch_probe = sample_from_signature_dict(touch_d)
        r_cross = service.match_one('signature', touch_probe, require_liveness=False)
        assert r_cross.details.get('cross_channel') is True
        assert r_cross.details.get('personal_threshold_applied') is False
        assert r_cross.threshold == r_cross.details['base_threshold']

        # 真实 Web 登录入口 verify_signature_login（DB 就在 tmp_path/dd/biometrics.db）
        r_login = verify_signature_login(cfg, str(tmp_path),
                                         strokes_raw=json.dumps(probe_d['strokes']),
                                         input_type='mouse', t_unit='s')
        assert r_login.passed is True
        assert 'personal_threshold' in r_login.details


class TestFrontendChannelSwitchContract:
    def test_js_and_login_template_wire_four_channels(self):
        root = Path(__file__).resolve().parents[1]
        js = (root / 'web_admin' / 'static' / 'js' / 'signature_pad.js').read_text(encoding='utf-8')
        assert "var CHANNEL_LIST = ['mouse', 'touchpad', 'touch', 'pen'];" in js
        assert 'physicalTypesForChannel' in js
        assert 'lock_pointer_type' in js
        assert 'summaryTone' in js
        # 修复前 touchpad 归档通道会导致 _onMove 用 pt !== this.lock_channel 直接吞掉所有移动点
        assert 'if (pt !== this.lock_channel) return;' not in js

        login_main = (root / 'web_admin/static/js/pages/login_main.js').read_text(encoding='utf-8')
        assert 'channel_selector: true' in login_main
        for rel in ('mfa_admin.js', 'biometrics.js', 'features.js'):
            txt = (root / 'web_admin/static/js/pages' / rel).read_text(encoding='utf-8')
            assert 'channel_selector: true' in txt, rel

        login_html = (root / 'web_admin/templates/login.html').read_text(encoding='utf-8')
        assert 'onclick=' not in login_html


class TestDtwPerfAndGalleryOnce:
    @staticmethod
    def _legacy_dtw(ta, tb):
        n, m = len(ta), len(tb)
        cost = np.full((n + 1, m + 1), np.inf, dtype=np.float64)
        cost[0, 0] = 0.0
        for i in range(1, n + 1):
            row = cost[i]
            prev_row = cost[i - 1]
            ai = ta[i - 1]
            for j in range(1, m + 1):
                bj = tb[j - 1]
                dx = ai[0] - bj[0]
                dy = ai[1] - bj[1]
                d = math.sqrt(dx * dx + dy * dy) + 0.22 * min(abs(ai[2] - bj[2]), 5.0)
                a1 = prev_row[j]
                a2 = row[j - 1]
                a3 = prev_row[j - 1]
                mn = a1 if a1 < a2 else a2
                row[j] = d + (a3 if a3 < mn else mn)
        return float(cost[n, m] / max(n + m, 1))

    def test_dtw_distance_exact_match_and_large_speedup(self):
        import time
        eng = SignatureEngine()
        t_a = eng._all_sources(eng.extract(signature_sample(2, 0, 'mouse')))[0][1]['traj']
        t_b = eng._all_sources(eng.extract(signature_sample(2, 5, 'mouse')))[0][1]['traj']
        rng = np.random.default_rng(42)
        cases = [
            (t_a, t_b),
            (rng.uniform(0, 1, (96, 3)), rng.uniform(0, 1, (88, 3))),
            (rng.uniform(0, 1, (40, 3)), rng.uniform(0, 1, (112, 3))),
            (np.array([[0.1, 0.2, 0.0]]), np.array([[0.3, 0.5, 1.0]])),
        ]
        for ta, tb in cases:
            ref = self._legacy_dtw(ta, tb)
            new = eng._traj_dtw_distance(ta, tb)
            # float32 原切片相减 vs float64 预转换相减的 ULP 差异 <1e-10，远小于展示分数 1e-4 精度
            assert abs(new - ref) <= 1e-9, (new, ref)
            s_dtw = math.exp(-(ref / 0.055) ** 2)
            assert math.exp(-(new / 0.055) ** 2) == pytest.approx(s_dtw, abs=1e-9)

        ta, tb = cases[0]
        self._legacy_dtw(ta, tb)
        eng._traj_dtw_distance(ta, tb)
        t0 = time.perf_counter()
        for _ in range(20):
            self._legacy_dtw(ta, tb)
        legacy_ms = (time.perf_counter() - t0) * 1000.0 / 20
        t0 = time.perf_counter()
        for _ in range(20):
            eng._traj_dtw_distance(ta, tb)
        new_ms = (time.perf_counter() - t0) * 1000.0 / 20
        assert new_ms < legacy_ms * 0.4, f'DTW speedup insufficient: legacy={legacy_ms:.3f}ms new={new_ms:.3f}ms'

    def test_match_one_signature_gallery_once_and_true_impostor_blocked(self, tmp_path):
        service, store, cfg = _service_with_store(tmp_path)
        # 1 个双通道用户 + 13 个鼠标用户，共 14 人库
        samples_dual = (
            [sample_from_signature_dict(_ch_dict(2, v, 'mouse')) for v in range(3)]
            + [sample_from_signature_dict(_ch_dict(2, v, 'touchpad')) for v in range(3)]
        )
        r0 = service.enroll('u_dual', 'signature', samples_dual, device_id='admin',
                            min_samples=1, replace_lower_quality=True)
        assert r0.ok
        for st in range(3, 16):
            ss = [sample_from_signature_dict(_ch_dict(st, v, 'mouse')) for v in range(3)]
            assert service.enroll(f'u_{st}', 'signature', ss, device_id='admin',
                                  min_samples=1, replace_lower_quality=True).ok

        # 新进程视角重新加载模板库
        service2 = BiometricService(store=BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'),
                                                           config_manager=cfg), config_manager=cfg)
        orig_gallery = service2.store.gallery
        calls = {'n': 0}

        def counting_gallery(*a, **kw):
            calls['n'] += 1
            return orig_gallery(*a, **kw)

        service2.store.gallery = counting_gallery  # type: ignore[method-assign]
        p_own = sample_from_signature_dict(_ch_dict(2, 21, 'mouse'))
        r_own = service2.match_one('signature', p_own, require_liveness=True)
        assert r_own.passed is True
        assert r_own.details.get('matched_channel') == 'mouse'
        assert calls['n'] == 1, f'signature match_one fetched gallery {calls["n"]} times (expected 1)'

        # 未在 14 人库中出现的陌生风格（style 99）：真正冒名者必须被拒
        p_imp = sample_from_signature_dict(_ch_dict(99, 55, 'mouse'))
        r_imp = service2.match_one('signature', p_imp, require_liveness=False)
        assert r_imp.passed is False, f'true impostor passed: score={r_imp.score} th={r_imp.threshold}'
