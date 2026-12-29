"""签名模态引擎：静态笔迹 + 动态书写过程双通道，按输入方式分通道建模。

- **输入方式通道**：``mouse``（鼠标/触控板）、``touch``（触摸屏手指）、``pen``（数位笔/触控笔）。
  不同硬件的触点采样率、摩擦手感与压力分布不同，基准按通道独立保存，不混成一份平均轨迹。
- **多基准库**：每种输入方式最多保留 3 份真实基准副本（Exemplar Bank），比对取前 2 名均值，
  避免把不同次书写的坐标直接平均导致轮廓模糊。
- **静态**：墨迹相对纸面背景提取（透明底自动合成白底），保持宽高比缩放至 128×64；
  使用低阶 DCT、方向直方图交集、密度网格与小平移 NCC，不再套用相机曝光门控。
- **动态**：按笔分段弧长重采样（抬笔不连线），位置 DTW 只算 x/y，笔序作为对齐约束；
  速度按弧长等距插值时间计算，与设备采样率无关；压感仅在双方都有真实压感时参与。
- **v2 兼容**：每份基准同时保存旧版 ``l_*`` 特征，遇到 v2 模板时自动走旧口径比对。

坐标与字段约定：
``strokes`` 支持扁平字典列表、元组列表、分笔二维列表或 ``(N,k)`` 数组。
每个字典点可含 ``x, y, t, pressure, stroke``，可选 ``input_type``/``pointerType``。
``t`` 默认单位秒（``t_unit='ms'`` 时按毫秒处理）；``input_type`` 放在 ``BioSample.meta`` 或
样本字典 ``data['input_type']`` 中。画布逻辑宽高可选 ``canvas_w``/``canvas_h``（默认逻辑框 1000×400）。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ..base import ImageEngine, clip01, cosine_score, l2norm
from ..types import BioSample, BioTemplate, LivenessReport, ModalitySpec, QualityReport

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None


SIGN_SPEC = ModalitySpec(
    name='signature',
    label='签名',
    kind='strokes',
    description='静态字形 + 笔顺轨迹与书写节奏（笔序/停顿/速度），鼠标、触摸屏、触控板直接手写，压感笔可选。',
    hardware='屏幕手写（鼠标/触摸屏/触控板/触控笔均可，无需数位板）',
    supports_liveness=True,
    default_threshold=0.60,
    security_level=3,
)

CHANNEL_KEYS = ('mouse', 'touch', 'pen', 'default')
INPUT_CHANNELS = ('mouse', 'touch', 'pen')
MAX_EXEMPLARS_PER_CHANNEL = 3
TEMPLATE_SCHEMA = 3
MAX_RAW_POINTS = 12000

_RHY_SCALE = np.array(
    [0.30, 0.30, 0.20, 0.25, 0.28, 0.35, 0.12, 0.22, 0.16, 1.0, 0.14, 0.30],
    dtype=np.float64,
)
_RHY_WEIGHT = np.array(
    [1.0, 1.0, 1.2, 0.6, 0.6, 0.8, 0.5, 1.2, 1.2, 1.8, 0.6, 0.8],
    dtype=np.float64,
)
_EXEMPLAR_KEY_RE = re.compile(r'^([a-z0-9_]+)__(\d+)__(\w+)$')


def canonical_input_type(value: Any) -> str:
    text = str(value or '').strip().lower()
    mapping = {
        'mouse': 'mouse', 'touchpad': 'mouse', 'trackpad': 'mouse',
        'touch': 'touch', 'finger': 'touch', 'touchscreen': 'touch',
        'pen': 'pen', 'stylus': 'pen', 'digitizer': 'pen', 'tablet': 'pen',
    }
    return mapping.get(text, '')


def _ck_of(input_type: str) -> str:
    return input_type if input_type in INPUT_CHANNELS else 'default'


# 各输入通道的书写时长画像：上限(秒)、质量满分平台(lo, hi)、衰减系数、活体时长满分上限。
# 鼠标/触控板控制光标写中文名本就慢，且常中途停顿或点「撤销上一笔」；
# 不能套用笔/触屏的 60s 硬拒与 6s 满分线，导致慢慢写反而被质量分压到不及格。
_DURATION_PROFILES = {
    'mouse': (240.0, 0.6, 30.0, 1.2, 60.0),
    'touch': (120.0, 0.6, 15.0, 1.1, 60.0),
    'pen': (90.0, 0.5, 10.0, 0.9, 45.0),
}
_DEFAULT_DURATION_PROFILE = (120.0, 0.6, 12.0, 1.0, 45.0)


def _plateau(value: float, lo: float, hi: float, decay: float) -> float:
    if lo <= value <= hi:
        return 1.0
    ref = lo if value < lo else hi
    return float(math.exp(-abs(math.log(max(value, 1e-6) / max(ref, 1e-6))) / max(decay, 1e-3)))


@dataclass
class _ParsedPoints:
    arr: np.ndarray               # (N,5): x, y, t(s), pressure, sequential_stroke_id
    input_type: str               # mouse / touch / pen / ''
    mixed_pointer_types: bool
    pressure_supplied: bool
    canvas_w: Optional[float]
    canvas_h: Optional[float]


class SignatureEngine(ImageEngine):
    spec = SIGN_SPEC
    schema = TEMPLATE_SCHEMA
    max_exemplars_per_channel = MAX_EXEMPLARS_PER_CHANNEL

    def __init__(self, canvas: Tuple[int, int] = (128, 64), resample_points: int = 64):
        self.canvas_w, self.canvas_h = canvas
        self.resample_points = int(resample_points)
        self.legacy_points = 32

    # ------------------------------------------------------------------
    # 输入解析
    # ------------------------------------------------------------------
    @staticmethod
    def _raw_strokes(sample: BioSample) -> Any:
        data = sample.data
        if sample.kind == 'strokes' and isinstance(data, dict):
            return data.get('strokes')
        if sample.kind == 'strokes':
            return data
        return None

    @classmethod
    def _parse_points(cls, sample: BioSample) -> Optional[_ParsedPoints]:
        raw = cls._raw_strokes(sample)
        if raw is None:
            return None
        if isinstance(raw, dict):
            raw = raw.get('strokes', raw.get('points'))
        if isinstance(raw, np.ndarray):
            raw = raw.tolist()
        if not isinstance(raw, (list, tuple)) or not raw:
            return None

        data = sample.data if isinstance(sample.data, dict) else {}
        meta = sample.meta or {}
        t_unit = str(meta.get('t_unit') or data.get('t_unit') or '').lower()
        canvas_w = meta.get('canvas_w', data.get('canvas_w'))
        canvas_h = meta.get('canvas_h', data.get('canvas_h'))
        try:
            canvas_w = float(canvas_w) if canvas_w else None
            canvas_h = float(canvas_h) if canvas_h else None
        except Exception:
            canvas_w = canvas_h = None

        # 兼容 Qt / 旧 SDK 的“分笔二维列表”以及 {'points': [...]} 笔画包装
        nested = False
        first = raw[0]
        if isinstance(first, dict) and isinstance(first.get('points'), (list, tuple)):
            nested = True
        elif isinstance(first, (list, tuple)) and first and isinstance(first[0], (list, tuple, dict)):
            nested = True

        sequences = raw if nested else [raw]
        rows: List[List[float]] = []
        point_types: List[str] = []
        pressure_supplied = False
        for s_idx, seq in enumerate(sequences):
            if isinstance(seq, dict):
                seq = seq.get('points') or []
            if isinstance(seq, np.ndarray):
                seq = seq.tolist()
            for p in seq:
                pointer_type = ''
                pressure = 0.5
                t_val = None
                stroke_id = float(s_idx)
                if isinstance(p, dict):
                    try:
                        x_val = float(p['x'])
                        y_val = float(p['y'])
                    except Exception:
                        continue
                    raw_t = p.get('t', p.get('timestamp'))
                    t_val = float(raw_t) if raw_t is not None else len(rows) * 0.01
                    has_p = 'pressure' in p or 'p' in p
                    if has_p:
                        try:
                            pressure = float(p.get('pressure', p.get('p', 0.5)))
                            pressure_supplied = True
                        except Exception:
                            pressure = 0.5
                    pointer_type = canonical_input_type(
                        p.get('input_type', p.get('pointerType', p.get('pointer_type', ''))))
                    if 'stroke' in p and not nested:
                        try:
                            stroke_id = float(p['stroke'])
                        except Exception:
                            pass
                    elif 'stroke_id' in p and not nested:
                        try:
                            stroke_id = float(p['stroke_id'])
                        except Exception:
                            pass
                else:
                    try:
                        seq_p = list(p)
                        if len(seq_p) < 2:
                            continue
                        x_val, y_val = float(seq_p[0]), float(seq_p[1])
                    except Exception:
                        continue
                    t_val = float(seq_p[2]) if len(seq_p) > 2 else len(rows) * 0.01
                    if len(seq_p) > 3:
                        try:
                            pressure = float(seq_p[3])
                            pressure_supplied = True
                        except Exception:
                            pressure = 0.5
                    if len(seq_p) > 4 and not nested:
                        try:
                            stroke_id = float(seq_p[4])
                        except Exception:
                            pass
                if not all(math.isfinite(v) for v in (x_val, y_val, t_val, pressure)):
                    continue
                if len(rows) >= MAX_RAW_POINTS:
                    break
                rows.append([x_val, y_val, t_val, min(max(pressure, 0.0), 1.0), stroke_id])
                if pointer_type:
                    point_types.append(pointer_type)
            if len(rows) >= MAX_RAW_POINTS:
                break

        if not rows:
            return None
        arr = np.asarray(rows, dtype=np.float64)

        # 笔画号按首次出现顺序映射为连续整数，抬笔顺序不因外部编号跳号而错乱
        order: List[float] = []
        for sid in arr[:, 4].tolist():
            if sid not in order:
                order.append(sid)
        remap = {sid: idx for idx, sid in enumerate(order)}
        arr[:, 4] = [remap[v] for v in arr[:, 4].tolist()]

        t = arr[:, 2].copy()
        t -= t[0]
        if t_unit in ('ms', 'millisecond', 'milliseconds'):
            t /= 1000.0
        elif not t_unit:
            pos_dt = np.diff(t)
            pos_dt = pos_dt[pos_dt > 0]
            if t[-1] > 60.0 and len(pos_dt) and float(np.median(pos_dt)) >= 0.5:
                t /= 1000.0

        # 仅在笔内修复非正时间间隔，绝不跨抬笔把两笔连成一笔速度
        sids = arr[:, 4]
        for sid_val in np.unique(sids):
            idx = np.where(sids == sid_val)[0]
            tt = t[idx].copy()
            pos = np.diff(tt)
            pos = pos[pos > 1e-5]
            fallback = float(np.median(pos)) if len(pos) else 0.008
            for j in range(1, len(idx)):
                if tt[j] <= tt[j - 1]:
                    tt[j] = tt[j - 1] + fallback
            t[idx] = tt
        arr[:, 2] = t

        distinct_types = set(point_types)
        mixed = len(distinct_types) > 1
        sample_it = canonical_input_type(meta.get('input_type') or data.get('input_type'))
        input_type = sample_it or (Counter(point_types).most_common(1)[0][0] if point_types else '')
        return _ParsedPoints(arr=arr, input_type=input_type, mixed_pointer_types=mixed,
                            pressure_supplied=pressure_supplied, canvas_w=canvas_w, canvas_h=canvas_h)

    @staticmethod
    def _pressure_effective(parsed: _ParsedPoints, sample: BioSample) -> bool:
        if parsed.input_type != 'pen' or not parsed.pressure_supplied:
            return False
        flag = (sample.meta or {}).get('has_pressure')
        if flag is False:
            return False
        pr = parsed.arr[:, 3]
        return bool(float(pr.max() - pr.min()) >= 0.05 and float(pr.std()) >= 0.015)

    @staticmethod
    def _points(sample: BioSample) -> Optional[np.ndarray]:
        """兼容旧测试/外部调用的点表接口，返回 (N,5)。"""
        parsed = SignatureEngine._parse_points(sample)
        return None if parsed is None else parsed.arr.astype(np.float32)

    @staticmethod
    def _static_image(sample: BioSample) -> Optional[np.ndarray]:
        if sample.kind == 'strokes' and isinstance(sample.data, dict):
            return sample.data.get('image')
        if sample.kind == 'image':
            return sample.data
        return None

    # ------------------------------------------------------------------
    # 静态墨迹提取（白底/透明底自适应，不套相机曝光规则）
    # ------------------------------------------------------------------
    @staticmethod
    def _gray_on_white(img: Any) -> np.ndarray:
        if img is None:
            raise ValueError('缺少签名图像')
        arr = np.asarray(img)
        if arr.ndim not in (2, 3) or arr.shape[0] == 0 or arr.shape[1] == 0:
            raise ValueError('签名图像格式无效')
        if np.issubdtype(arr.dtype, np.floating) and float(np.nanmax(arr)) <= 1.5:
            arr = np.clip(arr * 255.0, 0, 255)
        arr = np.clip(np.nan_to_num(arr, nan=255.0), 0, 255).astype(np.uint8)
        if arr.ndim == 2:
            return arr
        if arr.shape[2] >= 4:
            alpha = arr[:, :, 3].astype(np.float32) / 255.0
            bgr = arr[:, :, :3].astype(np.float32)
            comp = bgr * alpha[:, :, None] + 255.0 * (1.0 - alpha[:, :, None])
            gray = 0.114 * comp[:, :, 0] + 0.587 * comp[:, :, 1] + 0.299 * comp[:, :, 2]
            return np.clip(gray, 0, 255).astype(np.uint8)
        if arr.shape[2] == 1:
            return arr[:, :, 0]
        b, g, r = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
        return np.clip(0.114 * b + 0.587 * g + 0.299 * r, 0, 255).astype(np.uint8)

    def _fit_ink_to_canvas(self, soft: np.ndarray, mask: np.ndarray) -> np.ndarray:
        ys, xs = np.where(mask > 0)
        cw, ch = self.canvas_w, self.canvas_h
        canvas = np.zeros((ch, cw), dtype=np.float32)
        if len(xs) == 0:
            return canvas
        x1, x2 = max(int(xs.min()) - 1, 0), min(int(xs.max()) + 2, mask.shape[1])
        y1, y2 = max(int(ys.min()) - 1, 0), min(int(ys.max()) + 2, mask.shape[0])
        crop = soft[y1:y2, x1:x2].astype(np.float32)
        h, w = crop.shape[:2]
        scale = min((ch - 8) / max(h, 1), (cw - 8) / max(w, 1))
        nw, nh = max(2, int(round(w * scale))), max(2, int(round(h * scale)))
        nw, nh = min(nw, cw), min(nh, ch)
        resized = cv2.resize(crop, (nw, nh), interpolation=cv2.INTER_AREA)
        ox, oy = (cw - nw) // 2, (ch - nh) // 2
        canvas[oy:oy + nh, ox:ox + nw] = np.clip(resized, 0.0, 1.0)
        return canvas

    def _ink_from_image(self, img: Any) -> Tuple[np.ndarray, np.ndarray, Dict[str, float]]:
        gray = self._gray_on_white(img)
        h, w = gray.shape[:2]
        ksize = max(15, (min(h, w) // 12) | 1)
        bg = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, np.ones((ksize, ksize), np.uint8))
        dark = np.clip(bg.astype(np.float32) - gray.astype(np.float32), 0.0, 255.0)
        otsu, _ = cv2.threshold(dark.astype(np.uint8), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        threshold = max(float(otsu), 14.0)
        mask = (dark >= threshold).astype(np.uint8)

        # 清除孤立噪点/扫描污点，不腐蚀真实笔画
        count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        min_area = max(3, int(round(h * w * 0.00003)))
        cleaned = np.zeros_like(mask)
        for label in range(1, count):
            if int(stats[label, cv2.CC_STAT_AREA]) >= min_area:
                cleaned[labels == label] = 1
        mask = cleaned
        core_ratio = float(mask.mean())
        ys, xs = np.where(mask > 0)
        bw = int(xs.max() - xs.min() + 1) if len(xs) else 0
        bh = int(ys.max() - ys.min() + 1) if len(ys) else 0
        soft = np.where(mask > 0, np.clip(dark / 80.0, 0.45, 1.0), 0.0).astype(np.float32)
        soft = cv2.GaussianBlur(soft, (3, 3), 0)
        canvas = self._fit_ink_to_canvas(soft, mask)
        info = {
            'image_width': float(w), 'image_height': float(h),
            'ink_ratio': core_ratio,
            'bbox_width_ratio': float(bw / max(w, 1)),
            'bbox_height_ratio': float(bh / max(h, 1)),
            'ink_pixels': float(len(xs)),
        }
        return canvas, mask, info

    def _ink_from_strokes(self, parsed: _ParsedPoints) -> Tuple[np.ndarray, float, Dict[str, float]]:
        p = parsed.arr
        x, y, sid = p[:, 0], p[:, 1], p[:, 4]
        span_x = max(float(x.max() - x.min()), 1.0)
        span_y = max(float(y.max() - y.min()), 1.0)
        cw, ch = self.canvas_w, self.canvas_h
        s_px = min((cw - 12) / span_x, (ch - 12) / span_y)
        ox = (cw - span_x * s_px) * 0.5 - float(x.min()) * s_px
        oy = (ch - span_y * s_px) * 0.5 - float(y.min()) * s_px
        ink = np.zeros((ch, cw), dtype=np.float32)
        stroke_len = 0.0
        for sv in np.unique(sid):
            m = sid == sv
            xx, yy = x[m], y[m]
            if len(xx) >= 2:
                xy_f = np.stack([xx, yy], axis=1)
                stroke_len += float(np.linalg.norm(np.diff(xy_f, axis=0), axis=1).sum())
            xy = np.round(np.stack([xx * s_px + ox, yy * s_px + oy], axis=1)).astype(np.int32)
            if len(xy) >= 2:
                cv2.polylines(ink, [xy], False, 1.0, 2, cv2.LINE_AA)
            elif len(xy) == 1:
                cv2.circle(ink, tuple(xy[0]), 1, 1.0, -1)
        scale = max(span_x, span_y)
        path_norm = stroke_len / max(scale, 1.0)
        core_mask = (ink > 0.2).astype(np.uint8)
        moment_aspect, _ = self._ink_shape_moments(ink, span_x / span_y)
        info = {
            'span_x': span_x, 'span_y': span_y,
            'width_ratio': float(span_x / scale),
            'height_ratio': float(span_y / scale),
            'canvas_width_fill': float(span_x / parsed.canvas_w) if parsed.canvas_w else 0.0,
            'canvas_height_fill': float(span_y / parsed.canvas_h) if parsed.canvas_h else 0.0,
            'path_norm': path_norm,
            'aspect_ratio': float(moment_aspect),
        }
        return ink, float(core_mask.mean()), info

    @staticmethod
    def _ink_shape_moments(ink: np.ndarray, fallback_aspect: float = 1.0) -> Tuple[float, float]:
        ys, xs = np.where(ink > 0.2)
        if len(xs) < 5:
            return float(fallback_aspect), 0.0
        cx, cy = float(xs.mean()), float(ys.mean())
        mu20 = float(np.mean((xs - cx) ** 2))
        mu02 = float(np.mean((ys - cy) ** 2))
        aspect = math.sqrt(max(mu20, 1e-6) / max(mu02, 1e-6))
        # 整体主轴斜率仅作辅助参考，身份斜度用下行笔画 dx/dy
        slant_corr = float(np.mean((xs - cx) * (ys - cy)) / math.sqrt(max(mu20 * mu02, 1e-6)))
        return float(aspect), slant_corr

    def _normalize_static(self, gray: np.ndarray) -> Tuple[np.ndarray, float]:
        """保留给旧调用方的归一化接口（返回墨迹画布与原图墨迹占比）。"""
        canvas, mask, info = self._ink_from_image(gray)
        if info['ink_pixels'] < 1:
            raise ValueError('未检测到笔迹')
        return canvas, float(info['ink_ratio'])

    # ------------------------------------------------------------------
    # 静态与动态特征
    # ------------------------------------------------------------------
    def _static_v3_features(self, ink: np.ndarray, moment_aspect: float) -> Dict[str, np.ndarray]:
        small = cv2.resize(ink, (32, 16), interpolation=cv2.INTER_AREA).reshape(-1).astype(np.float32)
        dct = cv2.dct(ink.astype(np.float32))[:8, :20].reshape(-1).astype(np.float32)
        dct[0] = 0.0
        dct = (dct / (float(np.linalg.norm(dct)) + 1e-9)).astype(np.float32)

        hs = cv2.resize(ink, (64, 32), interpolation=cv2.INTER_AREA)
        gx = cv2.Sobel(hs, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(hs, cv2.CV_32F, 0, 1, ksize=3)
        mag = np.hypot(gx, gy)
        ang = np.mod(np.arctan2(gy, gx), math.pi)
        hist: List[np.ndarray] = []
        for r in range(4):
            for c in range(8):
                sl = (slice(r * 8, (r + 1) * 8), slice(c * 8, (c + 1) * 8))
                h, _ = np.histogram(ang[sl], bins=9, range=(0, math.pi), weights=mag[sl])
                hist.append(h)
        hog = np.concatenate(hist).astype(np.float64)
        hog = (hog / (float(hog.sum()) + 1e-9)).astype(np.float32)
        grid = cv2.resize(ink, (16, 8), interpolation=cv2.INTER_AREA).reshape(-1).astype(np.float64)
        grid = (grid / (float(grid.sum()) + 1e-9)).astype(np.float32)
        return {
            'dct': dct, 'hog': hog, 'grid': grid, 'small': small,
            'aspect': np.array([float(moment_aspect)], dtype=np.float32),
        }

    @staticmethod
    def _arc_points(xy: np.ndarray, n: int) -> np.ndarray:
        if len(xy) == 1:
            return np.repeat(xy, n, axis=0)
        seg = np.linalg.norm(np.diff(xy, axis=0), axis=1)
        keep = np.r_[True, seg > 1e-7]
        xy_k = xy[keep]
        if len(xy_k) < 2:
            return np.repeat(xy[:1], n, axis=0)
        dist = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(xy_k, axis=0), axis=1))]
        target = np.linspace(0.0, float(dist[-1]), n)
        rx = np.interp(target, dist, xy_k[:, 0])
        ry = np.interp(target, dist, xy_k[:, 1])
        return np.stack([rx, ry], axis=1)

    def _dynamic_v3_arrays(self, parsed: _ParsedPoints, ink: np.ndarray,
                           has_pressure: bool) -> Tuple[Dict[str, np.ndarray], Dict[str, float]]:
        p = parsed.arr
        x, y, t, pr, sid = p.T
        K = int(sid.max()) + 1
        span_x = max(float(x.max() - x.min()), 1.0)
        span_y = max(float(y.max() - y.min()), 1.0)
        scale = max(span_x, span_y)
        ux = (x - x.min()) / scale
        uy = (y - y.min()) / scale

        lengths = []
        for sv in range(K):
            m = sid == sv
            lengths.append(float(np.linalg.norm(np.diff(np.stack([ux[m], uy[m]], axis=1), axis=0), axis=1).sum()))
        lengths_arr = np.asarray(lengths, dtype=np.float64)
        n_target = max(16, int(self.resample_points))
        min_per = min(3, max(1, n_target // max(K, 1)))
        remain = max(n_target - min_per * K, 0)
        raw_alloc = remain * lengths_arr / max(float(lengths_arr.sum()), 1e-6)
        alloc = np.floor(raw_alloc).astype(int) + min_per
        rem = n_target - int(alloc.sum())
        order = np.argsort(-(raw_alloc - np.floor(raw_alloc)))
        step = 1 if rem >= 0 else -1
        for i in range(abs(rem)):
            alloc[order[i % K]] = max(1, int(alloc[order[i % K]]) + step)

        traj_rows: List[List[float]] = []
        stroke_speeds: List[np.ndarray] = []
        pause_times: List[float] = []
        stroke_durations: List[float] = []
        stroke_dy: List[float] = []
        down_slopes: List[float] = []

        for sv in range(K):
            m = sid == sv
            idx_all = np.where(m)[0]
            tt = t[m]
            xx = ux[m]
            yy = uy[m]
            xy_stroke = np.stack([xx, yy], axis=1)
            res_xy = self._arc_points(xy_stroke, int(alloc[sv]))
            for row in res_xy:
                traj_rows.append([float(row[0]), float(row[1]), float(sv)])

            seg_dx = np.diff(xx)
            seg_dy = np.diff(yy)
            down_mask = (seg_dy > 1e-4) & (seg_dy > 0.7 * np.abs(seg_dx))
            if np.any(down_mask):
                down_slopes.extend((seg_dx[down_mask] / seg_dy[down_mask]).tolist())

            # 按弧长等距站位的通过时间求速度，消除鼠标/触屏采样率抖动
            arc_d = np.linalg.norm(np.diff(xy_stroke, axis=0), axis=1)
            keep = np.r_[True, arc_d > 1e-6]
            if keep.sum() >= 2:
                xy_k = xy_stroke[keep]
                t_k = tt[keep]
                s_k = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(xy_k, axis=0), axis=1))]
                total_s = max(float(s_k[-1]), 1e-4)
                stations = np.linspace(0.0, total_s, 17)
                t_at_s = np.interp(stations, s_k, t_k)
                seg_dt = np.maximum(np.diff(t_at_s), 0.001)
                seg_speed = (total_s / 16.0) / seg_dt
            else:
                seg_speed = np.array([0.0])
            stroke_speeds.append(seg_speed)
            stroke_durations.append(max(float(tt[-1] - tt[0]), 0.0))
            stroke_dy.append(float(yy[-1] - yy[0]))
            if sv < K - 1:
                next_idx = int(np.where(sid == sv + 1)[0][0])
                pause_times.append(max(0.0, float(t[next_idx] - t[idx_all[-1]])))

        traj = np.asarray(traj_rows, dtype=np.float32)
        speeds = np.concatenate(stroke_speeds) if stroke_speeds else np.array([0.0])
        mean_speed = float(np.mean(speeds))
        cv_speed = float(np.std(speeds) / mean_speed) if mean_speed > 1e-6 else 0.0
        p10, p90 = np.percentile(speeds, [10, 90]) if len(speeds) else (0.0, 0.0)
        p10_ratio = float(p10 / (mean_speed + 1e-6))
        p90_ratio = float(p90 / (mean_speed + 1e-6))
        duration = max(float(t[-1] - t[0]), 1e-3)
        contact_dur = max(float(sum(stroke_durations)), 1e-3)
        pause_mean = float(np.mean(pause_times)) if pause_times else 0.0
        pause_ratio = float(sum(pause_times) / duration) if pause_times else 0.0
        slant = float(np.clip(np.median(down_slopes), -2.0, 2.0)) if down_slopes else 0.0
        moment_aspect, _ = self._ink_shape_moments(ink, span_x / span_y)

        rhythm = np.array([
            math.log(max(duration, 0.05)),
            math.log(max(mean_speed, 1e-3)),
            cv_speed,
            p10_ratio,
            p90_ratio,
            math.log(max(pause_mean, 0.01)) if pause_times else -4.6,
            pause_ratio,
            slant,
            math.log(max(moment_aspect, 0.05)),
            float(K),
            float(np.mean(stroke_dy)),
            math.log(max(contact_dur, 0.05)),
        ], dtype=np.float32)

        speed_prof = np.interp(np.linspace(0, 1, 24), np.linspace(0, 1, len(speeds)),
                               speeds / (mean_speed + 1e-6)).astype(np.float32)
        arrays: Dict[str, np.ndarray] = {
            'traj': traj, 'rhythm': rhythm, 'speed': speed_prof,
        }
        if has_pressure:
            p_prof = np.interp(np.linspace(0, 1, 16), np.linspace(0, len(pr) - 1, len(pr)), pr)
            arrays['pressure'] = np.asarray(p_prof, dtype=np.float32)

        turn_vals = []
        for i in range(2, len(traj)):
            if traj[i, 2] == traj[i - 1, 2] and traj[i - 1, 2] == traj[i - 2, 2]:
                a = traj[i - 1, :2] - traj[i - 2, :2]
                b = traj[i, :2] - traj[i - 1, :2]
                if np.linalg.norm(a) > 1e-5 and np.linalg.norm(b) > 1e-5:
                    cross = float(a[0] * b[1] - a[1] * b[0])
                    dot = float(a[0] * b[0] + a[1] * b[1])
                    turn_vals.append(abs(math.atan2(cross, dot)))
        stats = {
            'points': float(len(p)), 'stroke_count': float(K),
            'duration': duration, 'path_norm': float(sum(lengths)),
            'cv_speed': cv_speed, 'mean_turn': float(np.mean(turn_vals)) if turn_vals else 0.0,
            'pause_count': float(sum(1 for v in pause_times if v > 0.015)),
            'pressure_std': float(pr.std()) if has_pressure else 0.0,
        }
        return arrays, stats

    # ------------------------------------------------------------------
    # v2 精确兼容特征（仅用于与已入库旧模板跨版本比对）
    # ------------------------------------------------------------------
    def _legacy_hog(self, ink: np.ndarray, cells: int = 8, bins: int = 9) -> np.ndarray:
        gx = cv2.Sobel(ink, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(ink, cv2.CV_32F, 0, 1, ksize=3)
        mag = np.hypot(gx, gy)
        ang = np.mod(np.arctan2(gy, gx), math.pi * 2)
        h, w = ink.shape
        ch, cw = max(h // cells, 1), max(w // cells, 1)
        feats = []
        for cy in range(cells):
            for cx in range(cells):
                y0, y1 = cy * ch, min((cy + 1) * ch, h)
                x0, x1 = cx * cw, min((cx + 1) * cw, w)
                m = mag[y0:y1, x0:x1].reshape(-1)
                a = ang[y0:y1, x0:x1].reshape(-1)
                hist, _ = np.histogram(a, bins=bins, range=(0, math.pi * 2), weights=m)
                feats.append(hist)
        return l2norm(np.concatenate(feats, axis=0).astype(np.float32))

    def _legacy_static_features(self, canvas: np.ndarray, ink_ratio: float) -> np.ndarray:
        hog = self._legacy_hog(canvas)
        hproj = canvas.sum(axis=1)
        vproj = canvas.sum(axis=0)
        hproj = np.interp(np.linspace(0, len(hproj) - 1, 16), np.arange(len(hproj)), hproj)
        vproj = np.interp(np.linspace(0, len(vproj) - 1, 16), np.arange(len(vproj)), vproj)
        hproj = hproj / (hproj.sum() + 1e-6)
        vproj = vproj / (vproj.sum() + 1e-6)
        grid = cv2.resize(canvas, (8, 4), interpolation=cv2.INTER_AREA).reshape(-1)
        ys, xs = np.where(canvas > 0)
        if len(xs) > 2:
            cx, cy = xs.mean(), ys.mean()
            mu20 = np.mean((xs - cx) ** 2)
            mu02 = np.mean((ys - cy) ** 2)
            mu11 = np.mean((xs - cx) * (ys - cy))
            slant = mu11 / math.sqrt(max(mu20 * mu02, 1e-6))
        else:
            slant = 0.0
        width = float(cv2.distanceTransform(canvas.astype(np.uint8), cv2.DIST_L2, 3)[canvas > 0].mean()) \
            if canvas.sum() > 0 else 0.0
        stats = np.array([ink_ratio, slant, width / 4.0, canvas.mean()], dtype=np.float32)
        return l2norm(np.concatenate([hog, hproj, vproj, grid, stats], axis=0))

    def _legacy_resample(self, flat: np.ndarray) -> np.ndarray:
        xy = flat[:, :2].astype(np.float32)
        xy = xy - xy.min(axis=0)
        span = np.maximum(xy.max(axis=0), 1.0)
        xy = xy / span
        dist = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(xy, axis=0), axis=1))]
        if dist[-1] < 1e-6:
            dist = np.linspace(0, 1, len(xy))
        target = np.linspace(0, dist[-1], self.legacy_points)
        rx = np.interp(target, dist, xy[:, 0])
        ry = np.interp(target, dist, xy[:, 1])
        rp = np.interp(target, dist, flat[:, 3].astype(np.float32))
        return np.stack([rx, ry, rp], axis=1).astype(np.float32)

    def _legacy_dynamic_features(self, flat: np.ndarray, traj: np.ndarray) -> np.ndarray:
        t = flat[:, 2].astype(np.float32)
        dt = np.diff(t)
        dt[dt <= 0] = float(np.median(dt[dt > 0])) if np.any(dt > 0) else 0.01
        dxy = np.diff(flat[:, :2], axis=0)
        speed = np.linalg.norm(dxy, axis=1) / np.maximum(dt, 1e-3)
        acc = np.diff(speed) / np.maximum(dt[1:], 1e-3) if len(speed) > 1 else np.array([0.0])
        ang = np.unwrap(np.arctan2(dxy[:, 1], dxy[:, 0]))
        curv = np.abs(np.diff(ang) / np.maximum(dt[1:], 1e-3)) if len(ang) > 1 else np.array([0.0])
        pressure = flat[:, 3]
        strokes = flat[:, 4] if flat.shape[1] > 4 else np.zeros(len(flat))
        stroke_count = len(np.unique(strokes)) if strokes.any() else 1
        stats = np.array([
            float(np.mean(speed)), float(np.std(speed)),
            float(np.mean(acc)), float(np.std(acc)),
            float(np.mean(curv)), float(np.std(curv)),
            float(np.mean(pressure)), float(np.std(pressure)),
            float(t[-1] - t[0]), float(len(flat)), float(stroke_count),
            float(np.std(traj[:, 0])), float(np.std(traj[:, 1])),
            float(np.mean(np.abs(dxy[:, 1])) / (np.mean(np.abs(dxy[:, 0])) + 1e-6)),
        ], dtype=np.float32)
        stats = np.sign(stats) * np.log1p(np.abs(stats))
        return l2norm(stats)

    def _legacy_template_from_sample(self, sample: BioSample) -> BioTemplate:
        """构造标准 v2 结构模板（供兼容测试与桥接自检使用）。"""
        parsed = self._parse_points(sample)
        img = self._static_image(sample)
        if img is not None:
            ink, _, info = self._ink_from_image(img)
            ink_ratio = info['ink_ratio']
        elif parsed is not None:
            ink, ink_ratio, _ = self._ink_from_strokes(parsed)
        else:
            raise ValueError('缺少笔迹图像或轨迹点')
        arrays: Dict[str, np.ndarray] = {
            'embedding': self._legacy_static_features(ink, ink_ratio).reshape(1, -1),
            'image': cv2.resize(ink, (32, 16), interpolation=cv2.INTER_AREA).reshape(1, -1),
        }
        if parsed is not None and len(parsed.arr) >= 5:
            flat = np.concatenate([parsed.arr[:, :4], parsed.arr[:, 4:5]], axis=1)
            traj = self._legacy_resample(flat)
            arrays['traj'] = traj.reshape(-1, 3)
            arrays['dynamic_feat'] = self._legacy_dynamic_features(flat, traj).reshape(1, -1)
        return BioTemplate(modality=self.name, version=2, arrays=arrays,
                           meta={'dynamic': 'traj' in arrays}, quality=0.7)

    # ------------------------------------------------------------------
    # 质量门控
    # ------------------------------------------------------------------
    def quality(self, sample: BioSample) -> QualityReport:
        parsed = self._parse_points(sample)
        img = self._static_image(sample)
        if parsed is not None and (len(parsed.arr) >= 5 or img is None):
            ink, core_ratio, info = self._ink_from_strokes(parsed)
            _, dstat = self._dynamic_v3_arrays(parsed, ink, self._pressure_effective(parsed, sample))
            issues: List[str] = []
            if parsed.mixed_pointer_types:
                issues.append('一次签名中混入了多种输入方式，请只用一种方式完整书写')
            if dstat['points'] < 20:
                issues.append('轨迹点过少，请完整书写')
            max_dur, dur_lo, dur_hi, dur_decay, _ = _DURATION_PROFILES.get(
                parsed.input_type, _DEFAULT_DURATION_PROFILE)
            if dstat['duration'] < 0.22:
                issues.append('书写时长过短')
            elif dstat['duration'] > max_dur:
                ch_label = {'mouse': '鼠标/触控板', 'touch': '手指触控', 'pen': '触控笔'}.get(
                    parsed.input_type, '当前方式')
                issues.append(
                    f'{ch_label}书写用时过长（超过 {int(max_dur)} 秒），可分笔从容写但请尽量一次完整写完')
            if info['path_norm'] < 0.35:
                issues.append('笔迹有效长度不足，请签下完整姓名')
            if parsed.canvas_w and parsed.canvas_h:
                wf = info['canvas_width_fill']
                hf = info['canvas_height_fill']
                if wf < 0.12:
                    issues.append('签名横向宽度过窄，请在米字框内写开一些')
                elif wf < 0.16 and hf < 0.16:
                    issues.append('签名区域占比过小，请在米字框内居中书写')
            if core_ratio < 0.002:
                issues.append('未检测到有效笔迹')

            duration_s = _plateau(dstat['duration'], dur_lo, dur_hi, dur_decay)
            ink_s = _plateau(core_ratio, 0.004, 0.30, 0.6)
            path_s = clip01(info['path_norm'] / 1.8)
            if parsed.canvas_w and parsed.canvas_h:
                fill_s = 0.65 * min(1.0, info['canvas_width_fill'] / 0.45) \
                    + 0.35 * min(1.0, info['canvas_height_fill'] / 0.30)
            else:
                fill_s = clip01(math.log1p(max(info['path_norm'], 0.0)) / 2.2)
            score = clip01(0.25 * ink_s + 0.30 * path_s + 0.25 * fill_s + 0.20 * duration_s)
            metrics = {
                'points': dstat['points'], 'stroke_count': dstat['stroke_count'],
                'duration': dstat['duration'], 'ink_ratio': float(core_ratio),
                'path_norm': float(info['path_norm']), 'cv_speed': float(dstat['cv_speed']),
                'pressure_std': float(dstat['pressure_std']),
                'has_pressure': 1.0 if self._pressure_effective(parsed, sample) else 0.0,
                'aspect_ratio': float(info['aspect_ratio']),
                'width_ratio': float(info['width_ratio']),
            }
            return QualityReport(score=score, passed=bool(score >= 0.45 and not issues),
                                 metrics=metrics, issues=issues)

        if img is None:
            return QualityReport(0.0, False, {}, ['缺少笔迹图像或轨迹点'])
        try:
            canvas, mask, info = self._ink_from_image(img)
        except Exception as exc:
            return QualityReport(0.0, False, {}, [f'签名处理失败: {exc}'])
        issues = []
        if info['ink_pixels'] < 6 or info['ink_ratio'] < 0.002:
            issues.append('未检测到有效笔迹')
        elif info['ink_ratio'] > 0.45:
            issues.append('背景干扰过重，请使用白底清晰签名')
        if info['bbox_width_ratio'] < 0.10 or info['bbox_height_ratio'] < 0.035:
            issues.append('笔迹范围过小，请在画面中签下完整姓名')
        if min(info['image_width'], info['image_height']) < 40:
            issues.append('签名图像分辨率过低')

        ink_s = _plateau(info['ink_ratio'], 0.006, 0.28, 0.8)
        bbox_s = 0.6 * min(1.0, info['bbox_width_ratio'] / 0.45) \
            + 0.4 * min(1.0, info['bbox_height_ratio'] / 0.25)
        res_s = clip01(min(info['image_width'], info['image_height']) / 96.0)
        score = clip01(0.45 * ink_s + 0.40 * bbox_s + 0.15 * res_s)
        metrics = {
            'ink_ratio': info['ink_ratio'],
            'bbox_width_ratio': info['bbox_width_ratio'],
            'bbox_height_ratio': info['bbox_height_ratio'],
            'width': info['image_width'], 'height': info['image_height'],
        }
        return QualityReport(score=score, passed=bool(score >= 0.45 and not issues),
                             metrics=metrics, issues=issues)

    # ------------------------------------------------------------------
    # 特征提取与多通道多基准聚合
    # ------------------------------------------------------------------
    def _exemplar_dict(self, arrays: Dict[str, np.ndarray], prefix: str) -> Dict[str, np.ndarray]:
        return {k[len(prefix):]: v for k, v in arrays.items() if k.startswith(prefix)}

    def _v3_groups(self, template: BioTemplate) -> Dict[str, List[Dict[str, np.ndarray]]]:
        grouped: Dict[Tuple[str, int], Dict[str, np.ndarray]] = {}
        for key, arr in template.arrays.items():
            m = _EXEMPLAR_KEY_RE.match(key)
            if not m:
                continue
            ck, idx_s, suffix = m.group(1), int(m.group(2)), m.group(3)
            if ck not in CHANNEL_KEYS:
                continue
            grouped.setdefault((ck, idx_s), {})[suffix] = arr
        out: Dict[str, List[Dict[str, np.ndarray]]] = {}
        for (ck, _idx), vals in sorted(grouped.items()):
            if 'dct' in vals:
                out.setdefault(ck, []).append(vals)
        return out

    def extract(self, sample: BioSample) -> BioTemplate:
        report = self.quality(sample)
        if not report.passed:
            raise ValueError('签名质量不合格：' + '；'.join(report.issues or ['笔迹不足']))

        parsed = self._parse_points(sample)
        is_dynamic = parsed is not None and len(parsed.arr) >= 5
        img = self._static_image(sample)
        if is_dynamic:
            ink, core_ratio, _ = self._ink_from_strokes(parsed)
            moment_aspect, _ = self._ink_shape_moments(ink, 1.0)
            has_pressure = self._pressure_effective(parsed, sample)
            dyn_arrays, _ = self._dynamic_v3_arrays(parsed, ink, has_pressure)
            input_type = parsed.input_type
            flat = parsed.arr  # (N,5) 与 v2 列顺序一致 x,y,t,p,stroke
            l_traj = self._legacy_resample(flat)
            l_dyn = self._legacy_dynamic_features(flat, l_traj)
        else:
            if img is None:
                raise ValueError('没有可用的签名特征')
            ink, _, info = self._ink_from_image(img)
            core_ratio = info['ink_ratio']
            moment_aspect, _ = self._ink_shape_moments(ink, 1.0)
            has_pressure = False
            dyn_arrays = {}
            input_type = canonical_input_type((sample.meta or {}).get('input_type'))
            l_traj = None
            l_dyn = None

        arrays: Dict[str, np.ndarray] = self._static_v3_features(ink, moment_aspect)
        arrays.update(dyn_arrays)
        arrays['l_static'] = self._legacy_static_features(ink, core_ratio).astype(np.float32)
        arrays['l_img'] = cv2.resize(ink, (32, 16), interpolation=cv2.INTER_AREA).reshape(-1).astype(np.float32)
        if l_traj is not None and l_dyn is not None:
            arrays['l_traj'] = l_traj.astype(np.float32)
            arrays['l_dyn'] = l_dyn.astype(np.float32)

        ck = _ck_of(input_type)
        prefixed = {f'{ck}__0__{k}': np.asarray(v, dtype=np.float32) for k, v in arrays.items()}
        meta: Dict[str, Any] = {
            'dynamic': bool(is_dynamic), 'schema': self.schema,
            'input_type': input_type, 'has_pressure': bool(has_pressure),
            'channels': {ck: {'count': 1, 'dynamic': bool(is_dynamic),
                              'has_pressure': bool(has_pressure)}},
        }
        return BioTemplate(modality=self.name, version=self.schema, arrays=prefixed,
                           meta=meta, quality=float(report.score))

    def aggregate(self, templates: Sequence[BioTemplate]) -> BioTemplate:
        if not templates:
            raise ValueError('没有可聚合的签名模板')
        groups_in: Dict[str, List[BioTemplate]] = {}
        for t in templates:
            vg = self._v3_groups(t)
            if not vg:
                # 外部传入非本版模板时不做有损数值平均，回退基类保守处理
                from ..base import aggregate_vectors
                return BioTemplate(
                    modality=self.name, version=2,
                    arrays=aggregate_vectors([x.arrays for x in templates]),
                    meta={'samples': len(templates), 'aggregated': True, 'dynamic': False},
                    quality=float(np.mean([x.quality for x in templates])),
                )
            for ck in vg:
                groups_in.setdefault(ck, []).append(t)

        merged: Dict[str, np.ndarray] = {}
        channels_meta: Dict[str, Any] = {}
        input_types: List[str] = []
        for ck, items in sorted(groups_in.items()):
            # 超出 3 份时优先保留高质量基准
            chosen = sorted(items, key=lambda x: x.quality, reverse=True)[:MAX_EXEMPLARS_PER_CHANNEL]
            extracted_groups = []
            for t in chosen:
                vg = self._v3_groups(t)
                extracted_groups.append(vg[ck][0])
            for idx, ex in enumerate(extracted_groups):
                for suffix, arr in ex.items():
                    merged[f'{ck}__{idx}__{suffix}'] = np.asarray(arr, dtype=np.float32)

            pair_scores: List[float] = []
            for i in range(len(chosen)):
                for j in range(i + 1, len(chosen)):
                    pair_scores.append(self.compare(chosen[i], chosen[j]))
            it_val = ck if ck in INPUT_CHANNELS else ''
            if it_val:
                input_types.append(it_val)
            has_p = any('pressure' in ex for ex in extracted_groups)
            dyn_flag = any('traj' in ex and 'rhythm' in ex for ex in extracted_groups)
            entry: Dict[str, Any] = {
                'count': len(chosen), 'dynamic': bool(dyn_flag), 'has_pressure': bool(has_p),
            }
            if pair_scores:
                entry['pairwise_mean'] = round(float(np.mean(pair_scores)), 4)
                entry['pairwise_min'] = round(float(min(pair_scores)), 4)
            channels_meta[ck] = entry

        backends = {t.meta.get('backend') for t in templates if t.meta.get('backend')}
        meta: Dict[str, Any] = {
            'dynamic': any(v.get('dynamic') for v in channels_meta.values()),
            'schema': self.schema,
            'input_type': input_types[0] if len(input_types) == 1 else '',
            'input_types': sorted(input_types),
            'has_pressure': any(v.get('has_pressure') for v in channels_meta.values()),
            'channels': channels_meta,
            'exemplars': int(sum(v['count'] for v in channels_meta.values())),
        }
        if len(backends) == 1:
            meta['backend'] = next(iter(backends))
        quality = float(np.mean([t.quality for t in templates]))
        return BioTemplate(modality=self.name, version=self.schema, arrays=merged,
                           meta=meta, quality=quality)

    # ------------------------------------------------------------------
    # 比对
    # ------------------------------------------------------------------
    @staticmethod
    def _dtw(a: np.ndarray, b: np.ndarray) -> float:
        n, m = len(a), len(b)
        cost = np.full((n + 1, m + 1), np.inf, dtype=np.float32)
        cost[0, 0] = 0.0
        for i in range(1, n + 1):
            for j in range(1, m + 1):
                d = float(np.linalg.norm(a[i - 1] - b[j - 1]))
                cost[i, j] = d + min(cost[i - 1, j], cost[i, j - 1], cost[i - 1, j - 1])
        return float(cost[n, m] / max(n + m, 1))

    @staticmethod
    def _shifted_ncc(a: np.ndarray, b: np.ndarray, mx: int = 3, my: int = 2) -> float:
        aa = a.reshape(16, 32).astype(np.float64)
        bb = b.reshape(16, 32).astype(np.float64)
        best = -1.0
        for dy in range(-my, my + 1):
            for dx in range(-mx, mx + 1):
                y0, y1 = max(0, dy), min(16, 16 + dy)
                x0, x1 = max(0, dx), min(32, 32 + dx)
                sa = aa[y0:y1, x0:x1].reshape(-1)
                sb = bb[y0 - dy:y1 - dy, x0 - dx:x1 - dx].reshape(-1)
                sa_c = sa - sa.mean()
                sb_c = sb - sb.mean()
                denom = float(np.linalg.norm(sa_c) * np.linalg.norm(sb_c))
                if denom > 1e-9:
                    best = max(best, float(np.dot(sa_c, sb_c) / denom))
        return max(0.0, best)

    def _static_v3_score(self, ea: Dict[str, np.ndarray], eb: Dict[str, np.ndarray]) -> float:
        s_dct = max(0.0, float(np.dot(ea['dct'].reshape(-1), eb['dct'].reshape(-1))))
        s_hog = float(np.sum(np.minimum(ea['hog'].reshape(-1), eb['hog'].reshape(-1))))
        l1_grid = float(np.sum(np.abs(ea['grid'].reshape(-1) - eb['grid'].reshape(-1))))
        s_grid = math.exp(-l1_grid / 0.55)
        s_ncc = self._shifted_ncc(ea['small'], eb['small'])
        asp_a = max(float(np.asarray(ea['aspect']).reshape(-1)[0]), 1e-3)
        asp_b = max(float(np.asarray(eb['aspect']).reshape(-1)[0]), 1e-3)
        s_aspect = math.exp(-abs(math.log(asp_a / asp_b)) / 0.18)
        return clip01(0.25 * s_dct + 0.20 * s_hog + 0.15 * s_grid + 0.30 * s_ncc + 0.10 * s_aspect)

    def _pair_v3_detail(self, ea: Dict[str, np.ndarray], eb: Dict[str, np.ndarray]) -> Dict[str, Any]:
        static_s = self._static_v3_score(ea, eb)
        dynamic_ok = all(k in ea and k in eb for k in ('traj', 'rhythm', 'speed'))
        if not dynamic_ok:
            return {
                'score': round(static_s, 6), 'mode': 'static_only',
                'static_score': round(static_s, 4), 'traj_score': None,
                'rhythm_score': None, 'pressure_score': None,
            }

        ta, tb = ea['traj'], eb['traj']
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
        dtw_d = float(cost[n, m] / max(n + m, 1))
        s_dtw = math.exp(-(dtw_d / 0.055) ** 2)
        ka = max(int(round(float(ea['rhythm'].reshape(-1)[9]))), 1)
        kb = max(int(round(float(eb['rhythm'].reshape(-1)[9]))), 1)
        k_diff = abs(ka - kb)
        traj_s = (0.85 * s_dtw + 0.15 * math.exp(-k_diff * 0.22)) * math.exp(-k_diff * 0.25)

        ra = ea['rhythm'].reshape(-1).astype(np.float64)
        rb = eb['rhythm'].reshape(-1).astype(np.float64)
        z = math.sqrt(float(np.sum(_RHY_WEIGHT * np.minimum(((ra - rb) / _RHY_SCALE) ** 2, 9.0))
                            / np.sum(_RHY_WEIGHT)))
        s_rhythm_stats = math.exp(-1.25 * z)
        s_speed = math.exp(-float(np.mean(np.abs(ea['speed'].reshape(-1) - eb['speed'].reshape(-1)))) / 0.42)
        s_rhythm = clip01(0.65 * s_rhythm_stats + 0.35 * s_speed)

        pressure_s = None
        if 'pressure' in ea and 'pressure' in eb:
            pa, pb = ea['pressure'].reshape(-1), eb['pressure'].reshape(-1)
            pressure_s = math.exp(-(float(np.mean(np.abs(pa - pb))) / 0.18
                                    + abs(float(pa.std() - pb.std())) / 0.12))
            score = 0.36 * static_s + 0.32 * traj_s + 0.24 * s_rhythm + 0.08 * pressure_s
        else:
            score = 0.38 * static_s + 0.34 * traj_s + 0.28 * s_rhythm
        return {
            'score': round(clip01(score), 6), 'mode': 'dynamic',
            'static_score': round(static_s, 4), 'traj_score': round(clip01(traj_s), 4),
            'rhythm_score': round(s_rhythm, 4),
            'pressure_score': round(pressure_s, 4) if pressure_s is not None else None,
        }

    @staticmethod
    def _legacy_view(src: Dict[str, np.ndarray], exemplar: bool) -> Dict[str, np.ndarray]:
        if not exemplar:
            return src
        mapping = {'l_static': 'embedding', 'l_img': 'image', 'l_traj': 'traj', 'l_dyn': 'dynamic_feat'}
        return {new_k: src[old_k] for old_k, new_k in mapping.items() if old_k in src}

    def _pair_legacy_detail(self, la: Dict[str, np.ndarray], lb: Dict[str, np.ndarray]) -> Dict[str, Any]:
        scores = []
        traj_s = None
        static_s = None
        if 'dynamic_feat' in la and 'dynamic_feat' in lb and 'traj' in la and 'traj' in lb:
            cos = cosine_score(la['dynamic_feat'].reshape(-1), lb['dynamic_feat'].reshape(-1))
            d = self._dtw(la['traj'], lb['traj'])
            traj_s = clip01(math.exp(-d / 0.12))
            scores.append(0.55 * cos + 0.45 * traj_s)
        if 'embedding' in la and 'embedding' in lb:
            cos = cosine_score(la['embedding'].reshape(-1), lb['embedding'].reshape(-1))
            img_corr = 0.0
            if 'image' in la and 'image' in lb:
                ia = la['image'].reshape(-1)
                ib = lb['image'].reshape(-1)
                if ia.size == ib.size and ia.std() > 1e-6 and ib.std() > 1e-6:
                    img_corr = clip01((float(np.corrcoef(ia, ib)[0, 1]) + 1) / 2)
            static_s = 0.8 * cos + 0.2 * img_corr
            scores.append(static_s)
        score = clip01(float(np.mean(scores))) if scores else 0.0
        is_dyn = traj_s is not None
        return {
            'score': round(score, 6), 'mode': 'legacy' if is_dyn else 'legacy_static_only',
            'static_score': round(static_s, 4) if static_s is not None else None,
            'traj_score': round(traj_s, 4) if traj_s is not None else None,
            'rhythm_score': round(scores[0], 4) if is_dyn and static_s is not None else None,
            'pressure_score': None,
        }

    def _all_sources(self, t: BioTemplate) -> List[Tuple[str, Dict[str, np.ndarray], bool]]:
        vg = self._v3_groups(t)
        if vg:
            out = []
            for ck, ex_list in vg.items():
                for ex in ex_list:
                    out.append((ck, ex, True))
            return out
        return [('default', dict(t.arrays), False)]

    def _best_in_group(self, probe_ex: Dict[str, np.ndarray], p_ex: bool,
                       ref_list: List[Tuple[Dict[str, np.ndarray], bool]],
                       group_ck: str) -> Dict[str, Any]:
        pair_results: List[Dict[str, Any]] = []
        for ref_ex, r_ex in ref_list:
            # 新旧版本不能直接比各自的原始特征，统一桥接到 v2 特征
            if p_ex != r_ex or not p_ex:
                la = self._legacy_view(probe_ex, p_ex) if p_ex else probe_ex
                lb = self._legacy_view(ref_ex, r_ex) if r_ex else ref_ex
                d = self._pair_legacy_detail(la, lb)
            else:
                d = self._pair_v3_detail(probe_ex, ref_ex)
            item = dict(d)
            item['_ref'] = ref_ex
            item['_r_ex'] = r_ex
            pair_results.append(item)
        if not pair_results:
            return {'score': 0.0, 'mode': 'none', 'matched_channel': group_ck}
        ordered = sorted(pair_results, key=lambda x: x['score'], reverse=True)
        top = ordered[:min(2, len(ordered))]
        avg_score = float(np.mean([x['score'] for x in top]))
        best = ordered[0]
        for k in ('static_score', 'traj_score', 'rhythm_score', 'pressure_score'):
            vals = [x[k] for x in top if x.get(k) is not None]
            best[k] = round(float(np.mean(vals)), 4) if vals else None
        best['score'] = round(clip01(avg_score), 6)
        return best

    @staticmethod
    def _feedback_for_pair(p_ex_item: Dict[str, np.ndarray], r_ex_item: Optional[Dict[str, np.ndarray]],
                           detail: Dict[str, Any]) -> List[str]:
        out: List[str] = []
        if p_ex_item and r_ex_item and 'rhythm' in p_ex_item and 'rhythm' in r_ex_item:
            pr = p_ex_item['rhythm'].reshape(-1)
            rr = r_ex_item['rhythm'].reshape(-1)
            pk, rk = int(round(float(pr[9]))), int(round(float(rr[9])))
            pdur, rdur = math.exp(float(pr[0])), math.exp(float(rr[0]))
            if pk != rk:
                out.append(f'抬笔分段与基准不同（本次 {pk} 笔，基准 {rk} 笔），连笔习惯差异较大')
            if abs(float(pr[8] - rr[8])) > 0.18:
                out.append('整体高宽比例与基准偏差偏大，请按平时的字形比例书写')
            if abs(float(pr[0] - rr[0])) > 0.32:
                pct = int(round(abs(pdur - rdur) / max(rdur, 1e-3) * 100))
                direction = '偏快' if pdur < rdur else '偏慢'
                out.append(f'书写速度{direction}（用时约 {pdur:.1f} 秒，基准约 {rdur:.1f} 秒，相差约 {pct}%）')
            elif abs(float(pr[7] - rr[7])) > 0.24:
                out.append('下行笔画倾斜角度与基准偏差较大，注意执笔姿势与手腕角度')
            elif abs(float(pr[5] - rr[5])) > 0.65 and float(pr[6]) > 0.01 and float(rr[6]) > 0.01:
                out.append('笔间停顿节奏与基准差异较明显')
        static_s = detail.get('static_score')
        traj_s = detail.get('traj_score')
        if static_s is not None and static_s < 0.38 and len(out) < 3:
            out.append('整体字形结构与注册基准差异较大')
        if traj_s is not None and traj_s < 0.45 and len(out) < 3:
            out.append('笔迹走向或笔顺与注册基准差异较大')
        return out[:3]

    def compare_detail(self, probe: BioTemplate, ref: BioTemplate) -> Dict[str, Any]:
        probe_sources = self._all_sources(probe)
        ref_sources = self._all_sources(ref)
        if not probe_sources or not ref_sources:
            return {'score': 0.0, 'mode': 'none', 'static_score': None, 'traj_score': None,
                    'rhythm_score': None, 'pressure_score': None, 'matched_channel': '',
                    'cross_channel': False, 'feedback': ['缺少可比对的签名特征']}

        probe_groups: Dict[str, List[Tuple[Dict[str, np.ndarray], bool]]] = {}
        probe_it = canonical_input_type(probe.meta.get('input_type'))
        for ck, ex, flag in probe_sources:
            probe_groups.setdefault(ck, []).append((ex, flag))
        ref_groups: Dict[str, List[Tuple[Dict[str, np.ndarray], bool]]] = {}
        for ck, ex, flag in ref_sources:
            ref_groups.setdefault(ck, []).append((ex, flag))

        p_keys = [probe_it] if probe_it in probe_groups else list(probe_groups.keys())
        candidates: List[Dict[str, Any]] = []
        for p_ck in p_keys:
            p_items = probe_groups[p_ck]
            if p_ck in INPUT_CHANNELS and p_ck in ref_groups:
                r_keys = [p_ck]   # 有同方式专用基准时，只跟该方式基准比
            else:
                r_keys = list(ref_groups.keys())
            for r_ck in r_keys:
                per_probe: List[Dict[str, Any]] = []
                for p_ex, p_flag in p_items:
                    one = self._best_in_group(p_ex, p_flag, ref_groups[r_ck], r_ck)
                    one['_p_ex'] = p_ex
                    per_probe.append(one)
                best_probe_one = max(per_probe, key=lambda x: x['score'])
                merged = dict(best_probe_one)
                if len(per_probe) > 1:
                    merged['score'] = round(float(np.mean([x['score'] for x in per_probe])), 6)
                cross = bool(p_ck in INPUT_CHANNELS and r_ck in INPUT_CHANNELS and r_ck != p_ck)
                merged['matched_channel'] = '' if r_ck == 'default' else r_ck
                merged['cross_channel'] = cross
                candidates.append(merged)

        non_cross = [c for c in candidates if not c.get('cross_channel')]
        pool = non_cross or candidates
        chosen = max(pool, key=lambda x: x['score'])
        feedback = self._feedback_for_pair(chosen.get('_p_ex', {}), chosen.get('_ref'), chosen)
        if chosen.get('cross_channel'):
            feedback.insert(0, '未录入当前输入方式的专用基准，本次为跨输入方式参考比对，建议补录该方式签名')
        elif not feedback:
            feedback = ['字形结构、笔序与书写节奏与基准保持一致']
        return {
            'score': float(chosen.get('score', 0.0)),
            'mode': chosen.get('mode', 'static_only'),
            'static_score': chosen.get('static_score'),
            'traj_score': chosen.get('traj_score'),
            'rhythm_score': chosen.get('rhythm_score'),
            'pressure_score': chosen.get('pressure_score'),
            'matched_channel': chosen.get('matched_channel', ''),
            'cross_channel': bool(chosen.get('cross_channel', False)),
            'feedback': feedback[:3],
        }

    def compare(self, a: BioTemplate, b: BioTemplate) -> float:
        return float(self.compare_detail(a, b)['score'])

    # ------------------------------------------------------------------
    # 动态合理性检查（启发式，不冒充硬件生物活体证明）
    # ------------------------------------------------------------------
    def liveness(self, sample: BioSample) -> LivenessReport:
        parsed = self._parse_points(sample)
        if parsed is None or len(parsed.arr) < 10:
            return LivenessReport(
                passed=True, score=0.56, mode='heuristic',
                reasons=['静态签名未包含书写过程，仅做静态笔迹比对，不作动态防伪结论'],
            )
        ink, _, info = self._ink_from_strokes(parsed)
        _, dstat = self._dynamic_v3_arrays(parsed, ink, self._pressure_effective(parsed, sample))
        speed_var_s = clip01(dstat['cv_speed'] / 0.20)
        curve_s = clip01(dstat['mean_turn'] / 0.06)
        live_dur_hi = _DURATION_PROFILES.get(parsed.input_type, _DEFAULT_DURATION_PROFILE)[4]
        dur_s = 1.0 if 0.25 <= dstat['duration'] <= live_dur_hi else 0.2
        pause_ind = 1.0 if dstat['pause_count'] >= 1 else 0.5
        score = clip01(0.40 * speed_var_s + 0.38 * curve_s + 0.12 * dur_s + 0.10 * pause_ind)
        issues = []
        if dstat['points'] < 25 or dstat['duration'] < 0.22 or info['path_norm'] < 0.40:
            issues.append('书写过程过短或有效轨迹点不足')
        if speed_var_s < 0.25:
            issues.append('运笔速度过于恒定，缺少自然节奏起伏')
        if curve_s < 0.25:
            issues.append('轨迹接近机械直线，请按平时习惯手写完整姓名')
        passed = bool(score >= 0.45 and not issues)
        reasons = issues if issues else (
            ['动态合理性通过（节奏起伏与笔迹走向自然）']
            + (['含真实压感变化'] if dstat['pressure_std'] > 0.01 else ['非压感输入：依据字形、笔序与节奏特征']))
        return LivenessReport(passed=passed, score=round(score, 4), mode='heuristic',
                              reasons=reasons, spoof_type='' if passed else 'mechanical_motion')
