"""端侧人脸框的实时跟踪。

为什么需要它：树莓派上一次「检测 + 特征 + 比对」要 1 秒以上，如果检测框只在
推理结果回来时更新，人一走快，框就停在原地——看起来像“框画错了”。这里在每帧
之间用模板匹配接力（缩小到一半灰度图做，单帧开销很小），检测结果一到就换新模板，
既不额外跑推理，也不会让框冻结。

为什么不用 OpenCV 自带的 KCF/MOSSE：OpenCV 5.x 已经移除了这些 legacy tracker，
现场装的是哪个版本不可控；模板匹配零依赖，退化时也只是“停止跟踪”，不会报错。

坐标约定：输入/输出都是原始帧像素坐标（未镜像）；镜像由 UI 绘制层处理。
"""

from __future__ import annotations

from typing import Optional, Sequence

import numpy as np


class FaceTracker:
    """基于模板匹配的轻量跟踪器；``scale`` 越小越快、越粗糙。"""

    SEARCH_PAD = 0.8       # 在上一帧位置周围扩这个比例的范围里找
    MIN_SCORE = 0.55        # 低于该相关度视为跟丢

    def __init__(self, scale: float = 0.5) -> None:
        self.scale = max(0.2, min(1.0, float(scale)))
        self._template: Optional[np.ndarray] = None
        self._box: Optional[list] = None      # 小图坐标 x1,y1,x2,y2
        self._miss = 0
        self._hits = 0

    @property
    def active(self) -> bool:
        return self._template is not None and self._box is not None

    # ------------------------------------------------------------------
    def _prep(self, frame: np.ndarray) -> Optional[np.ndarray]:
        try:
            import cv2
        except Exception:
            return None
        if frame is None or getattr(frame, 'size', 0) == 0:
            return None
        try:
            small = cv2.resize(frame, None, fx=self.scale, fy=self.scale,
                               interpolation=cv2.INTER_AREA)
            if small.ndim == 3:
                small = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            return small
        except Exception:
            return None

    def reset(self, frame: np.ndarray, bbox: Sequence[float]) -> bool:
        """检测结果到达时重置模板。"""
        gray = self._prep(frame)
        if gray is None or bbox is None or len(bbox) < 4:
            self.stop()
            return False
        h, w = gray.shape[:2]
        x1 = int(max(0, min(w - 4, float(bbox[0]) * self.scale)))
        y1 = int(max(0, min(h - 4, float(bbox[1]) * self.scale)))
        x2 = int(max(x1 + 4, min(w, float(bbox[2]) * self.scale)))
        y2 = int(max(y1 + 4, min(h, float(bbox[3]) * self.scale)))
        patch = gray[y1:y2, x1:x2]
        if patch.size < 64:
            self.stop()
            return False
        self._template = patch.copy()
        self._box = [x1, y1, x2, y2]
        self._miss = 0
        self._hits = 0
        return True

    def update(self, frame: np.ndarray) -> Optional[list]:
        """每帧调用；匹配失败返回 ``None`` 并停用，等下一次检测重建。"""
        if not self.active:
            return None
        try:
            import cv2
        except Exception:
            self.stop()
            return None
        gray = self._prep(frame)
        if gray is None:
            self.stop()
            return None
        x1, y1, x2, y2 = self._box
        bw, bh = max(2, x2 - x1), max(2, y2 - y1)
        pad_x, pad_y = int(bw * self.SEARCH_PAD), int(bh * self.SEARCH_PAD)
        h, w = gray.shape[:2]
        sx1, sy1 = max(0, x1 - pad_x), max(0, y1 - pad_y)
        sx2, sy2 = min(w, x2 + pad_x), min(h, y2 + pad_y)
        window = gray[sy1:sy2, sx1:sx2]
        if window.shape[0] < bh or window.shape[1] < bw:
            self.stop()
            return None
        # 镜头被挡/全黑时，模板匹配会给出无意义的“最大相关”，直接判失效
        if float(window.std()) < 2.0:
            self.stop()
            return None
        try:
            result = cv2.matchTemplate(window, self._template, cv2.TM_CCOEFF_NORMED)
            _min, max_val, _min_loc, max_loc = cv2.minMaxLoc(result)
        except Exception:
            self.stop()
            return None
        if max_val < self.MIN_SCORE:
            self._miss += 1
            if self._miss >= 2:
                self.stop()
            return None
        self._miss = 0
        self._hits += 1
        nx, ny = sx1 + max_loc[0], sy1 + max_loc[1]
        self._box = [nx, ny, nx + bw, ny + bh]
        # 每 8 帧用当前画面刷新一次模板，适应轻微形变/光照变化
        if self._hits % 8 == 0:
            fresh = gray[ny:ny + bh, nx:nx + bw]
            if fresh.size == self._template.size:
                self._template = fresh.copy()
        inv = 1.0 / self.scale
        return [nx * inv, ny * inv, (nx + bw) * inv, (ny + bh) * inv]

    def stop(self) -> None:
        self._template = None
        self._box = None
        self._miss = 0
        self._hits = 0

