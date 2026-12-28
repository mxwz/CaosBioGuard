"""人脸模态引擎：InsightFace 封装 + 质量自适应阈值 + 1:N margin 判决。

相对旧实现的增强点：
1. **质量门控**：清晰度、姿态、人脸占比、检测置信度共同决定本次是否可信；
2. **自适应阈值**：质量越低，放行阈值越高，避免「糊脸高分」误放行；
3. **Margin 判决**：不仅看第一名分数，还要求与第二名拉开差距，降低撞脸；
4. **多帧聚合**：注册时按质量加权平均多帧特征，比单帧模板更稳；
5. **活体前置**：``verify`` 明确要求活体先通过（由 liveness 层负责）。
"""

from __future__ import annotations

import math
import os
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import cv2

from ..base import ImageEngine, TemplateGallery, clip01, cosine_score, ensure_gray, image_quality, l2norm
from ..types import BioSample, BioTemplate, LivenessReport, MatchResult, ModalitySpec, QualityReport


FACE_SPEC = ModalitySpec(
    name='face',
    label='人脸',
    kind='image',
    description='基于 InsightFace 的 512 维特征比对，支持质量自适应与多帧聚合。',
    hardware='USB/UVC 摄像头、MIPI CSI 摄像头',
    supports_liveness=True,
    default_threshold=0.55,
    security_level=2,
)

_ORT_TUNED = False
_DEFAULT_FACE_MODULES = ('detection', 'recognition')


def resolve_face_modules(model_modules: Optional[Any] = None) -> Optional[list]:
    """解析 FaceAnalysis 需要加载的任务模块。

    业务身份核验与活体只需 ``detection``（bbox + 5 点 kps）与 ``recognition``（embedding）。
    buffalo_l 默认还会加载 ``genderage`` / ``landmark_2d_106`` / ``landmark_3d_68`` 三个任务：
    光 1k3d68 权重就 143MB，在树莓派实测会让 RSS 多占约 200MB、单帧 CPU 时间增加约 21%，
    并为每个模型各建一套 onnxruntime 线程池。默认只加载检测与识别；
    需要年龄性别/稠密关键点时设 ``CAOS_FACE_MODULES=all``（或传 ``model_modules=None`` 配合 all）。
    """
    raw = model_modules
    if raw is None:
        raw = os.environ.get('CAOS_FACE_MODULES', '').strip() or 'detection,recognition'
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ('all', '*'):
            return None
        items = [p.strip() for p in raw.split(',') if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(p).strip() for p in raw if str(p).strip()]
    else:
        items = []
    return items or list(_DEFAULT_FACE_MODULES)


def tune_onnxruntime_threads() -> None:
    """限制 ONNX Runtime 的线程数并关闭自旋等待（幂等）。

    InsightFace 建会话时不给 SessionOptions，ORT 默认按物理核数开线程且允许自旋：
    4 核边缘盒子上即使推理频率很低，4 个线程也会一直空转，把 CPU 吃满导致
    Web 后台点击变慢。这里在首次加载前打一次补丁，统一成
    ``CAOS_ORT_THREADS``（默认 2）线程 + 非自旋。
    """
    global _ORT_TUNED
    if _ORT_TUNED:
        return
    try:
        import onnxruntime as ort
    except Exception:
        return
    init = getattr(ort.InferenceSession, '__init__', None)
    if init is None or getattr(ort.InferenceSession, '_caos_tuned', False):
        _ORT_TUNED = True
        return

    try:
        from inference_tuning import resolve_ort_threads
        threads = resolve_ort_threads()
    except Exception:
        threads = max(1, int(os.environ.get('CAOS_ORT_THREADS', '') or 0) or 2)

    def _patched(self, path_or_bytes, sess_options=None, providers=None,
                 provider_options=None, **kwargs):
        if sess_options is None:
            so = ort.SessionOptions()
            so.intra_op_num_threads = threads
            so.inter_op_num_threads = 1
            try:
                so.add_session_config_entry('session.intra_op.allow_spinning', '0')
                so.add_session_config_entry('session.inter_op.allow_spinning', '0')
            except Exception:
                pass
            sess_options = so
        return init(self, path_or_bytes, sess_options, providers,
                    provider_options, **kwargs)

    _patched._caos_tuned = True
    ort.InferenceSession.__init__ = _patched
    ort.InferenceSession._caos_tuned = True
    _ORT_TUNED = True


class FaceEngine(ImageEngine):
    """InsightFace 引擎（惰性加载，避免 import 即占用显存）。"""

    spec = FACE_SPEC

    def __init__(self, app: Any = None, ctx_id: Optional[int] = None,
                 det_size: Tuple[int, int] = (640, 640), model_name: str = 'buffalo_l',
                 model_modules: Optional[Any] = None):
        self._app = app
        self._model_name = model_name
        self._det_size = det_size
        self._ctx_id = ctx_id
        self._model_modules = model_modules
        self._lock = threading.RLock()
        self._load_error = ''
        self._pad_gate = None

    # ------------------------------------------------------------------
    # 模型
    # ------------------------------------------------------------------
    def set_model(self, app: Any) -> None:
        """注入外部已加载的 FaceAnalysis 实例，避免重复加载。"""
        self._app = app

    def get_face_app(self) -> Any:
        """供 Kiosk 连续视频复用同一个 InsightFace 应用。"""
        return self._ensure_model()

    def _model_name_or_path(self) -> str:
        """模型解析顺序：环境变量 → 仓库 models/ → PyInstaller 内置 → 默认名称（~/.insightface）。

        仓库内置模型让「克隆即用」成立：源码部署不需要再往 ~/.insightface 手工拷模型，
        也不能依赖运行期联网下载（现场经常没有外网）。
        """
        override = os.environ.get('CAOS_FACE_MODEL_DIR', '').strip()
        if override:
            candidate = Path(override)
            if candidate.exists() and any(candidate.glob('*.onnx')):
                return str(candidate)
        repo_models = Path(__file__).resolve().parents[2] / 'models' / 'insightface' / self._model_name
        if repo_models.exists() and any(repo_models.glob('*.onnx')):
            return str(repo_models)
        meipass = getattr(sys, '_MEIPASS', '')
        if meipass:
            bundled = Path(meipass) / 'insightface' / 'models' / self._model_name
            if bundled.exists() and any(bundled.glob('*.onnx')):
                return str(bundled)
        return self._model_name

    def _ensure_model(self) -> Any:
        if self._app is not None:
            return self._app
        with self._lock:
            if self._app is not None:
                return self._app
            if self._load_error:
                raise RuntimeError(self._load_error)
            try:
                from insightface.app import FaceAnalysis  # type: ignore
            except Exception as exc:  # pragma: no cover - 环境相关
                self._load_error = f'未安装 insightface: {exc}'
                raise RuntimeError(self._load_error) from exc
            tune_onnxruntime_threads()  # 建会话前限线程、关自旋，避免边缘机 CPU 被吃满
            ctx = self._ctx_id
            if ctx is None:
                try:
                    import onnxruntime
                    providers = onnxruntime.get_available_providers()
                    ctx = 0 if 'CUDAExecutionProvider' in providers else -1
                except Exception:
                    ctx = -1
            name_or_path = self._model_name_or_path()
            modules = resolve_face_modules(self._model_modules)
            try:
                if modules:
                    app = FaceAnalysis(name=name_or_path, allowed_modules=list(modules))
                else:
                    app = FaceAnalysis(name=name_or_path)
            except TypeError:
                # 兼容不支持 allowed_modules 参数的极老 InsightFace 版本
                app = FaceAnalysis(name=name_or_path)
            app.prepare(ctx_id=ctx, det_size=self._det_size)
            self._app = app
            return app

    def check_available(self) -> Tuple[bool, str]:
        """状态检查只验证依赖和本地模型，不触发模型下载。

        实际 enroll/verify 时仍由 ``_ensure_model`` 懒加载；这样健康检查、
        页面渲染和测试不会阻塞在网络下载上。
        """
        if self._app is not None:
            return True, ''
        if self._load_error:
            return False, self._load_error
        try:
            import insightface  # noqa: F401
        except Exception as exc:
            return False, f'未安装 insightface: {exc}'
        name_or_path = self._model_name_or_path()
        model_path = Path(name_or_path) if Path(name_or_path).is_absolute() else Path.home() / '.insightface' / 'models' / name_or_path
        if model_path.exists() and any(model_path.glob('*.onnx')):
            return True, ''
        return False, (
            f'InsightFace 已安装，但 {self._model_name} 模型未就绪；'
            '实际调用时将尝试加载或下载。'
        )

    def _image(self, sample: BioSample) -> np.ndarray:
        """人脸引擎必须保留 BGR 三通道，不能使用通用图像引擎的灰度化。"""
        if sample.kind != 'image':
            raise ValueError(f'{self.label}需要图像样本，收到 {sample.kind}')
        img = np.asarray(sample.data)
        if img.ndim == 2:
            img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        elif img.ndim == 3 and img.shape[2] == 4:
            img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
        elif img.ndim != 3 or img.shape[2] != 3:
            raise ValueError(f'人脸图像格式无效，形状为 {img.shape}')
        return np.ascontiguousarray(img)

    def set_pad_gate(self, gate: Any) -> None:
        self._pad_gate = gate

    def liveness(self, sample: BioSample) -> LivenessReport:
        """人脸 PAD：先检测人脸框，再交给 FacePadGate，不能走通用 disabled。"""
        img = self._image(sample)
        app = self._ensure_model()
        with self._lock:
            faces = app.get(img)
        if not faces:
            return LivenessReport(False, 0.0, 'detection', ['未检测到人脸，无法执行活体检测'])
        face = max(faces, key=lambda f: float((f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])))
        if self._pad_gate is None:
            from ..liveness import FaceLivenessDetector, FacePadGate, LivenessPolicy
            from ..pad_iic import load_default_pad_model
            self._pad_gate = FacePadGate(
                FaceLivenessDetector(load_default_pad_model()),
                LivenessPolicy(consecutive=1),
            )
        return self._pad_gate.check(img, face.bbox, face.kps)

    # ------------------------------------------------------------------
    # 质量
    # ------------------------------------------------------------------
    def assess(self, frame: np.ndarray, face: Any, min_face_ratio: float = 0.06) -> QualityReport:
        """综合评估单张人脸：清晰度 + 姿态 + 占比 + 检测分。"""
        gray = ensure_gray(frame)
        h, w = gray.shape[:2]
        base = image_quality(gray)
        bbox = np.asarray(getattr(face, 'bbox', [0, 0, 0, 0]), dtype=np.float32).astype(int)
        x1, y1, x2, y2 = [int(v) for v in bbox[:4]]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        if x2 <= x1 or y2 <= y1:
            return QualityReport(0.0, False, base.metrics, base.issues + ['人脸框无效'])
        crop = gray[y1:y2, x1:x2]
        face_ratio = ((x2 - x1) * (y2 - y1)) / float(w * h)
        pose = self._pose(face)
        det = float(getattr(face, 'det_score', 1.0) or 1.0)

        crop_quality = image_quality(crop, min_side=48)
        metrics = dict(base.metrics)
        metrics.update({
            'face_ratio': face_ratio,
            'det_score': det,
            'yaw': pose['yaw'],
            'pitch': pose['pitch'],
            'roll': pose['roll'],
            'crop_sharpness': crop_quality.metrics.get('sharpness', 0.0),
        })
        issues = list(crop_quality.issues)

        # 加权：人脸区域清晰度最重要，其次姿态与占比
        score = 0.34 * crop_quality.metrics.get('sharpness', 0.0)
        score += 0.20 * clip01(1.0 - abs(pose['yaw']) / 0.55)
        score += 0.14 * clip01(1.0 - abs(pose['pitch']) / 0.45)
        score += 0.12 * clip01(1.0 - abs(pose['roll']) / 0.50)
        score += 0.12 * clip01(face_ratio / max(min_face_ratio * 2.0, 0.12))
        score += 0.08 * clip01((det - 0.35) / 0.55)

        if abs(pose['yaw']) > 0.55:
            issues.append('侧脸角度过大')
        if abs(pose['pitch']) > 0.45:
            issues.append('俯仰角过大')
        if face_ratio < min_face_ratio:
            issues.append('人脸占比过小，请靠近')
        if det < 0.55:
            issues.append('检测置信度偏低')
        return QualityReport(score=clip01(score), passed=bool(score >= 0.48 and det >= 0.5), metrics=metrics, issues=issues)

    @staticmethod
    def _pose(face: Any) -> Dict[str, float]:
        """由 5 点关键点估计近似 yaw/pitch/roll（归一化到 [-1,1] 附近）。"""
        kps = getattr(face, 'kps', None)
        try:
            pts = np.asarray(kps, dtype=np.float32)
        except Exception:
            pts = None
        if pts is None or pts.shape[0] < 3:
            return {'yaw': 0.0, 'pitch': 0.0, 'roll': 0.0}
        left_eye, right_eye, nose = pts[0], pts[1], pts[2]
        eye_mid = (left_eye + right_eye) / 2.0
        eye_dist = float(np.linalg.norm(right_eye - left_eye)) + 1e-6
        yaw = float((nose[0] - eye_mid[0]) / eye_dist)
        pitch = float((nose[1] - eye_mid[1]) / eye_dist) - 0.35
        roll = float(math.atan2(right_eye[1] - left_eye[1], right_eye[0] - left_eye[0])) / (math.pi / 2)
        return {'yaw': yaw, 'pitch': pitch, 'roll': roll}

    # ------------------------------------------------------------------
    # 提取
    # ------------------------------------------------------------------
    def extract(self, sample: BioSample) -> BioTemplate:
        img = self._image(sample)
        app = self._ensure_model()
        with self._lock:
            faces = app.get(img)
        if not faces:
            raise ValueError('未检测到人脸')
        face = max(faces, key=lambda f: float((f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])))
        quality = self.assess(img, face)
        emb = l2norm(np.asarray(face.embedding, dtype=np.float32))
        bbox = np.asarray(face.bbox, dtype=np.float32)
        kps = np.asarray(getattr(face, 'kps', np.zeros((5, 2), dtype=np.float32)), dtype=np.float32)
        pose = self._pose(face)
        return BioTemplate(
            modality=self.name,
            version=2,
            arrays={
                'embedding': emb.reshape(1, -1),
                'bbox': bbox.reshape(1, 4),
                'kps': kps.reshape(1, -1),
            },
            meta={
                'det_score': float(getattr(face, 'det_score', 0.0) or 0.0),
                'pose': pose,
                'face_ratio': float(quality.metrics.get('face_ratio', 0.0)),
                'source': 'insightface',
            },
            quality=quality.score,
        )

    def extract_many(self, frames: Sequence[np.ndarray], max_samples: int = 5,
                     min_quality: float = 0.45) -> List[BioTemplate]:
        """从多帧中筛选高质量模板（注册时使用）。"""
        out: List[BioTemplate] = []
        for frame in frames:
            try:
                t = self.extract(BioSample.image(frame))
            except Exception:
                continue
            if t.quality >= min_quality:
                out.append(t)
            if len(out) >= max_samples:
                break
        return out

    # ------------------------------------------------------------------
    # 比对
    # ------------------------------------------------------------------
    def compare(self, a: BioTemplate, b: BioTemplate) -> float:
        if 'embedding' not in a.arrays or 'embedding' not in b.arrays:
            return 0.0
        return cosine_score(a.arrays['embedding'].reshape(-1), b.arrays['embedding'].reshape(-1))

    def threshold_for(self, quality: float, base: Optional[float] = None) -> float:
        """质量自适应阈值：质量 1.0 时用基础阈值，质量 0 时上浮 0.10。"""
        base = self.threshold if base is None else float(base)
        return float(np.clip(base + 0.10 * (1.0 - clip01(quality)), 0.0, 0.99))

    def match_gallery(self, probe: BioTemplate, entries: Sequence[Tuple[str, BioTemplate]],
                      threshold: Optional[float] = None, margin_threshold: float = 0.06) -> MatchResult:
        thr = self.threshold_for(probe.quality, threshold)
        gallery = TemplateGallery(entries)
        return gallery.match(probe, self.compare, thr, margin_threshold=margin_threshold)

    def aggregate(self, templates: Sequence[BioTemplate]) -> BioTemplate:
        """人脸模板只用 embedding 聚合，姿态/框信息取质量最高的一帧。"""
        valid = [t for t in templates if 'embedding' in t.arrays]
        if not valid:
            raise ValueError('没有可用人脸模板')
        weights = [max(t.quality, 0.01) for t in valid]
        stacked = np.stack([l2norm(t.arrays['embedding'].reshape(-1)) for t in valid], axis=0)
        w = np.asarray(weights, dtype=np.float32)
        emb = (stacked * (w / w.sum())[:, None]).sum(axis=0)
        emb = l2norm(emb)
        best = max(valid, key=lambda t: t.quality)
        return BioTemplate(
            modality=self.name,
            version=2,
            arrays={'embedding': emb.reshape(1, -1)},
            meta={'samples': len(valid), 'aggregated': True,
                  'pose': best.meta.get('pose', {}),
                  'det_score': best.meta.get('det_score', 0.0)},
            quality=float(np.mean([t.quality for t in valid])),
        )

    def describe(self) -> Dict[str, Any]:
        available, reason = self.check_available()
        return {
            'name': self.name, 'label': self.label,
            'available': available, 'reason': reason,
            'model': self._model_name,
            'threshold': self.threshold,
        }
