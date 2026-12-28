"""声纹模态引擎。

- **基线（mfcc-vp2，version=2）**：无整句 CMVN 的 MFCC(c1..c19) 均值/标准差 +
  中心化对数梅尔谱形 + 基频半音分位数轮廓，各块按固定参考分布 z-score 去直流偏置
  后分块单位归一、加权拼接再 L2 归一，余弦比对。
  旧版 ``mfcc-stats+pitch`` 因 logmel/pitch/std 带巨大共同直流偏置导致任意两人
  余弦都 ≈0.98（EER≈40%，几乎无区分度），已弃用且通过 ``compare`` 后端校验拒绝混比。
- **可插拔**：``VoiceprintEngine(backend=...)`` 可注入 ECAPA-TDNN / WeSpeaker /
  Resemblyzer 等后端（输入 waveform, sr，输出定长向量），框架其余部分不变。
- **防录音重放**：频谱平坦度、高频能量、循环自相关三项启发式仅作辅助信号；
  现场核验推荐叠加 ``biometrics.voice_challenge`` 随机数字口令文本挑战。
"""

from __future__ import annotations

import math
import os
from typing import Any, Callable, Dict, Optional, Tuple

import numpy as np

from ..base import ModalityEngine, aggregate_vectors, clip01, cosine_score, l2norm
from ..types import BioSample, BioTemplate, LivenessReport, ModalitySpec, QualityReport
from . import audio_utils


VOICE_SPEC = ModalitySpec(
    name='voiceprint',
    label='声纹',
    kind='audio',
    description='MFCC 统计池化基线，支持注入 ECAPA-TDNN 等深度说话人嵌入后端。',
    hardware='驻极体麦克风阵列、USB 会议麦',
    supports_liveness=True,
    default_threshold=0.73,
    security_level=2,
)

SpeakerBackend = Callable[[np.ndarray, int], np.ndarray]

# 声纹基线 v2 标识：写入模板 meta['backend'] 与 store 的 backend 列，用于隔离旧版模板
VOICE_BACKEND_V2 = 'mfcc-vp2'

# 固定参考分布（由多音色参考语料的统计量离线计算并冻结，保证端云特征尺度一致）
_REF_M_MU = np.array([8.48733, 1.07114, -0.26651, -3.24746, -1.20112, -0.33966, -2.38095, -1.32324, -1.81945, -1.5046, -0.98844, -0.72817, -0.46205, -0.28911, -0.23496, -0.1076, 0.19287, -0.08127, 0.17449], dtype=np.float32)
_REF_M_SD = np.array([2.63643, 2.79044, 3.02374, 1.07959, 0.91342, 2.25767, 1.15694, 1.22772, 1.07213, 0.96898, 0.65807, 0.86328, 0.74479, 0.72949, 0.69346, 0.61894, 0.48357, 0.43316, 0.35521], dtype=np.float32)
_REF_S_MU = np.array([6.2104, 4.71489, 4.36518, 2.59614, 1.87174, 1.84098, 1.94186, 1.34363, 1.34702, 1.39257, 1.26602, 1.26533, 1.17163, 1.28215, 1.11245, 1.08172, 0.98702, 1.17715, 0.88957], dtype=np.float32)
_REF_S_SD = np.array([2.34906, 1.54164, 1.10942, 1.1027, 0.36379, 0.54911, 0.40659, 0.27074, 0.42709, 0.28955, 0.26732, 0.37398, 0.32246, 0.57516, 0.61116, 0.44003, 0.44712, 0.52032, 0.38983], dtype=np.float32)
_REF_L_SD = np.array([3.2667, 2.18718, 1.35621, 1.36744, 0.85905, 0.67261, 1.13073, 1.00364, 1.06646, 1.13693, 1.21018, 1.01347, 0.93877, 0.56782, 0.5611, 0.89558, 1.22335, 1.14686, 0.9432, 0.69559, 0.88707, 0.86147, 0.94472, 1.13412, 1.01348, 1.20392], dtype=np.float32)
_REF_P_MU = np.array([4.6231, 7.217, 10.49171, 12.63769, 13.76676, 9.14365], dtype=np.float32)
_REF_P_SD = np.array([6.06052, 6.38876, 6.27331, 6.38514, 6.15218, 2.17824], dtype=np.float32)
_V2_BANK = audio_utils.mel_filterbank(16000, 400, n_mels=26, fmin=80.0, fmax=7600.0)
_V2_DCT = audio_utils.dct_matrix(20, 26)


def _v2_pitch_contour(wav: np.ndarray, sr: int) -> np.ndarray:
    """基频分位数（半音，相对 120Hz）+ 音高跨度：对音色音高轮廓稳定且对增益不敏感。"""
    frame_len, hop = int(0.04 * sr), int(0.02 * sr)
    frames = audio_utils.frame_signal(wav, frame_len, hop)
    lag_min, lag_max = max(2, int(sr / 400.0)), min(frame_len - 1, int(sr / 60.0))
    f0s = []
    for frame in frames:
        f = frame - frame.mean()
        if float(np.sqrt(np.mean(f ** 2))) < 0.004:
            continue
        ac = np.correlate(f, f, mode='full')[frame_len - 1:]
        if ac[0] < 1e-8:
            continue
        seg = ac[lag_min:lag_max]
        if seg.size == 0:
            continue
        if float(seg.max() / (ac[0] + 1e-8)) < 0.45:
            continue
        f0s.append(sr / float(lag_min + int(np.argmax(seg))))
    if len(f0s) < 8:
        return np.zeros(6, dtype=np.float32)
    q = np.percentile(np.asarray(f0s, dtype=np.float32), [10, 25, 50, 75, 90])
    qs = 12.0 * np.log2(np.maximum(q, 40.0) / 120.0)
    return np.array([qs[0], qs[1], qs[2], qs[3], qs[4], float(qs[4] - qs[0])], dtype=np.float32)


def _v2_embedding(wav: np.ndarray, sr: int) -> np.ndarray:
    """70 维去直流偏置声纹向量（各块单位归一后按权重拼接）。"""
    spec = audio_utils.power_spectrogram(wav, sr, 400, 160)
    logmel = np.log(np.maximum(spec @ _V2_BANK.T, 1e-10))
    ceps = (logmel @ _V2_DCT.T)[:, 1:20]  # c1..c19，保留声道外谱包络绝对位置，不做整句 CMVN
    mask = audio_utils.vad_mask(wav, 400, 160, rel_threshold=0.03)
    if mask.sum() < 10:
        mask = np.ones(len(ceps), dtype=bool)
    n = min(len(ceps), len(mask))
    ceps_v, logmel_v = ceps[:n][mask[:n]], logmel[:n][mask[:n]]
    m = ceps_v.mean(axis=0)
    s = ceps_v.std(axis=0)
    lm = logmel_v.mean(axis=0)
    lm = lm - lm.mean()
    pc = _v2_pitch_contour(wav, sr)
    a = l2norm((m - _REF_M_MU) / _REF_M_SD)
    b = l2norm((s - _REF_S_MU) / _REF_S_SD)
    c = l2norm(lm / _REF_L_SD)
    d = l2norm((pc - _REF_P_MU) / _REF_P_SD)
    return l2norm(np.concatenate([1.0 * a, 0.4 * b, 0.5 * c, 0.7 * d]))


def is_v2_voice_template(t: Optional[BioTemplate]) -> bool:
    """判断模板是否为安全的新版（mfcc-vp2）声纹嵌入（不受 HybridEngine 覆写 backend 影响）。"""
    meta = (t.meta or {}) if t is not None else {}
    return meta.get('feature_backend') == VOICE_BACKEND_V2 and int(meta.get('vp_version') or 0) >= 2


def find_v2_voice_template(store: Any, subject: str, device_id: Optional[str] = None) -> Optional[BioTemplate]:
    """跨 device_id / backend 行查找主体质量最高的 v2 声纹模板（忽略旧版低质量/遗留模板干扰）。"""
    sql = "SELECT template, quality FROM bio_templates WHERE subject=? AND modality='voiceprint'"
    args = [str(subject)]
    if device_id:
        sql += ' AND device_id=?'
        args.append(device_id)
    best = None
    best_q = -1.0
    with store._lock, store._conn() as conn:
        rows = conn.execute(sql, tuple(args)).fetchall()
    for r in rows:
        try:
            t = BioTemplate.decode(store.cipher.decrypt(r['template']))
        except Exception:
            continue
        if is_v2_voice_template(t) and float(r['quality'] or 0) >= best_q:
            best, best_q = t, float(r['quality'] or 0)
    return best


def has_any_voice_template(store: Any, subject: str, device_id: Optional[str] = None) -> bool:
    sql = "SELECT 1 FROM bio_templates WHERE subject=? AND modality='voiceprint'"
    args = [str(subject)]
    if device_id:
        sql += ' AND device_id=?'
        args.append(device_id)
    with store._lock, store._conn() as conn:
        row = conn.execute(sql + ' LIMIT 1', tuple(args)).fetchone()
    return row is not None


class VoiceprintEngine(ModalityEngine):
    spec = VOICE_SPEC

    def __init__(self, backend: Optional[SpeakerBackend] = None,
                 sample_rate: int = 16000, min_seconds: float = 1.0):
        self.backend = backend
        self.sample_rate = sample_rate
        self.min_seconds = min_seconds

    # ------------------------------------------------------------------
    def _load(self, sample: BioSample) -> Tuple[np.ndarray, int]:
        if sample.kind == 'audio':
            wav, sr = audio_utils.read_wav(sample.data)
        elif sample.kind == 'image':
            raise ValueError('声纹需要音频样本')
        else:
            wav, sr = audio_utils.read_wav(sample.data)
        wav, sr = audio_utils.resample(wav, sr, self.sample_rate)
        return wav, sr

    @staticmethod
    def _trim_silence(wav: np.ndarray, sr: int) -> np.ndarray:
        """按帧能量裁掉首尾静音，保留中间停顿。"""
        frame_len, hop = int(0.025 * sr), int(0.010 * sr)
        mask = audio_utils.vad_mask(wav, frame_len, hop)
        if not mask.any():
            return wav
        idx = np.where(mask)[0]
        start = max(int(idx[0] * hop) - frame_len // 2, 0)
        end = min(int(idx[-1] * hop) + frame_len, len(wav))
        return wav[start:end]

    # ------------------------------------------------------------------
    def quality(self, sample: BioSample) -> QualityReport:
        try:
            wav, sr = self._load(sample)
        except Exception as exc:
            return QualityReport(0.0, False, {}, [f'音频读取失败: {exc}'])
        report = audio_utils.audio_quality(wav, sr, self.min_seconds)
        if report.metrics.get('voiced_ratio', 0) < 0.12:
            report.passed = False
            report.issues.append('几乎无人声')
        return report

    def extract(self, sample: BioSample) -> BioTemplate:
        wav, sr = self._load(sample)
        wav = self._trim_silence(wav, sr)
        report = audio_utils.audio_quality(wav, sr, self.min_seconds)
        if not report.passed:
            raise ValueError('音频质量不合格：' + '；'.join(report.issues or ['未通过质量门控']))

        version = 1
        if self.backend is not None:
            emb = l2norm(np.asarray(self.backend(wav, sr), dtype=np.float32))
            meta = {'backend': 'custom', 'feature_backend': 'custom', 'duration': len(wav) / sr}
        else:
            emb = _v2_embedding(wav, sr)
            version = 2
            # backend='model' 遵循 store/HybridEngine 路由列约定；算法版本独立记在 feature_backend/vp_version
            meta = {'backend': 'model', 'feature_backend': VOICE_BACKEND_V2, 'vp_version': 2,
                    'dim': int(emb.size), 'duration': len(wav) / sr}

        return BioTemplate(
            modality=self.name,
            version=version,
            arrays={'embedding': emb.reshape(1, -1)},
            meta=meta,
            quality=report.score,
        )

    def aggregate(self, templates) -> BioTemplate:
        """多样本聚合：基类 aggregate 会丢弃 meta，这里保留声纹版本标识防止聚合后混入旧尺度。"""
        valid = [t for t in templates if t is not None and 'embedding' in t.arrays]
        if not valid:
            raise ValueError('没有可用模板')
        if len(valid) == 1:
            return valid[0]
        vecs = [t.arrays['embedding'].reshape(-1) for t in valid]
        if all(is_v2_voice_template(t) for t in valid):
            vecs = [t.arrays['embedding'].reshape(-1) for t in valid if is_v2_voice_template(t)]
        emb = l2norm(aggregate_vectors(vecs))
        meta = dict(valid[0].meta or {})
        meta.update({'samples': len(vecs), 'aggregated': True})
        return BioTemplate(
            modality=self.name,
            version=2 if meta.get('vp_version') == 2 else 1,
            arrays={'embedding': emb.reshape(1, -1)},
            meta=meta,
            quality=float(np.mean([t.quality for t in valid])),
        )

    def compare(self, a: BioTemplate, b: BioTemplate) -> float:
        if 'embedding' not in a.arrays or 'embedding' not in b.arrays:
            return 0.0
        # 新旧声纹向量空间不兼容：任一方是 v2 另一方不是时拒绝比对（返回 0 分，fail-closed）
        va, vb = is_v2_voice_template(a), is_v2_voice_template(b)
        if va != vb:
            return 0.0
        if not va:
            # 两个旧模板之间的比对仅在都明确属于旧基线算法标签时允许（兼容非安全场景离线评估）
            ba_old = str((a.meta or {}).get('feature_backend') or (a.meta or {}).get('backend') or 'model')
            bb_old = str((b.meta or {}).get('feature_backend') or (b.meta or {}).get('backend') or 'model')
            if ba_old != bb_old and not ({ba_old, bb_old} <= {'model', 'mfcc-stats+pitch'}):
                return 0.0
        return cosine_score(a.arrays['embedding'].reshape(-1), b.arrays['embedding'].reshape(-1))

    # ------------------------------------------------------------------
    def liveness(self, sample: BioSample) -> LivenessReport:
        """录音重放启发式：过于平坦的频谱、缺失高频、强循环周期都提示可疑。"""
        try:
            wav, sr = self._load(sample)
        except Exception as exc:
            return LivenessReport(False, 0.0, 'heuristic', [f'音频读取失败: {exc}'])

        flatness = audio_utils.spectral_flatness(wav, sr)
        hf = audio_utils.high_freq_ratio(wav, sr, 3500.0)
        # 自相关找 0.4s 以上的强周期（循环播放特征）
        max_lag = min(len(wav) - 1, int(sr * 2.0))
        min_lag = int(sr * 0.4)
        periodicity = 0.0
        if max_lag > min_lag:
            x = wav - wav.mean()
            ac = np.correlate(x, x, mode='full')[len(x) - 1:]
            denom = ac[0] + 1e-9
            lag_range = ac[min_lag:max_lag]
            if lag_range.size:
                periodicity = float(np.max(lag_range) / denom)

        reasons = []
        score = 1.0
        if flatness > 0.55:
            score -= 0.25
            reasons.append('频谱过于平坦，疑似合成/回放')
        if hf < 0.08:
            score -= 0.20
            reasons.append('高频能量缺失，疑似扬声器回放')
        if periodicity > 0.55:
            score -= 0.35
            reasons.append('检测到强循环周期，疑似录音重放')
        if len(wav) / sr < 0.8:
            score -= 0.20
            reasons.append('语音过短，无法可靠判断')

        passed = score >= 0.55
        return LivenessReport(
            passed=passed, score=clip01(score), mode='heuristic',
            reasons=reasons + ['声纹 PAD 为启发式，生产环境建议叠加文本相关挑战'],
            spoof_type='replay' if periodicity > 0.55 else '',
        )

    @staticmethod
    def default_backend_hint() -> Dict[str, Any]:
        return {
            'recommended': 'ECAPA-TDNN / WeSpeaker / Resemblyzer',
            'env': 'CAOS_SPEAKER_ONNX（可选，指向导出的 ONNX 说话人模型）',
        }
