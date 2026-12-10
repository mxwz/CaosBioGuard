"""仓库自带的 RGB 活体模型（ModelScope FLRGB，``iic/model.onnx``）适配器。

模型来自 ModelScope ``iic/cv_manual_face-liveness_flrgb``（MIT），输入
``1x3x112x112`` RGB，输出 ``final_actions`` 两维概率（index 0 = 假体，
index 1 = 真人）。预处理按模型 README：以人脸框为基础，上下左右各扩
``96/112`` 个人脸宽高，短边对称扩成正方形，resize 到 128 后中心裁 112。

只依赖 numpy / opencv / onnxruntime，不引入 PyTorch；模型文件缺失或
onnxruntime 不可用时返回 ``None``，调用方自动回退到启发式。
"""

from __future__ import annotations

import os
from typing import Optional, Sequence, Tuple

import numpy as np

DEFAULT_MODEL_REL = os.path.join('iic', 'model.onnx')


def project_root() -> str:
    """仓库根目录（本文件位于 ``<root>/biometrics/``）。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class IicPadModel:
    """RGB 单帧活体模型，输出真人概率。"""

    name = 'iic-flrgb'

    def __init__(self, model_path: Optional[str] = None, providers: Optional[Sequence[str]] = None):
        self.model_path = model_path or os.path.join(project_root(), DEFAULT_MODEL_REL)
        if not os.path.isfile(self.model_path):
            raise FileNotFoundError(self.model_path)
        import onnxruntime as ort  # 延迟导入：没有 onnxruntime 时由调用方降级

        opts = ort.SessionOptions()
        opts.log_severity_level = 3  # 该模型会刷大量 initializer 警告，压掉
        # 边缘设备只有 4 核：默认 4 线程 + 自旋等待会把 CPU 全部吃满，Web 后台跟着卡
        try:
            try:
                from inference_tuning import resolve_ort_threads
                threads = resolve_ort_threads()
            except Exception:
                threads = max(1, int(os.environ.get('CAOS_ORT_THREADS', '') or 0) or 2)
            opts.intra_op_num_threads = threads
            opts.inter_op_num_threads = 1
            opts.add_session_config_entry('session.intra_op.allow_spinning', '0')
            opts.add_session_config_entry('session.inter_op.allow_spinning', '0')
        except Exception:
            pass
        self._session = ort.InferenceSession(
            self.model_path,
            sess_options=opts,
            providers=list(providers or ['CPUExecutionProvider']),
        )
        self._input = self._session.get_inputs()[0].name

    # -- 预处理 ---------------------------------------------------------
    @staticmethod
    def _crop(frame: np.ndarray, bbox: Sequence[float]) -> Optional[np.ndarray]:
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = (float(v) for v in bbox[:4])
        fw, fh = x2 - x1, y2 - y1
        if fw <= 1 or fh <= 1:
            return None
        ex, ey = fw * 96.0 / 112.0, fh * 96.0 / 112.0
        x1, y1, x2, y2 = x1 - ex, y1 - ey, x2 + ex, y2 + ey
        side = max(x2 - x1, y2 - y1)
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        x1, x2 = int(max(0, cx - side / 2)), int(min(w, cx + side / 2))
        y1, y2 = int(max(0, cy - side / 2)), int(min(h, cy + side / 2))
        if x2 - x1 < 8 or y2 - y1 < 8:
            return None
        patch = frame[y1:y2, x1:x2]
        # 贴边时裁剪结果不是正方形，直接 resize 会把脸压扁；按官方预处理补边成正方形
        ph, pw = patch.shape[:2]
        side_px = max(ph, pw)
        top, bottom = (side_px - ph) // 2, side_px - ph - (side_px - ph) // 2
        left, right = (side_px - pw) // 2, side_px - pw - (side_px - pw) // 2
        if top or bottom or left or right:
            import cv2

            patch = cv2.copyMakeBorder(patch, top, bottom, left, right, cv2.BORDER_REPLICATE)
        patch = cv2_resize(patch, (128, 128))
        return patch[8:120, 8:120]

    @staticmethod
    def _to_input(patch_bgr: np.ndarray) -> np.ndarray:
        import cv2

        rgb = cv2.cvtColor(patch_bgr, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        rgb = (rgb - 0.5) / 0.5
        return np.transpose(rgb, (2, 0, 1))[None].copy()

    # -- 推理 -----------------------------------------------------------
    def predict_face(self, frame: np.ndarray, bbox: Sequence[float]) -> Tuple[str, np.ndarray]:
        """按人脸框裁剪后推理，返回 ``(label, [fake, genuine])``。"""
        patch = self._crop(frame, bbox)
        if patch is None:
            raise ValueError('人脸框过小，无法裁剪活体输入')
        out = np.asarray(self._session.run(None, {self._input: self._to_input(patch)})[0]).reshape(-1)
        out = out.astype(np.float32)
        if out.size >= 2:
            prob = out[:2]
            total = float(prob.sum())
            prob = prob / total if total > 0 else np.array([0.5, 0.5], np.float32)
        else:  # 单 logit 时按 sigmoid 视作真人概率
            genuine = float(1.0 / (1.0 + np.exp(-out[0])))
            prob = np.array([1.0 - genuine, genuine], np.float32)
        genuine_score = float(prob[1])
        return ('Genuine' if genuine_score >= 0.5 else 'Spoofing'), prob

    def predict_frame(self, patch: np.ndarray) -> Tuple[str, np.ndarray]:
        """兼容 ``FaceLivenessDetector`` 的旧接口：输入已裁好的人脸图。"""
        patch = cv2_resize(patch, (128, 128))[8:120, 8:120]
        out = np.asarray(self._session.run(None, {self._input: self._to_input(patch)})[0]).reshape(-1)
        out = out.astype(np.float32)
        if out.size >= 2:
            prob = out[:2]
            total = float(prob.sum())
            prob = prob / total if total > 0 else np.array([0.5, 0.5], np.float32)
        else:
            genuine = float(1.0 / (1.0 + np.exp(-out[0])))
            prob = np.array([1.0 - genuine, genuine], np.float32)
        return ('Genuine' if prob[1] >= 0.5 else 'Spoofing'), prob


def cv2_resize(image: np.ndarray, size: Tuple[int, int]) -> np.ndarray:
    import cv2

    return cv2.resize(image, size, interpolation=cv2.INTER_LINEAR)


_CACHE: dict = {}


def load_default_pad_model() -> Optional[IicPadModel]:
    """加载仓库自带模型；缺失或依赖不可用时返回 ``None``（缓存单例）。"""
    if 'model' in _CACHE:
        return _CACHE['model']
    path = os.environ.get('CAOS_PAD_MODEL') or os.path.join(project_root(), DEFAULT_MODEL_REL)
    model = None
    if os.path.isfile(path):
        try:
            model = IicPadModel(path)
        except Exception as exc:  # 缺 onnxruntime / 模型损坏
            print(f'[pad] 加载 {path} 失败，回退启发式：{exc}')
    _CACHE['model'] = model
    return model
