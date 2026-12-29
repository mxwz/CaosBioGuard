"""签名校准与输入方式工作流：供 Web 登录、人员特征录入、多模态 API 共用。

策略原则（按用户确认的规则）：
- 鼠标（``mouse``）、触控板（``touchpad``）、触摸屏（``touch``）、触控笔/数位笔（``pen``）按独立通道分开建模
  （触控板在浏览器 Pointer Events 中上报 ``pointerType=mouse``，由用户手动选定「触控板」通道后按 touchpad 归档，不与鼠标混样）；
  浏览器 ``pointerType`` 与笔内点类型双重核对，防止鼠标轨迹混进触摸屏基准。
- 每种方式目标 3 次，默认 ``smart`` 智能校准而非盲目强制三次：
  * 1 次高质量样本允许先完成，但明确告知“尚未测量跨次书写波动”；
  * 2 次实测一致性达到 ``stable_score``（默认 0.68）可免第 3 次，未达标仅建议而非锁死；
  * 需要严格三次的管理员可切 ``strict``（或配置 ``signature_min_samples=3`` 配合严格策略）。
- 单次样本在数学上无法估计同人重复波动，系统绝不把“样本本身很清晰”伪装成“已验证稳定性”。
"""

from __future__ import annotations

import base64
import json
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .engines.signature import (
    INPUT_CHANNELS,
    MAX_RAW_POINTS,
    SignatureEngine,
    canonical_input_type,
)
from .types import BioSample, BioTemplate


CHANNEL_LABELS = {
    'mouse': '鼠标',
    'touchpad': '触控板',
    'touch': '触摸屏（手指/触控）',
    'pen': '触控笔 / 手写笔',
}

CHANNEL_INSTRUCTIONS = {
    'mouse': '请使用鼠标在米字框内按平时习惯签名；笔记本触控板请切到「触控板」单独建模，不要混在一起。',
    'touchpad': '请使用笔记本触控板在米字框内签名（触控板在浏览器中上报为鼠标指针，本通道会自动归档为触控板基准；请别用外接鼠标代替）。',
    'touch': '请用手指直接触摸屏幕签名；鼠标与电容笔事件在本通道会被忽略。',
    'pen': '请使用屏幕触控笔或手写压感笔书写（数位板压感笔同样兼容，非必需）；检测到笔事件也可自动添加通道。',
}


def base_signature_engine(engine: Any) -> SignatureEngine:
    cur = engine
    seen = set()
    while hasattr(cur, 'model') and id(cur) not in seen:
        seen.add(id(cur))
        cur = cur.model
    return cur if isinstance(cur, SignatureEngine) else SignatureEngine()


def _cfg_section(config_manager: Any) -> Dict[str, Any]:
    if config_manager is None:
        return {}
    try:
        sec = config_manager.get_section('Biometrics') or {}
        return {str(k).lower(): v for k, v in dict(sec).items()}
    except Exception:
        return {}


def _num(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        v = float(value)
        if not math.isfinite(v):
            raise ValueError
        return min(max(v, lo), hi)
    except Exception:
        return float(default)


def signature_calibration_settings(config_manager: Any = None) -> Dict[str, Any]:
    sec = _cfg_section(config_manager)
    policy_raw = str(sec.get('signature_policy', sec.get('signature_calibration_policy', 'smart'))).strip().lower()
    policy = 'strict' if policy_raw in ('strict', 'strict3', 'fixed3', 'three') else 'smart'
    min_default = 3 if policy == 'strict' else 1
    min_samples = int(round(_num(sec.get('signature_min_samples'), min_default, 1, 3)))
    return {
        'policy': policy,
        'min_samples': min_samples,
        'stable_score': _num(sec.get('signature_stable_score'), 0.68, 0.40, 0.95),
        'single_quality': _num(sec.get('signature_single_quality'), 0.68, 0.45, 0.95),
        'threshold': _num(sec.get('signature_threshold'), 0.60, 0.30, 0.95),
    }


def _policy_name(policy: Any, settings: Dict[str, Any]) -> str:
    p = str(policy or settings['policy']).strip().lower()
    return 'strict' if p in ('strict', 'strict3', 'fixed3', 'three') else 'smart'


def decode_signature_image(image_b64: Any) -> Optional[np.ndarray]:
    if not image_b64:
        return None
    if not isinstance(image_b64, str):
        raise ValueError('签名图片 base64 格式无效')
    text = image_b64.strip()
    if len(text) > 6_000_000:
        raise ValueError('签名图片过大，请限制在 4MB 以内')
    if ',' in text and text.startswith('data:'):
        text = text.split(',', 1)[1]
    try:
        import cv2
        raw = base64.b64decode(text, validate=False)
        buf = np.frombuffer(raw, np.uint8)
        img = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
    except Exception as exc:
        raise ValueError(f'签名图片解码失败: {exc}') from exc
    if img is None:
        raise ValueError('签名图片无法识别，请使用 PNG/JPG')
    return img


def sample_from_signature_dict(payload: Any) -> BioSample:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception as exc:
            raise ValueError('轨迹 JSON 无法解析') from exc
    if not isinstance(payload, dict):
        raise ValueError('签名样本必须是对象')

    input_type = canonical_input_type(payload.get('input_type') or payload.get('pointerType'))
    t_unit = str(payload.get('t_unit') or 's').lower()
    if t_unit not in ('s', 'ms'):
        t_unit = 's'

    raw_strokes = payload.get('strokes')
    if isinstance(raw_strokes, str):
        try:
            raw_strokes = json.loads(raw_strokes)
        except Exception as exc:
            raise ValueError('轨迹点列表 JSON 无法解析') from exc
    if raw_strokes is not None and not isinstance(raw_strokes, (list, tuple)):
        raise ValueError('strokes 必须是数组')
    if raw_strokes is not None and len(raw_strokes) > MAX_RAW_POINTS:
        raise ValueError(f'轨迹点数超过上限（{MAX_RAW_POINTS}）')

    image = decode_signature_image(payload.get('image_base64') or payload.get('image'))
    meta_kwargs: Dict[str, Any] = {'input_type': input_type, 't_unit': t_unit}
    for key in ('canvas_w', 'canvas_h'):
        val = payload.get(key)
        if val is not None:
            try:
                fval = float(val)
                if 32.0 <= fval <= 20000.0:
                    meta_kwargs[key] = fval
            except Exception:
                pass
    if 'has_pressure' in payload and payload['has_pressure'] is not None:
        meta_kwargs['has_pressure'] = bool(payload['has_pressure'])

    if raw_strokes:
        return BioSample.strokes(list(raw_strokes), image=image, **meta_kwargs)
    if image is not None:
        return BioSample.image(image, **meta_kwargs)
    raise ValueError('签名样本缺少轨迹 strokes 或图片 image_base64')


def sample_to_dict(sample: BioSample) -> Dict[str, Any]:
    """把内存样本转回 API 字典格式（用于测试与回传）。"""
    data = sample.data if isinstance(sample.data, dict) else {}
    return {
        'strokes': data.get('strokes') or [],
        'input_type': (sample.meta or {}).get('input_type') or data.get('input_type') or '',
        't_unit': (sample.meta or {}).get('t_unit') or 's',
        'canvas_w': (sample.meta or {}).get('canvas_w'),
        'canvas_h': (sample.meta or {}).get('canvas_h'),
    }


def _sample_quality_metrics(qr: Any) -> Dict[str, Any]:
    metrics: Dict[str, Any] = {}
    for k, v in (qr.metrics or {}).items():
        if isinstance(v, (int, float, np.integer, np.floating)) and not isinstance(v, bool):
            metrics[str(k)] = round(float(v), 4)
    return {
        'quality': round(float(qr.score), 4),
        'passed': bool(qr.passed),
        'issues': list(qr.issues or []),
        'metrics': metrics,
    }


def _channel_summary(base_engine: SignatureEngine, channel: str, samples: Sequence[BioSample],
                     policy: str, settings: Dict[str, Any]) -> Dict[str, Any]:
    count = len(samples)
    quality_vals = [float(base_engine.quality(s).score) for s in samples]
    templates = [base_engine.extract(s) for s in samples] if count else []
    pairs: List[float] = []
    for i in range(count):
        for j in range(i + 1, count):
            pairs.append(float(base_engine.compare(templates[i], templates[j])))
    min_pair = round(min(pairs), 4) if pairs else None
    mean_pair = round(float(np.mean(pairs)), 4) if pairs else None

    stable_line = float(settings['stable_score'])
    base_th = float(settings['threshold'])
    label = CHANNEL_LABELS.get(channel, channel)

    # 统一绿灯线（2 次与 3 次共用同一安全底线，杜绝 3 次反而放宽到 strict_floor 0.48 的旧漏洞）：
    # 组内平均 >= stable_score(0.68)，且最低两两相似度不低于登录基础阈值下方 0.02（默认 0.58）。
    green_min_floor = max(0.58, round(base_th - 0.02, 4))
    # 琥珀警告线（允许提交但明确黄灯警告）：平均不低于登录基础阈值，最低不低于 base_th - 0.06（默认 0.54）。
    amber_mean_floor = max(0.60, round(base_th, 4))
    amber_min_floor = max(0.50, round(base_th - 0.06, 4))
    green_ok = bool(mean_pair is not None and mean_pair >= stable_line
                    and min_pair is not None and min_pair >= green_min_floor)
    amber_ok = bool(mean_pair is not None and mean_pair >= amber_mean_floor
                    and min_pair is not None and min_pair >= amber_min_floor)

    # 离群样本识别（count>=3 才有统计意义，count=2 双向对称不冤枉某一次）：
    # 对第 i 次，若「其余样本两两平均相似度」比「第 i 次与其余样本平均相似度」高出 >=0.12，且第 i 次留一均值低于稳定线，判为离群。
    outlier_index: Optional[int] = None
    if count >= 3 and min_pair is not None:
        sim = np.eye(count, dtype=np.float64)
        k = 0
        for i in range(count):
            for j in range(i + 1, count):
                sim[i, j] = sim[j, i] = pairs[k]
                k += 1
        best_gap = 0.0
        for i in range(count):
            others = [j for j in range(count) if j != i]
            loo_mean = float(np.mean([sim[i, j] for j in others]))
            other_pairs = [sim[a, b] for idx_a, a in enumerate(others) for b in others[idx_a + 1:]]
            other_mean = float(np.mean(other_pairs)) if other_pairs else loo_mean
            gap = other_mean - loo_mean
            if gap >= 0.12 and loo_mean < stable_line and gap > best_gap:
                best_gap = gap
                outlier_index = i

    outlier_tip = ''
    if outlier_index is not None:
        outlier_tip = f'第 {outlier_index + 1} 次与其他样本偏差较大（建议点该次样本右上角删除后补签）'

    min_req = int(settings['min_samples'])
    level = 'need_samples'
    warning_flag = False

    if policy == 'strict':
        min_req = max(3, int(settings['min_samples']))
        if count < min_req:
            can_finish = False
            recommended_more = True
            level = 'strict_pending'
            message = f'严格三次校准：{label}已签 {count}/3 次，还需再签 {min_req - count} 次'
        elif not green_ok:
            can_finish = False
            recommended_more = True
            level = 'inconsistent'
            message = (f'{label}已满 3 次但未达严格一致性（要求平均 ≥{stable_line:.2f} 且最低 ≥{green_min_floor:.2f}；'
                       f'当前平均 {mean_pair:.2f}、最低 {min_pair:.2f}）。'
                       + (outlier_tip or '请删除偏差最大的一次后补签'))
        else:
            can_finish = True
            recommended_more = False
            level = 'calibrated'
            message = f'{label}严格三次校准完成（平均 {mean_pair:.2f}、最低 {min_pair:.2f}）'
    else:
        single_q = quality_vals[0] if quality_vals else 0.0
        single_ok = single_q >= float(settings['single_quality'])
        if count < min_req or (count == 1 and not single_ok):
            can_finish = False
            recommended_more = True
            level = 'need_samples'
            if count == 1 and not single_ok:
                message = (f'{label}本次质量 {single_q:.2f} 未达单样本直接完成线 {settings["single_quality"]:.2f}，'
                           '建议再签 1～2 次做校准，或写得更完整清晰一些')
            else:
                message = f'{label}已签 {count} 次，尚未达到最小样本要求（{min_req} 次）'
        elif count == 1:
            can_finish = True
            recommended_more = True
            level = 'provisional_single'
            message = (f'{label}可通过单样本质量线先按 1 次完成（尚未测量跨次书写波动），'
                       '建议再签 1～2 次提高校准精度')
        elif green_ok:
            can_finish = True
            if count == 2 and min_pair >= stable_line:
                recommended_more = False
                level = 'stable_pair'
                message = (f'{label}两次书写一致性达标（平均 {mean_pair:.2f}、最低 {min_pair:.2f} ≥ {stable_line:.2f}），'
                           '可免第 3 次完成本方式；也可再签 1 次进一步校准')
            elif count == 2:
                recommended_more = True
                level = 'warning'
                warning_flag = True
                message = (f'{label}平均一致性 {mean_pair:.2f} 达标，但最低一次对 {min_pair:.2f} 低于稳定线 {stable_line:.2f}，'
                           '建议再签第 3 次校准或检查两次是否用了同一种输入设备')
                if outlier_tip:
                    message += '；' + outlier_tip
            else:
                recommended_more = False
                level = 'calibrated'
                message = f'{label} {count} 次基准校准完成（平均相似度 {mean_pair:.2f}、最低 {min_pair:.2f}），可提交'
        elif amber_ok:
            can_finish = True
            recommended_more = True
            level = 'warning'
            warning_flag = True
            near = (f'最低两两相似度 {min_pair:.2f} 已低于基础登录阈值 {base_th:.2f}，登录很可能失败'
                    if min_pair is not None and min_pair < base_th
                    else f'贴近基础登录阈值 {base_th:.2f}，容错余量很小')
            message = f'{label}一致性偏低（平均 {mean_pair:.2f}、最低 {min_pair:.2f}）：{near}。'
            if outlier_tip:
                message += outlier_tip + '（可能混入了不同输入设备，例如鼠标与触控板混录）'
            else:
                message += '请确认各次使用同一种输入设备；建议删除偏差样本重写或再补签 1 次提高一致性'
        else:
            can_finish = False
            recommended_more = True
            level = 'inconsistent'
            message = (f'{label}组内一致性不足（平均 {mean_pair:.2f}、最低 {min_pair:.2f}），'
                       '按此提交会导致登录频繁拒绝。'
                       + (outlier_tip + '，请删除该次后重新签' if outlier_tip
                          else '请确认两次/各次均使用同一种输入设备（鼠标与触控板请分通道），删除偏差样本后重新签'))

    return {
        'channel': channel,
        'label': label,
        'count': count,
        'target_samples': 3,
        'min_samples': min_req if policy == 'strict' else int(settings['min_samples']),
        'policy': policy,
        'can_finish': bool(can_finish),
        'recommended_more': bool(recommended_more),
        'warning': bool(warning_flag),
        'level': level,
        'quality_mean': round(float(np.mean(quality_vals)), 4) if quality_vals else 0.0,
        'min_pairwise': min_pair,
        'mean_pairwise': mean_pair,
        'outlier_index': outlier_index,
        'outlier_no': (outlier_index + 1) if outlier_index is not None else None,
        'base_threshold': round(base_th, 4),
        'message': message,
    }


def evaluate_signature_candidate(engine: Any, channel: str, existing: Sequence[BioSample],
                                 candidate: BioSample, policy: str = 'smart',
                                 config_manager: Any = None) -> Dict[str, Any]:
    settings = signature_calibration_settings(config_manager)
    policy_norm = _policy_name(policy, settings)
    channel_clean = canonical_input_type(channel)
    if channel_clean not in INPUT_CHANNELS:
        return {
            'ok': False, 'candidate_ok': False, 'issues': [f'不支持的输入方式通道（支持 {"/".join(INPUT_CHANNELS)}）'],
            'candidate': {}, 'channel_summary': {},
        }
    base_engine = base_signature_engine(engine)
    existing_list = list(existing or [])
    base_summary = _channel_summary(base_engine, channel_clean, existing_list, policy_norm, settings)

    if len(existing_list) >= 3:
        return {
            'ok': True, 'candidate_ok': False,
            'issues': ['该输入方式已满 3 个基准样本，如需替换请先删除一个已有样本'],
            'candidate': {}, 'channel_summary': base_summary,
        }

    parsed = base_engine._parse_points(candidate)
    qr = base_engine.quality(candidate)
    cand_info = _sample_quality_metrics(qr)
    cand_info.update({
        'points': int(len(parsed.arr)) if parsed is not None else 0,
        'stroke_count': int(cand_info['metrics'].get('stroke_count', 0)),
        'duration': cand_info['metrics'].get('duration', 0.0),
        'has_pressure': bool(cand_info['metrics'].get('has_pressure', 0.0) >= 0.5),
    })

    issues: List[str] = []
    if parsed is None or not (candidate.kind == 'strokes'):
        issues.append('在线通道校准需要动态书写轨迹，请直接在签名框内手写')
    else:
        detected = parsed.input_type
        if detected != channel_clean:
            det_label = CHANNEL_LABELS.get(detected, '未知输入方式')
            issues.append(f'输入方式不匹配：当前通道要求用「{CHANNEL_LABELS[channel_clean]}」书写，'
                          f'实际检测到「{det_label}」')
    issues.extend(qr.issues or [])

    if issues:
        return {
            'ok': True, 'candidate_ok': False, 'issues': list(dict.fromkeys(issues)),
            'candidate': cand_info, 'channel_summary': base_summary,
        }

    combined = existing_list + [candidate]
    summary = _channel_summary(base_engine, channel_clean, combined, policy_norm, settings)
    tips: List[str] = []
    if existing_list:
        # 参照基准用组内 medoid（与其他样本平均最像的代表样本），不再拿最不像的那次离群样本对比用户。
        cand_t = base_engine.extract(candidate)
        existing_ts = [base_engine.extract(ex_s) for ex_s in existing_list]
        ex_pair_sims: List[List[float]] = []
        for i in range(len(existing_ts)):
            row: List[float] = []
            for j in range(len(existing_ts)):
                row.append(1.0 if i == j else float(base_engine.compare(existing_ts[i], existing_ts[j])))
            ex_pair_sims.append(row)
        if len(existing_ts) > 1:
            medoid_idx = max(range(len(existing_ts)),
                             key=lambda i: sum(ex_pair_sims[i][j] for j in range(len(existing_ts)) if j != i))
        else:
            medoid_idx = 0
        med_detail = base_engine.compare_detail(cand_t, existing_ts[medoid_idx])
        med_score = float(med_detail.get('score') or 0.0)
        summary['medoid_index'] = medoid_idx
        summary['candidate_to_medoid'] = round(med_score, 4)
        if med_score < float(settings['stable_score']) or summary.get('warning') or not summary.get('can_finish'):
            tips = med_detail.get('feedback') or []
            tips = [t for t in tips if '保持一致' not in t][:2]

    summary['tips'] = tips
    return {
        'ok': True, 'candidate_ok': True, 'issues': [],
        'candidate': cand_info, 'channel_summary': summary,
    }


def validate_and_build_signature_bundle(bundle: Any,
                                        config_manager: Any = None
                                        ) -> Tuple[List[BioSample], Dict[str, Any]]:
    if isinstance(bundle, str):
        try:
            bundle = json.loads(bundle)
        except Exception as exc:
            raise ValueError('签名分通道数据 JSON 无法解析') from exc
    if not isinstance(bundle, dict):
        raise ValueError('签名分通道数据必须是对象')
    raw_channels = bundle.get('channels')
    if not isinstance(raw_channels, dict) or not raw_channels:
        raise ValueError('请至少选择一种输入方式（鼠标、触控板、触摸屏或触控笔）并采集样本')

    settings = signature_calibration_settings(config_manager)
    policy = _policy_name(bundle.get('policy'), settings)
    base_engine = SignatureEngine()

    built_by_channel: Dict[str, List[BioSample]] = {}
    summaries: Dict[str, Any] = {}
    ordered_keys = [k for k in INPUT_CHANNELS if k in raw_channels]
    unknown_keys = [k for k in raw_channels if k not in INPUT_CHANNELS]
    if unknown_keys:
        raise ValueError('存在不支持的输入方式通道：' + '、'.join(str(k) for k in unknown_keys[:3]))
    if not ordered_keys:
        raise ValueError('没有可录入的输入方式样本')

    for ck in ordered_keys:
        items = raw_channels.get(ck)
        label = CHANNEL_LABELS[ck]
        if not isinstance(items, list) or not items:
            raise ValueError(f'{label}通道已勾选但没有签名样本，请采集或取消勾选')
        if len(items) > 3:
            raise ValueError(f'{label}最多保留 3 个基准样本，当前 {len(items)} 个，请先删除多余样本')
        samples: List[BioSample] = []
        for idx, item in enumerate(items, start=1):
            try:
                s = sample_from_signature_dict(item)
            except ValueError as exc:
                raise ValueError(f'{label}第 {idx} 次样本无效：{exc}') from exc
            parsed = base_engine._parse_points(s)
            if parsed is None or s.kind != 'strokes':
                raise ValueError(f'{label}第 {idx} 次缺少书写轨迹，请在线手写采集')
            detected = parsed.input_type
            if detected != ck:
                raise ValueError(f'{label}第 {idx} 次样本的输入方式是「{CHANNEL_LABELS.get(detected, "未知")}」，与所在通道不一致')
            qr = base_engine.quality(s)
            if not qr.passed:
                raise ValueError(f'{label}第 {idx} 次质量未通过：' + '；'.join(qr.issues or ['质量分不足']))
            samples.append(s)
        summary = _channel_summary(base_engine, ck, samples, policy, settings)
        if not summary['can_finish']:
            raise ValueError(f'{label}未满足校准条件：{summary["message"]}')
        # 为汇总补充逐次质量，但不向前端泄露额外原始图像
        summary['samples'] = [
            {'quality': round(float(base_engine.quality(s).score), 4),
             'has_pressure': bool(base_engine.quality(s).metrics.get('has_pressure', 0.0) >= 0.5)}
            for s in samples
        ]
        built_by_channel[ck] = samples
        summaries[ck] = summary

    flat_samples = [s for ck in ordered_keys for s in built_by_channel[ck]]
    return flat_samples, {'policy': policy, 'channels': summaries}


def reference_traces_for_match(engine: Any, ref_template: BioTemplate, probe_sample: BioSample,
                              comparison: Dict[str, Any]) -> Dict[str, Any]:
    """从参考基准的重采样轨迹重建笔画折线，仅用于已鉴权的本人叠影对比。

    坐标为按外接框归一化并保持宽高比的 [0,1] 平面坐标，前端负责等比叠画到当前笔迹上。
    """
    base_engine = base_signature_engine(engine)
    matched_ck = str(comparison.get('matched_channel') or '')
    traces: List[List[List[float]]] = []

    vg = base_engine._v3_groups(ref_template)
    chosen_ex: Optional[Dict[str, np.ndarray]] = None
    if vg:
        keys = [matched_ck] if matched_ck in vg else list(vg.keys())
        candidates: List[Tuple[float, Dict[str, np.ndarray]]] = []
        try:
            probe_t = base_engine.extract(probe_sample)
            p_sources = base_engine._all_sources(probe_t)
            p_ex = p_sources[0][1] if p_sources else None
            p_ex_flag = p_sources[0][2] if p_sources else True
        except Exception:
            p_ex, p_ex_flag = None, True
        for ck in keys:
            for ex in vg[ck]:
                sc = 0.0
                try:
                    if p_ex is not None and 'traj' in ex:
                        if p_ex_flag and 'traj' in p_ex:
                            sc = base_engine._pair_v3_detail(p_ex, ex)['score']
                        else:
                            sc = base_engine._pair_legacy_detail(
                                base_engine._legacy_view(p_ex, False),
                                base_engine._legacy_view(ex, True))['score']
                except Exception:
                    sc = 0.0
                candidates.append((sc, ex))
        if candidates:
            candidates.sort(key=lambda x: x[0], reverse=True)
            chosen_ex = candidates[0][1]

    if chosen_ex is not None and 'traj' in chosen_ex:
        traj = np.asarray(chosen_ex['traj'])
        cur_s = None
        for row in traj:
            x, y, sid = float(row[0]), float(row[1]), int(round(float(row[2]))) if len(row) > 2 else 0
            if cur_s is None or sid != cur_s:
                traces.append([[round(x, 4), round(y, 4)]])
                cur_s = sid
            else:
                traces[-1].append([round(x, 4), round(y, 4)])
    elif 'traj' in ref_template.arrays:
        traj = np.asarray(ref_template.arrays['traj'])
        poly: List[List[float]] = []
        prev = None
        for row in traj:
            x, y = float(row[0]), float(row[1])
            if prev is not None and math.hypot(x - prev[0], y - prev[1]) > 0.14 and len(poly) >= 2:
                traces.append(poly)
                poly = []
            poly.append([round(x, 4), round(y, 4)])
            prev = (x, y)
        if len(poly) >= 2:
            traces.append(poly)

    traces = [t for t in traces if len(t) >= 1]
    if traces:
        xs = [p[0] for t in traces for p in t]
        ys = [p[1] for t in traces for p in t]
        min_x, min_y = min(xs), min(ys)
        scale = max(max(xs) - min_x, max(ys) - min_y, 1e-6)
        traces = [[[round((p[0] - min_x) / scale, 4), round((p[1] - min_y) / scale, 4)]
                   for p in t] for t in traces]
    return {'channel': matched_ck, 'traces': traces[:12]}
