"""端侧人脸框的实时跟踪。

为什么单独一个线程：树莓派上一次「检测 + 特征 + 比对」要 1 秒以上，而画面是
15~20fps。如果跟踪也在 UI 线程里做，一次 resize + 模板匹配就能把重绘挤掉几帧，
看起来就是“框一顿一顿”。这里把跟踪放到独立线程，只把最新的框丢回 UI：

- 相机每出一帧就 ``push`` 一帧（只保留最新，积压的旧帧直接丢）；
- 跟踪线程对每帧做人脸跟踪（模板匹配 + 速度预测，必要时用 Haar 重新捕获），
  按帧率输出框；
- 推理线程仍然只负责“这是谁、活体过不过”，结果回来时只用于校准/换模板，
  不再拿 1 秒前的旧框去覆盖当前画面。

为什么不用 OpenCV 的 KCF/MOSSE：OpenCV 5.x 已移除 legacy tracker，现场装哪个
版本不可控；模板匹配 + Haar 零依赖，退化时只是“停止跟踪”，不会报错。

坐标约定：输入/输出都是原始帧像素坐标（未镜像）；镜像由 UI 绘制层处理。
"""

from __future__ import annotations

import threading
import time
from typing import Optional, Sequence, Tuple

import numpy as np


def _iou(a: Sequence[float], b: Sequence[float]) -> float:
    ax1, ay1, ax2, ay2 = [float(v) for v in a[:4]]
    bx1, by1, bx2, by2 = [float(v) for v in b[:4]]
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    union = max(1e-6, (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter)
    return inter / union


class FaceTracker:
    """模板匹配 + 速度预测的轻量跟踪器；``scale`` 越小越快、越粗糙。"""

    SEARCH_PAD = 0.55       # 基础搜索半径（相对框宽/高）
    MIN_SCORE = 0.45        # 低于该相关度视为本帧不可信
    HOLD_MAX = 5            # 连续失配时按速度外推的最多帧数
    SMOOTH = 0.65           # 新框权重，兼顾跟手与抗抖
    REACQUIRE_EVERY = 15    # 隔多少帧用 Haar 校准一次，防缓慢漂移

    def __init__(self, scale: float = 0.5, idle_detect_interval: float = 1.0) -> None:
        self.scale = max(0.2, min(1.0, float(scale)))
        self.idle_detect_interval = max(0.2, float(idle_detect_interval))
        self._last_idle_detect_ts = 0.0
        self._template: Optional[np.ndarray] = None
        self._box: Optional[list] = None      # 小图坐标 x1,y1,x2,y2
        self._vel = (0.0, 0.0)                # 小图坐标下每帧位移
        self._miss = 0
        self._hits = 0
        self._cascade = None
        self._cascade_failed = False
        self._yunet = None
        self._yunet_failed = False
        self._tick = 0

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

    def _haar(self):
        if self._cascade is not None or self._cascade_failed:
            return self._cascade
        try:
            import cv2
            path = cv2.data.haarcascades + 'haarcascade_frontalface_default.xml'
            cascade = cv2.CascadeClassifier(path)
            if cascade.empty():
                raise RuntimeError('cascade empty')
            self._cascade = cascade
        except Exception:
            self._cascade_failed = True
            self._cascade = None
        return self._cascade

    def _yunet_detector(self):
        """优先用 YuNet（快且准）；模型缺失/版本不支持时回退 Haar。"""
        if self._yunet is not None or self._yunet_failed:
            return self._yunet
        try:
            import cv2
            from pathlib import Path
            model = Path(__file__).resolve().parents[2] / 'models' / 'face' / 'face_detection_yunet_2023mar.onnx'
            if not model.exists() or not hasattr(cv2, 'FaceDetectorYN'):
                raise RuntimeError('yunet missing')
            self._yunet = cv2.FaceDetectorYN.create(
                str(model), '', (320, 320), 0.55, 0.3, 5000)
        except Exception:
            self._yunet_failed = True
            self._yunet = None
        return self._yunet

    def _detect(self, gray: np.ndarray) -> list:
        """小图上的轻量人脸检测，返回候选框（小图坐标）。"""
        h, w = gray.shape[:2]
        min_side = max(18, int(min(h, w) * 0.18))

        detector = self._yunet_detector()
        if detector is not None:
            try:
                import cv2
                # 再缩 0.6 判一次（约 384×216）：Pi 上单次从 ~36ms 降到 ~13ms，
                # 只用来“抓住/抓回”框，精度够，真框由模板跟踪维持
                shrink = 0.6
                dh, dw = max(1, int(h * shrink)), max(1, int(w * shrink))
                small = cv2.resize(gray, (dw, dh), interpolation=cv2.INTER_AREA)
                detector.setInputSize((dw, dh))
                bgr = cv2.cvtColor(small, cv2.COLOR_GRAY2BGR)
                _n, faces = detector.detect(bgr)
                out = []
                if faces is not None:
                    for f in faces:
                        x, y, fw, fh = [float(v) / shrink for v in f[:4]]
                        if fw < min_side or fh < min_side:
                            continue
                        out.append([int(x), int(y), int(x + fw), int(y + fh)])
                return out
            except Exception:
                self._yunet_failed = True

        cascade = self._haar()
        if cascade is None:
            return []
        try:
            faces = cascade.detectMultiScale(gray, scaleFactor=1.12, minNeighbors=4,
                                             minSize=(min_side, min_side))
        except Exception:
            return []
        return [[int(x), int(y), int(x + fw), int(y + fh)] for x, y, fw, fh in faces]

    def _grab_template(self, gray: np.ndarray, box: Sequence[int]) -> bool:
        x1, y1, x2, y2 = [int(v) for v in box]
        h, w = gray.shape[:2]
        x1, y1 = max(0, min(w - 4, x1)), max(0, min(h - 4, y1))
        x2, y2 = max(x1 + 4, min(w, x2)), max(y1 + 4, min(h, y2))
        patch = gray[y1:y2, x1:x2]
        if patch.size < 64:
            return False
        self._template = patch.copy()
        self._box = [x1, y1, x2, y2]
        self._miss = 0
        self._hits = 0
        self._vel = (0.0, 0.0)
        return True

    def reset(self, frame: np.ndarray, bbox: Sequence[float]) -> bool:
        """检测结果到达时重置模板。"""
        gray = self._prep(frame)
        if gray is None or bbox is None or len(bbox) < 4:
            self.stop()
            return False
        inv = self.scale
        small = [float(bbox[0]) * inv, float(bbox[1]) * inv,
                 float(bbox[2]) * inv, float(bbox[3]) * inv]
        if not self._grab_template(gray, small):
            self.stop()
            return False
        return True

    def _search(self, gray: np.ndarray) -> Tuple[Optional[list], float]:
        import cv2
        x1, y1, x2, y2 = self._box
        bw, bh = max(4, int(x2 - x1)), max(4, int(y2 - y1))
        # 人走得越快，搜索范围越大；上限防止窗口铺满全图
        pad_x = int(bw * (self.SEARCH_PAD + min(1.2, abs(self._vel[0]) / bw * 3)))
        pad_y = int(bh * (self.SEARCH_PAD + min(1.2, abs(self._vel[1]) / bh * 3)))
        h, w = gray.shape[:2]
        sx1, sy1 = max(0, int(x1) - pad_x), max(0, int(y1) - pad_y)
        sx2, sy2 = min(w, int(x2) + pad_x), min(h, int(y2) + pad_y)
        window = gray[sy1:sy2, sx1:sx2]
        if window.shape[0] < bh or window.shape[1] < bw:
            return None, 0.0
        if float(window.std()) < 2.0:
            return None, 0.0
        try:
            result = cv2.matchTemplate(window, self._template, cv2.TM_CCOEFF_NORMED)
            _min, score, _min_loc, max_loc = cv2.minMaxLoc(result)
        except Exception:
            return None, 0.0
        nx, ny = sx1 + max_loc[0], sy1 + max_loc[1]
        return [nx, ny, nx + bw, ny + bh], float(score)

    def track(self, gray: np.ndarray, frame: np.ndarray) -> Optional[list]:
        """核心一步：返回原始像素坐标框（可能带外推），失败返回 None。"""
        if not self.active:
            # 没有模板时的兜底轻量检测：按时间间隔节流（默认 1s 最多 1 次）。
            # 原先“每 2 帧一次”在 15fps 下每秒跑 7.5 次 YuNet，与主推理 reseed 完全重复。
            # 注意冷却时间戳在 stop()/clear() 时不重置，防止主推理 faces=0 触发 clear 后绕过节流。
            self._tick += 1
            now = time.monotonic()
            if now - self._last_idle_detect_ts < self.idle_detect_interval:
                return None
            self._last_idle_detect_ts = now
            faces = self._detect(gray)
            if faces:
                best = max(faces, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
                if self._grab_template(gray, best):
                    inv = 1.0 / self.scale
                    return [best[0] * inv, best[1] * inv, best[2] * inv, best[3] * inv]
            return None

        measured, score = self._search(gray)
        if measured is not None and score >= self.MIN_SCORE:
            px, py, pw, ph = self._box
            cx, cy = (px + pw) / 2.0, (py + ph) / 2.0
            nx, ny = (measured[0] + measured[2]) / 2.0, (measured[1] + measured[3]) / 2.0
            vx = 0.6 * self._vel[0] + 0.4 * (nx - cx)
            vy = 0.6 * self._vel[1] + 0.4 * (ny - cy)
            self._vel = (vx, vy)
            bw, bh = pw - px, ph - py
            # 平滑：跟手为主，但不让框在静止时抖
            sx = self.SMOOTH * measured[0] + (1 - self.SMOOTH) * (px + vx)
            sy = self.SMOOTH * measured[1] + (1 - self.SMOOTH) * (py + vy)
            self._box = [sx, sy, sx + bw, sy + bh]
            self._miss = 0
            self._hits += 1
            if self._hits % 8 == 0:
                self._grab_template(gray, self._box)
            elif self._hits % self.REACQUIRE_EVERY == 0:
                self._reacquire(gray)
        else:
            self._miss += 1
            if self._miss > self.HOLD_MAX:
                # 长时间跟丢：先用 Haar 抢救，救不回来才交还给推理结果
                if not self._reacquire(gray):
                    self.stop()
                    return None
            else:
                # 外推一两帧，避免“卡住不动”；速度按 0.8 衰减防止飘走
                vx, vy = self._vel
                self._box = [self._box[0] + vx, self._box[1] + vy,
                             self._box[2] + vx, self._box[3] + vy]
                self._vel = (vx * 0.8, vy * 0.8)

        x1, y1, x2, y2 = self._box
        inv = 1.0 / self.scale
        return [x1 * inv, y1 * inv, x2 * inv, y2 * inv]

    def _reacquire(self, gray: np.ndarray) -> bool:
        faces = self._detect(gray)
        if not faces:
            return False
        ref = self._box
        best = None
        best_score = -1.0
        for box in faces:
            score = _iou(ref, box)
            if score > best_score:
                best, best_score = box, score
        if best is None:
            return False
        if best_score >= 0.05 or not self.active:
            return self._grab_template(gray, best)
        return False

    def update(self, frame: np.ndarray) -> Optional[list]:
        """兼容旧调用：单帧更新（内部仍是 track）。"""
        gray = self._prep(frame)
        if gray is None:
            self.stop()
            return None
        return self.track(gray, frame)

    def stop(self) -> None:
        self._template = None
        self._box = None
        self._vel = (0.0, 0.0)
        self._miss = 0
        self._hits = 0


class TrackingWorker:
    """把跟踪从 UI 线程里挪出去的极简工作者（QThread 由 ``start`` 时才建）。

    不直接继承 QThread，是为了让本模块在没有 GUI 的环境（脚本、测试）里也能
    单独跑 ``FaceTracker``；``TrackingWorker`` 需要 Qt，``start`` 时才导入。
    """

    def __init__(self, scale: float = 0.5, idle_loop_interval: float = 0.4) -> None:
        self._tracker = FaceTracker(scale)
        self._idle_loop_interval = max(0.2, float(idle_loop_interval))
        self._last_idle_loop_mono = 0.0
        self._lock = threading.Lock()
        self._slot: Optional[Tuple[np.ndarray, int, float]] = None
        self._seed: Optional[Sequence[float]] = None
        self._wake = threading.Event()
        self._running = False
        self._thread = None
        self._signal = None

    # -- 供 UI 线程调用 -------------------------------------------------
    @property
    def active(self) -> bool:
        return self._tracker.active

    def push(self, frame: np.ndarray, seq: int, ts: float) -> None:
        if not self._running:
            return
        with self._lock:
            self._slot = (frame, int(seq), float(ts))
        self._wake.set()

    def reseed(self, bbox: Optional[Sequence[float]]) -> None:
        with self._lock:
            self._seed = list(bbox) if bbox else None

    def clear(self) -> None:
        with self._lock:
            self._slot = None
            self._seed = None
        self._tracker.stop()

    def stop(self) -> None:
        self._running = False
        self._wake.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.3)

    # -- 线程本体 -------------------------------------------------------
    def start(self, emit) -> None:
        """``emit(bbox|None, seq, ts)`` 会在工作线程里被调用。"""
        if self._running:
            return
        self._running = True
        self._emit = emit
        self._thread = threading.Thread(target=self._loop, name='face-tracker', daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while self._running:
            self._wake.wait(timeout=0.2)
            self._wake.clear()
            with self._lock:
                slot = self._slot
                seed = self._seed
                self._slot = None
                self._seed = None
            if not self._running:
                break
            if slot is None:
                continue
            # 非跟踪态且无新种子时不逐帧做灰度缩放：空房间最多每 idle_loop_interval 秒唤醒一次。
            # 有种子（reseed）或已在跟踪（active）时立即放行，不牺牲跟手性。
            if seed is None and not self._tracker.active:
                now_m = time.monotonic()
                if now_m - self._last_idle_loop_mono < self._idle_loop_interval:
                    continue
                self._last_idle_loop_mono = now_m
            frame, seq, ts = slot
            gray = self._tracker._prep(frame)
            if gray is None:
                continue
            if seed is not None:
                self._tracker._grab_template(gray, [float(v) * self._tracker.scale for v in seed[:4]])
            box = self._tracker.track(gray, frame)
            try:
                self._emit(box, seq, ts)
            except Exception:
                pass
