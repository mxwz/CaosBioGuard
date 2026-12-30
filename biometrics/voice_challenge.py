"""声纹文本相关挑战（随机数字口令朗读防回放）与声纹阈值校准工具。

设计依据（离线跨音色实测，详见仓库测试与文档）：
- 口令默认 6 位数字（100 万组合，且朗读时长通常 1.8~5 秒，天然满足声纹最短时长门控）。
- 内容识别用 10 个数字的 8 状态左到右 HMM（对角高斯，离线 Baum-Welch 训练参数存于
  ``iic/digit_hmm.npz``）+ VTLP 变速增强 + 20dB 加噪鲁棒训练。
- 评分采用「稀疏格架 Viterbi 定位各数字槽位时间区间 + 局部多偏移对齐分段 Viterbi
  对数似然比（LLR）均值」，对未见过说话人在干净环境一次通过率约 93.8%（阈值 -2.6），
  而同一说话人拿旧录音重放另一组随机口令的误通过率（FAR）为 0%。
- 声纹 1:1 比对与文本内容校验同时通过才放行，二者独立抗「录音回放」与「他人代念」。

纯 numpy 实现，无需 onnxruntime / torch，树莓派 CPU 上单次核验为百毫秒级。
"""

from __future__ import annotations

import math
import secrets
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

import numpy as np

from biometrics.engines import audio_utils
from biometrics.fusion import evaluate_thresholds

_S = 8
_D = 25
_DEFAULT_MODEL_REL = 'iic/digit_hmm.npz'
DEFAULT_DIGIT_COUNT = 6
DEFAULT_CONTENT_THRESHOLD = -2.6
MAX_CHALLENGE_LENGTH = 8
MIN_CHALLENGE_LENGTH = 4

# 与离线训练完全一致的特征与转移矩阵
_A0 = np.zeros((_S, _S), dtype=np.float64)
for _s in range(_S):
    _A0[_s, _s] = 0.65
    if _s < _S - 1:
        _A0[_s, _s + 1] = 0.32
    if _s < _S - 2:
        _A0[_s, _s + 2] = 0.03
    _A0[_s] /= _A0[_s].sum()
TLOG_S = np.where(_A0 > 0, np.log(np.maximum(_A0, 1e-300)), -1e30)

_MODEL_CACHE: Dict[str, Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
_LATTICE_CACHE: Dict[int, Tuple[int, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
_CACHE_LOCK = threading.Lock()


def _model_path(model_path: Optional[str] = None) -> Path:
    if model_path:
        p = Path(model_path)
        if p.is_file():
            return p
    try:
        from platform_utils import resource_path
        p = Path(resource_path(_DEFAULT_MODEL_REL))
        if p.is_file():
            return p
    except Exception:
        pass
    return Path(__file__).resolve().parent.parent / _DEFAULT_MODEL_REL


def load_model(model_path: Optional[str] = None) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    key = str(_model_path(model_path))
    with _CACHE_LOCK:
        if key not in _MODEL_CACHE:
            p = Path(key)
            if not p.is_file():
                raise FileNotFoundError(f'声纹口令模型文件缺失: {p}')
            data = np.load(str(p))
            _MODEL_CACHE[key] = (
                np.asarray(data['means'], dtype=np.float32),
                np.asarray(data['variances'], dtype=np.float32),
                np.asarray(data['feat_mean'], dtype=np.float32),
                np.asarray(data['feat_std'], dtype=np.float32),
            )
        return _MODEL_CACHE[key]


def generate_challenge(length: int = DEFAULT_DIGIT_COUNT,
                       exclude: Optional[Sequence[str]] = None) -> str:
    """用密码学安全随机数生成数字口令，避开全同、顺子等低熵组合。"""
    length = int(max(MIN_CHALLENGE_LENGTH, min(MAX_CHALLENGE_LENGTH, int(length))))
    banned = {str(x) for x in (exclude or ()) if x}
    for _ in range(200):
        digits = ''.join(secrets.choice('0123456789') for _ in range(length))
        if digits in banned:
            continue
        if len(set(digits)) == 1:
            continue
        vals = [int(c) for c in digits]
        if all(vals[i + 1] - vals[i] == 1 for i in range(length - 1)):
            continue
        if all(vals[i + 1] - vals[i] == -1 for i in range(length - 1)):
            continue
        # 避免超过一半都是同一个数字
        if max(digits.count(c) for c in set(digits)) > max(2, (length * 2) // 3):
            continue
        return digits
    return ''.join(secrets.choice('0123456789') for _ in range(length))


def normalize_digits(text: Any) -> str:
    """把用户可能输入的中文数字/阿拉伯数字混合文本规整为纯数字字符串。"""
    mapping = {'零': '0', '〇': '0', '一': '1', '二': '2', '两': '2', '三': '3', '四': '4',
               '五': '5', '六': '6', '七': '7', '八': '8', '九': '9'}
    out = []
    for ch in str(text or ''):
        if ch.isdigit() and ch in '0123456789':
            out.append(ch)
        elif ch in mapping:
            out.append(mapping[ch])
    return ''.join(out)


def _enhance_clean(w: np.ndarray, sr: int) -> np.ndarray:
    fl, hop = int(0.020 * sr), int(0.010 * sr)
    if len(w) < fl:
        return w
    fr = audio_utils.frame_signal(w, fl, hop)
    rms = np.sqrt(np.mean(fr ** 2, axis=1) + 1e-12)
    if rms.size == 0 or rms.max() < 1e-4:
        return w
    noise = float(np.percentile(rms, 10))
    thr = max(noise * 2.0, float(rms.max()) * 0.04, 2e-4)
    idx = np.where(rms >= thr)[0]
    if idx.size == 0:
        return w
    s = max(0, int(idx[0] * hop) - int(0.025 * sr))
    e = min(len(w), int((idx[-1] + 1) * hop) + int(0.030 * sr))
    return w[s:e]


def compress_pauses(w: np.ndarray, sr: int, max_gap_s: float = 0.28, keep_gap_s: float = 0.10) -> np.ndarray:
    """裁首尾静音，并把 >0.28s 的内部停顿压缩到 0.10s（保留字音本身，消除拖长静音对齐误差）。"""
    w = _enhance_clean(w, sr)
    if len(w) < int(0.4 * sr):
        return w
    fl, hop = int(0.025 * sr), int(0.010 * sr)
    fr = audio_utils.frame_signal(w, fl, hop)
    rms = np.sqrt(np.mean(fr ** 2, axis=1) + 1e-12)
    thr = max(float(np.percentile(rms, 10)) * 2.2, float(rms.max()) * 0.07, 2e-4)
    active = rms >= thr
    keep = np.ones(len(w), dtype=bool)
    i, nfr = 0, len(active)
    while i < nfr:
        if not active[i]:
            j = i
            while j < nfr and not active[j]:
                j += 1
            if (j - i) * hop > max_gap_s:
                keep[int(i * hop + keep_gap_s * sr):int(j * hop)] = False
            i = j
        else:
            i += 1
    return w[keep]


def _raw_feat(w: np.ndarray, sr: int) -> np.ndarray:
    sp = audio_utils.power_spectrogram(w, sr, n_fft=400, hop=160)
    bank = audio_utils.mel_filterbank(16000, 400, n_mels=26, fmin=250.0, fmax=7500.0)
    mel = np.log(np.maximum(sp @ bank.T, 1e-10))
    c = (mel @ audio_utils.dct_matrix(13, 26).T)[:, 1:].astype(np.float32)
    d = audio_utils._delta(c, width=2)
    e = np.log(np.maximum(sp.sum(axis=1), 1e-10)).astype(np.float32)[:, None]
    e = (e - e.max()) * 0.35
    return np.concatenate([c, d, e], axis=1)


def _log_gauss(x: np.ndarray, mean: np.ndarray, var: np.ndarray) -> np.ndarray:
    var = np.maximum(var, 1e-3)
    diff = x[:, None, :] - mean[None, :, :]
    return -0.5 * (np.sum(diff * diff / var[None, :, :], axis=2) + np.sum(np.log(var), axis=1)[None, :])


def _build_lattice_trans(npos: int):
    with _CACHE_LOCK:
        if npos in _LATTICE_CACHE:
            return _LATTICE_CACHE[npos]
    K = npos * 10 * _S
    SRC = np.zeros((33, K), dtype=np.int64)
    LW = np.full((33, K), -1e30)
    for pos in range(npos):
        for d in range(10):
            for s in range(_S):
                j = (pos * 10 + d) * _S + s
                wself = 0.62 if s < _S - 1 else 0.74
                prev_w = []
                tot = wself
                if s >= 1:
                    tot += 0.33
                if s >= 2:
                    tot += 0.05
                if pos > 0 and s in (0, 1):
                    for pd in range(10):
                        for ds in (_S - 1, _S - 2, _S - 3):
                            w = (0.42 if ds == _S - 1 else 0.06) if s == 0 else (0.03 if ds == _S - 1 else 0.015)
                            prev_w.append((((pos - 1) * 10 + pd) * _S + ds, w))
                            tot += w
                SRC[0, j] = j
                LW[0, j] = math.log(wself / tot)
                if s >= 1:
                    SRC[1, j] = j - 1
                    LW[1, j] = math.log(0.33 / tot)
                if s >= 2:
                    SRC[2, j] = j - 2
                    LW[2, j] = math.log(0.05 / tot)
                for idx_p, (src_idx, w) in enumerate(prev_w):
                    SRC[3 + idx_p, j] = src_idx
                    LW[3 + idx_p, j] = math.log(w / tot)
    init = np.full(K, -1e30)
    for d in range(10):
        init[d * _S] = -math.log(10.0)
    mx = float(np.max(init))
    init -= mx + math.log(float(np.sum(np.exp(init - mx))))
    idx_map = np.zeros(K, dtype=np.int64)
    for pos in range(npos):
        for d in range(10):
            for s in range(_S):
                idx_map[(pos * 10 + d) * _S + s] = d * _S + s
    result = (K, SRC, LW, init, idx_map)
    with _CACHE_LOCK:
        _LATTICE_CACHE[npos] = result
    return result


def _viterbi_seg_scores(X: np.ndarray, mus: np.ndarray, vas: np.ndarray, npos: int) -> Tuple[np.ndarray, list]:
    K, SRC, LW, init, idx_map = _build_lattice_trans(npos)
    em40 = _log_gauss(X, mus.reshape(10 * _S, _D), vas.reshape(10 * _S, _D))
    em = em40[:, idx_map]
    T = len(X)
    if T < 8:
        return np.full((npos, 10), -20.0), [-1] * npos
    dp = np.empty((T, K), dtype=np.float64)
    back = np.zeros((T, K), dtype=np.int32)
    dp[0] = init + em[0]
    arangeK = np.arange(K)
    for t in range(1, T):
        cand = dp[t - 1][SRC] + LW
        best_r = np.argmax(cand, axis=0)
        dp[t] = cand[best_r, arangeK] + em[t]
        back[t] = SRC[best_r, arangeK]
    st = int(np.argmax(dp[T - 1]))
    path = [st]
    for t in range(T - 1, 0, -1):
        path.append(int(back[t, path[-1]]))
    path.reverse()
    path_arr = np.asarray(path)
    bounds = []
    for p in range(npos):
        frames = np.where(path_arr // (10 * _S) == p)[0]
        if len(frames) == 0:
            bounds.append((int(T * p / npos), max(int(T * (p + 1) / npos), int(T * p / npos) + 4)))
        else:
            bounds.append((int(frames[0]), int(frames[-1]) + 1))
    fixed = []
    prev_b = 0
    for p in range(npos):
        a, b = bounds[p]
        a = max(a, prev_b)
        b = max(b, a + 4)
        b = min(b, T)
        a = min(a, max(0, b - 4))
        fixed.append((a, b))
        prev_b = b

    pred = []
    for p in range(npos):
        frames = np.where(path_arr // (10 * _S) == p)[0]
        if len(frames) == 0:
            pred.append(-1)
        else:
            ds = (path_arr[frames] // _S) % 10
            pred.append(int(np.bincount(ds, minlength=10).argmax()))

    em10 = em40.reshape(T, 10, _S)
    seg_cache: Dict[Tuple[int, int], np.ndarray] = {}

    def seg_ll(a: int, b: int) -> np.ndarray:
        key = (a, b)
        if key in seg_cache:
            return seg_cache[key]
        if b - a < 3:
            out = np.full(10, -20.0)
        else:
            alpha = np.full((10, _S), -1e30)
            alpha[:, 0] = 0.0
            alpha += em10[a]
            for t in range(a + 1, b):
                alpha = np.max(alpha[:, :, None] + TLOG_S[None, :, :], axis=1) + em10[t]
            out = np.maximum(alpha[:, _S - 1], alpha[:, _S - 2] + math.log(0.35)) / (b - a)
        seg_cache[key] = out
        return out

    ll = np.zeros((npos, 10))
    nudges = ((-2, 0), (0, -2), (0, 2), (2, 0), (0, 0))
    for p in range(npos):
        a0, b0 = fixed[p]
        best = np.full(10, -1e30)
        for da, db in nudges:
            a = int(np.clip(a0 + da, 0, T - 5))
            b = int(np.clip(b0 + db, a + 4, T))
            best = np.maximum(best, seg_ll(a, b))
        ll[p] = best
    return ll, pred


def score_content(source: Any, sr: Optional[int] = None, target_digits: str = '',
                  content_threshold: float = DEFAULT_CONTENT_THRESHOLD,
                  model_path: Optional[str] = None) -> Dict[str, Any]:
    """校验一段音频是否朗读了 ``target_digits`` 数字口令（仅内容维度，不含声纹身份）。

    ``source`` 可为 WAV 路径 / bytes / ``(waveform, sr)`` 元组。
    """
    target = normalize_digits(target_digits)
    if not target or not target.isdigit():
        return {'passed': False, 'score': -99.0, 'threshold': float(content_threshold),
                'predicted': '', 'reason': '目标口令为空或格式非法', 'duration': 0.0}
    try:
        if isinstance(source, tuple) and len(source) == 2:
            wav, in_sr = np.asarray(source[0], dtype=np.float32).reshape(-1), int(source[1])
        else:
            wav, in_sr = audio_utils.read_wav(source)
        wav, sr2 = audio_utils.resample(wav, in_sr, 16000)
    except Exception as exc:
        return {'passed': False, 'score': -99.0, 'threshold': float(content_threshold),
                'predicted': '', 'reason': f'音频读取失败: {exc}', 'duration': 0.0}

    dur = float(len(wav)) / float(sr2)
    if dur < 0.5 or dur > 30.0:
        return {'passed': False, 'score': -99.0, 'threshold': float(content_threshold),
                'predicted': '', 'reason': f'录音时长 {dur:.2f}s 不在合理范围（0.5~30s）', 'duration': dur}
    if float(np.sqrt(np.mean(wav ** 2))) < 0.004:
        return {'passed': False, 'score': -99.0, 'threshold': float(content_threshold),
                'predicted': '', 'reason': '录音音量过低或未检测到语音', 'duration': dur}

    mus, vas, gmu, gsd = load_model(model_path)
    w = compress_pauses(wav, sr2)
    if len(w) < int(0.25 * sr2):
        return {'passed': False, 'score': -99.0, 'threshold': float(content_threshold),
                'predicted': '', 'reason': '有效语音过短', 'duration': dur}
    X = (_raw_feat(w, sr2) - gmu) / gsd
    ll, pred = _viterbi_seg_scores(X, mus, vas, len(target))
    per_slot = []
    for p, ch in enumerate(target):
        d = int(ch)
        other_max = max(float(ll[p, k]) for k in range(10) if k != d)
        per_slot.append(float(ll[p, d] - other_max))
    mean_llr = float(np.mean(per_slot))
    passed = mean_llr >= float(content_threshold)
    return {
        'passed': bool(passed),
        'score': mean_llr,
        'threshold': float(content_threshold),
        'predicted': ''.join(str(x) for x in pred),
        'target': target,
        'per_slot_llr': [round(s, 3) for s in per_slot],
        'duration': dur,
        'reason': '' if passed else f'口令内容不匹配（得分 {mean_llr:.2f} 低于阈值 {content_threshold:.2f}，请按屏幕数字重新清晰朗读）',
    }


def prepare_voice_factor_audio(audio_source: Any, target_digits: Optional[str] = None,
                               content_threshold: float = DEFAULT_CONTENT_THRESHOLD) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[np.ndarray, int]]]:
    """为同一音频的多候选声纹循环预先计算口令内容分数与 16kHz 重采样波形（只算一次）。"""
    content = None
    if target_digits is not None:
        content = score_content(audio_source, target_digits=target_digits,
                                content_threshold=content_threshold)
    pair = None
    try:
        w, sr = audio_utils.read_wav(audio_source)
        w16, sr16 = audio_utils.resample(w, sr, 16000)
        pair = (np.asarray(w16, dtype=np.float32).reshape(-1), int(sr16 or 16000))
    except Exception:
        pair = None
    return content, pair


def verify_voice_factor(
    service: Any,
    store: Any,
    subject: str,
    audio_source: Any,
    target_digits: Optional[str] = None,
    *,
    voice_threshold: Optional[float] = None,
    content_threshold: float = DEFAULT_CONTENT_THRESHOLD,
    require_liveness: bool = False,
    precomputed_content: Optional[Dict[str, Any]] = None,
    precomputed_pair: Optional[Tuple[np.ndarray, int]] = None,
) -> Dict[str, Any]:
    """组合核验声纹因子：指定 ``target_digits`` 时先做文本挑战，再做 1:1 声纹比对。

    仅接受 ``mfcc-vp2`` 新版声纹模板；旧版 ``mfcc-stats+pitch`` 模板因区分度不足拒绝使用。
    ``device_id=None`` 跨设备匹配 Web/边缘已录入模板。
    多候选循环调用方可先算一次口令内容校验（``precomputed_content``）与重采样波形
    （``precomputed_pair``）复用，避免每个候选重复跑内容识别与 WAV 解码。
    """
    from biometrics.engines.voiceprint import (
        find_v2_voice_template, has_any_voice_template,
    )
    from biometrics.types import BioSample

    def _load_pair(src: Any) -> Tuple[np.ndarray, int]:
        if isinstance(src, tuple) and len(src) == 2:
            w, in_sr = np.asarray(src[0], dtype=np.float32).reshape(-1), int(src[1])
        else:
            w, in_sr = audio_utils.read_wav(src)
        return audio_utils.resample(w, in_sr, 16000)

    v2_tmpl = find_v2_voice_template(store, subject, device_id=None)
    if v2_tmpl is None:
        if has_any_voice_template(store, subject):
            return {
                'passed': False, 'content_passed': None, 'voice_passed': False,
                'reason': '声纹模板为旧版格式，安全起见不参与核验，请重新录入声纹',
            }
        return {'passed': False, 'content_passed': None, 'voice_passed': False,
                'reason': '该人员尚未录入可用的新版声纹模板'}

    content = None
    if target_digits is not None or precomputed_content is not None:
        if precomputed_content is not None:
            content = precomputed_content
        else:
            content = score_content(audio_source, target_digits=target_digits,
                                    content_threshold=content_threshold)
        if not content.get('passed'):
            return {
                'passed': False, 'content_passed': False, 'voice_passed': None,
                'content': content, 'reason': content.get('reason', '口令内容不匹配'),
            }

    try:
        wav, sr = precomputed_pair if precomputed_pair is not None else _load_pair(audio_source)
    except Exception as exc:
        return {
            'passed': False,
            'content_passed': bool(content['passed']) if content else None,
            'voice_passed': False, 'reason': f'音频读取失败: {exc}',
        }

    engine = service.registry.resolve('voiceprint')
    th = float(voice_threshold) if voice_threshold is not None else float(engine.threshold)
    sample = BioSample.audio(np.asarray(wav, dtype=np.float32), int(sr))
    r = service.match_one(
        'voiceprint', sample, device_id=None,
        candidates=[(subject, v2_tmpl)],
        threshold=th, require_liveness=require_liveness,
    )
    voice_ok = bool(r.passed)
    content_ok = bool(content['passed']) if content else True
    passed = voice_ok and content_ok
    detail_reason = ''
    if isinstance(r.details, dict):
        detail_reason = str(r.details.get('reason') or '')
    if not passed and not detail_reason:
        detail_reason = f'声纹相似度不足（{r.score:.3f} < {th:.3f}）'
    return {
        'passed': passed,
        'voice_passed': voice_ok,
        'voice_score': float(r.score),
        'voice_threshold': th,
        'content_passed': content_ok if target_digits is not None else None,
        'content': content,
        'reason': '' if passed else detail_reason,
    }


def calibrate_thresholds(genuine_scores: Sequence[float], impostor_scores: Sequence[float],
                         target_far: float = 0.01) -> Dict[str, Any]:
    """基于实测同人/异人分数曲线计算 EER 与指定目标 FAR 下的推荐工作阈值。

    说明：``evaluate_thresholds`` 返回的 ``threshold_at_far_1pct`` 字段固定对应 1% FAR，
    这里额外按调用者传入的 ``target_far``（默认 0.01）在 ROC 曲线上选 FRR 最低的点。
    """
    ev = evaluate_thresholds(genuine_scores, impostor_scores)
    if 'error' in ev:
        return ev
    ths = ev.get('thresholds') or []
    fars = ev.get('far') or []
    frrs = ev.get('frr') or []
    best_th = float(ev['eer_threshold'])
    best_frr = 1.0
    found = False
    for t, f, r in zip(ths, fars, frrs):
        if float(f) <= float(target_far) + 1e-12:
            if not found or float(r) < best_frr or (abs(float(r) - best_frr) < 1e-9 and float(t) > best_th):
                best_th, best_frr, found = float(t), float(r), True
    ev['target_far'] = float(target_far)
    ev['recommended_threshold'] = round(best_th, 4)
    ev['recommended_frr'] = round(best_frr, 4)
    ev['recommended_far'] = round(min(float(f) for t, f in zip(ths, fars) if abs(t - best_th) < 1e-6) if any(abs(t - best_th) < 1e-6 for t in ths) else 0.0, 4)
    return ev
