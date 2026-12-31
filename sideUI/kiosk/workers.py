"""边缘端线程模型：采集、推理、通用任务池。

关键约束：
- **推理绝不跑在 Qt 主线程**；UI 只负责贴图与画 HUD。
- 推理队列长度为 1，新帧覆盖旧帧（drop-frame），保证低延迟而不是排队积压。
- 采集、推理各自独立线程；关窗时统一 stop + wait。
"""

from __future__ import annotations

import math
import os
import queue
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

import cv2
import numpy as np
from PySide6.QtCore import QObject, QRunnable, QThread, QThreadPool, Signal, Slot

from biometrics import FaceLivenessDetector, FacePadGate, LivenessPolicy, framing_hint
from biometrics.base import cosine_similarity

from .data import KioskConfig, SubjectRepository


def apply_cv_thread_limit(config: Any = None) -> int:
    """限制 OpenCV 内部并行线程数（默认 1），避免 TBB 工作线程在帧处理后自旋空转。

    树莓派 gdb 实测：未限制时 `libtbb.so.12` 的 work-stealing 线程在每次 resize/cvtColor/
    YuNet DNN 后自旋等待，空闲合计白吃约 20% CPU。边缘视频预处理尺寸固定且小，单线程
    反而延迟更低。`[Kiosk] cv_threads` 或 `CAOS_CV_THREADS` 可配，0 表示保持 OpenCV 默认。
    """
    raw = os.environ.get('CAOS_CV_THREADS')
    if raw is None or str(raw).strip() == '':
        raw = config.get('Kiosk', 'cv_threads', '1') if config is not None else '1'
    try:
        n = int(float(raw))
    except Exception:
        n = 1
    if n < 0:
        n = 0
    if n > 0:
        try:
            cv2.setNumThreads(n)
        except Exception:
            pass
    try:
        return int(cv2.getNumThreads())
    except Exception:
        return n


@dataclass
class FaceResult:
    bbox: Optional[Sequence[float]] = None
    name: str = ''
    score: float = 0.0
    liveness: float = 0.0
    passed: bool = False
    reason: str = ''
    faces: int = 0
    crop: Optional[np.ndarray] = None
    embedding: Optional[np.ndarray] = None
    latency_ms: float = 0.0
    seq: int = -1
    ts: float = field(default_factory=time.time)
    # 识别模态：InsightFace 固定 face；X2000 可能是 face / palmprint
    modality: str = 'face'


class CameraWorker(QThread):
    frameReady = Signal(object)
    statusChanged = Signal(str, bool)

    def __init__(self, index: int = 0, width: int = 1280, height: int = 720,
                 config: Any = None, parent=None, backend: str = ''):
        super().__init__(parent)
        self.config = config
        self.index = int(index)
        self.width = width
        self.height = height
        self.backend = (backend or '').strip()  # 非空 = 本次运行临时指定，优先于配置
        self._running = False
        self.info = None
        self.detected = None  # 系统层面是否看到摄像头节点；None=未知

    def _options(self) -> Dict[str, Any]:
        """[Camera] 段优先，缺省时沿用旧的 [Kiosk] camera_index。"""
        opts = {
            'backend': 'auto', 'index': self.index, 'width': self.width,
            'height': self.height, 'color': 'auto', 'fourcc': 'MJPG', 'pipeline': '',
        }
        cfg = self.config
        if cfg is None:
            return opts
        opts['backend'] = cfg.get('Camera', 'backend', 'auto').strip() or 'auto'
        opts['index'] = cfg.get_int('Camera', 'index', self.index)
        opts['width'] = cfg.get_int('Camera', 'width', self.width)
        opts['height'] = cfg.get_int('Camera', 'height', self.height)
        opts['color'] = cfg.get('Camera', 'color', 'auto').strip() or 'auto'
        opts['fourcc'] = cfg.get('Camera', 'fourcc', 'MJPG').strip() or 'MJPG'
        opts['pipeline'] = cfg.get('Camera', 'pipeline', '').strip()
        if self.backend:
            # 演示页“仅本次运行”的临时切换：backend/index 都以此为准，不动配置文件
            opts['backend'] = self.backend
            opts['index'] = self.index
        return opts

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        from .camera import open_camera

        self._running = True
        apply_cv_thread_limit(self.config)
        try:
            from .camera import IS_LINUX, real_video_devices
            self.detected = bool(real_video_devices()) if IS_LINUX else None
            if IS_LINUX and not self.detected:
                from .camera import _picamera2_available
                self.detected = bool(_picamera2_available())
        except Exception:
            self.detected = None
        source = None
        try:
            opts = self._options()
            source = open_camera(**opts)
            self.info = source.info
            fails = 0
            # 把实际后端/通道/分辨率/设备节点一起报出来，现场排障不用再猜接的是哪个口
            self.statusChanged.emit(f'摄像头已连接 · {source.info.describe()}', True)
            while self._running:
                frame = source.read()
                if frame is None:
                    fails += 1
                    if fails > 30:
                        self.statusChanged.emit('视频流中断', False)
                        break
                    self.msleep(20)
                    continue
                fails = 0
                self.frameReady.emit(frame)
        except Exception as exc:
            self.statusChanged.emit(f'摄像头不可用: {exc}', False)
        finally:
            if source is not None:
                source.release()
            self.statusChanged.emit('视频流已停止', False)


class DemoStreamWorker(QThread):
    """无摄像头/无模型时的演示流，保证 UI 与交互可完整验收。"""

    frameReady = Signal(object)
    statusChanged = Signal(str, bool)

    def __init__(self, width: int = 1280, height: int = 720, parent=None):
        super().__init__(parent)
        self.width = width
        self.height = height
        self._running = False

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        self._running = True
        self.statusChanged.emit('演示视频流（未连接摄像头）', True)
        t0 = time.time()
        rng = np.random.default_rng(11)
        noise = rng.normal(0, 2.2, (self.height, self.width, 1)).astype(np.float32)
        while self._running:
            t = time.time() - t0
            img = np.zeros((self.height, self.width, 3), np.uint8)
            # 演播室背景：上暗下亮的渐变 + 地面反光
            top = np.array([10, 12, 18], np.float32)
            bottom = np.array([28, 34, 44], np.float32)
            ramp = np.linspace(0, 1, self.height, dtype=np.float32)[:, None, None]
            img[:] = (top[None, None, :] * (1 - ramp) + bottom[None, None, :] * ramp).astype(np.uint8)
            cv2.rectangle(img, (0, int(self.height * 0.74)), (self.width, self.height),
                          (16, 20, 26), -1)
            cx = int(self.width * (0.5 + 0.035 * math.sin(t * 0.7)))
            body_top = int(self.height * 0.30)
            # 身体
            cv2.ellipse(img, (cx, int(self.height * 0.62)), (int(self.width * 0.10), int(self.height * 0.26)),
                        0, 0, 360, (52, 58, 70), -1)
            # 头
            cv2.circle(img, (cx, body_top), int(self.height * 0.085), (78, 84, 96), -1)
            # 肩线高光
            cv2.ellipse(img, (cx, int(self.height * 0.46)), (int(self.width * 0.105), 22),
                        0, 200, 340, (90, 100, 116), 3)
            # 屏幕扫描光
            y = int((t * 70) % self.height)
            cv2.line(img, (0, y), (self.width, y), (40, 90, 110), 2)
            img = np.clip(img.astype(np.float32) + noise, 0, 255).astype(np.uint8)
            self.frameReady.emit(img)
            self.msleep(33)
        self.statusChanged.emit('演示流已停止', False)


class InferenceWorker(QThread):
    """人脸检测 + 活体 + 1:N 识别，全程后台线程。"""

    resultReady = Signal(object)
    statusChanged = Signal(str, bool)

    def __init__(self, repo: SubjectRepository, config: KioskConfig, parent=None):
        super().__init__(parent)
        self.repo = repo
        self.config = config
        self._queue: 'queue.Queue[np.ndarray]' = queue.Queue(maxsize=1)
        self._running = False
        self._model = None
        self._model_error = ''
        self._gate = self._build_gate()
        self._names: list = []
        self._matrix: Optional[np.ndarray] = None
        self._last_person_ts = time.time()
        # 工作线程自身的推理节流状态（与投递端 submit 的节流独立，保证慢推理不背靠背跑满 CPU）
        self._wake_event = threading.Event()
        self._last_infer_start_mono = 0.0
        self._last_infer_end_mono = 0.0
        self._last_infer_duration = 0.0
        # 浅待机实例级限频（0.0 表示未在待机；绝不写入 Kiosk.idle_fps/infer_fps 配置）
        self._standby_fps = 0.0
        # 浅待机仅做“人脸框存在性巡检”（只唤醒屏保，绝不比对身份/跑活体/开门）
        self._standby_presence_only = False
        self._standby_lock = threading.Lock()
        self._last_sb_submit_ts = 0.0
        self._last_repo_check_mono = 0.0
        self._seen_faces_version = getattr(repo, '_faces_version', 0)
        self._refresh()

    def set_standby_pacing(self, active: bool, fps: float = 2.0) -> None:
        """浅待机低频巡检覆盖：active=True 时投递端与工作端同时按 ``fps`` 慢跑。"""
        try:
            target = max(0.2, min(float(fps or 2.0), 30.0))
        except Exception:
            target = 2.0
        with self._standby_lock:
            self._standby_fps = target if active else 0.0
            self._standby_presence_only = bool(active)

    def _build_gate(self) -> FacePadGate:
        mode = self.config.get('Kiosk', 'liveness_mode', 'strict')
        # 仓库自带 iic/model.onnx（FLRGB）时直接启用模型；缺失才降级为启发式
        # 强证据否决，并在状态栏/审计里标注，不静默。
        pad_model = None
        try:
            from biometrics.pad_iic import load_default_pad_model
            pad_model = load_default_pad_model()
        except Exception as exc:
            print(f'[kiosk] 活体模型加载失败：{exc}')
        has_model = pad_model is not None
        if has_model:
            print(f'[kiosk] 活体模型已加载：{getattr(pad_model, "model_path", "?")} mode={mode}')
        if not has_model and mode != 'off':
            mode = 'degraded'
        policy = LivenessPolicy(mode=mode,
                                passive_threshold=self.config.get_float('Kiosk', 'liveness_threshold', 0.60),
                                heuristic_threshold=self.config.get_float(
                                    'Kiosk', 'liveness_heuristic_threshold', 0.40),
                                # 有模型时单帧置信度已经足够（实测真人 0.99）；再要求连续 2 帧
                                # 且人脸框抖动 <18%，人正常呼吸/微动就会一直重置，永远过不去。
                                consecutive=1 if has_model else 2,
                                bbox_jitter_max=0.50 if has_model else 0.18,
                                ema_alpha=0.55)
        return FacePadGate(FaceLivenessDetector(pad_model, policy), policy)

    def _dump_live_fail(self, frame: np.ndarray, bbox: Sequence[float]) -> None:
        """把失败帧和模型实际看到的裁剪块落盘，便于离线校准阈值。"""
        try:
            import cv2

            live_dir = Path(__file__).resolve().parents[2] / 'dd' / 'live'
            live_dir.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(live_dir / 'last_fail.jpg'), frame)
            model = getattr(self._gate.detector, 'model', None)
            crop = model._crop(frame, bbox) if model is not None and hasattr(model, '_crop') else None
            if crop is not None:
                crop = cv2.resize(crop, (224, 224), interpolation=cv2.INTER_NEAREST)
                cv2.imwrite(str(live_dir / 'last_fail_crop.jpg'), crop)
        except Exception as exc:
            print(f'[liveness] 保存失败帧失败：{exc}')

    def _refresh(self) -> None:
        self._names, self._matrix = self.repo.gallery()

    def refresh_gallery(self) -> None:
        self._refresh()

    def submit(self, frame: np.ndarray, seq: int = -1, ts: float = 0.0) -> None:
        """投递一帧；``seq``/``ts`` 原样带回结果，便于判断结果有多旧。"""
        with self._standby_lock:
            sb_fps = self._standby_fps
        if sb_fps > 0:
            now_ts = time.time()
            if now_ts - self._last_sb_submit_ts < (1.0 / sb_fps):
                return
            self._last_sb_submit_ts = now_ts
        job = (frame, int(seq), float(ts) or time.time())
        # 识别帧率上限：0 表示每帧都跑（默认）。调低可明显降低 CPU，
        # 但会牺牲响应速度；配置在管理台「参数 → 识别帧率」热生效。
        fps = self.config.get_float('Kiosk', 'infer_fps', 0.0)
        # 无人时降频：画面里连续 10 秒没有合格人脸，就按 idle_fps 慢跑，
        # 有人靠近会被下一帧检出并立即恢复，避免“没人也满载推理”。
        idle_fps = self.config.get_float('Kiosk', 'idle_fps', 1.0)
        if idle_fps > 0 and time.time() - self._last_person_ts > 10.0:
            fps = min(fps, idle_fps) if fps > 0 else idle_fps
        if fps > 0:
            gap = 1.0 / fps
            if job[2] - getattr(self, '_last_infer_ts', 0.0) < gap:
                return
            self._last_infer_ts = job[2]
        try:
            self._queue.put_nowait(job)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(job)
            except queue.Full:
                pass

    def stop(self) -> None:
        self._running = False
        self._wake_event.set()  # 立即打断推理间隔休眠，避免关窗卡顿
        # 队列只有 1 格：满时 put 会永久阻塞（退出卡死就是这么来的），必须 put_nowait
        sentinel = (np.zeros((2, 2, 3), np.uint8), -1, 0.0)
        try:
            self._queue.put_nowait(sentinel)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(sentinel)
            except queue.Full:
                pass

    def _infer_det_size(self) -> tuple:
        """视频流检测分辨率：默认 416（相比 640 检测算力省约 57%），0/640 回退标准 640。

        _process 本来就丢弃短边 < 画面短边 12% 的小脸（720p 下 <86px），
        用面向 20px 证件照的 640 检测网格去算全部被丢弃的小脸纯属浪费 CPU。
        """
        try:
            raw = self.config.get('Kiosk', 'infer_det_size', 416)
            if raw is None or raw == '':
                raw = 416
            size = int(float(raw))
        except Exception:
            size = 416
        if size <= 0:
            size = 640
        size = max(128, min(size, 1024))
        return (size, size)

    def _load_model(self) -> None:
        if self._model is not None:
            return
        try:
            from biometrics.engines.face import FaceEngine
            det_size = self._infer_det_size()
            self._model = FaceEngine(det_size=det_size).get_face_app()
            self.statusChanged.emit('人脸识别引擎已加载', True)
        except Exception as exc:
            self._model_error = str(exc)
            self.statusChanged.emit(f'人脸引擎不可用：{exc}', False)

    def _recognize(self, emb: np.ndarray) -> tuple:
        if self._matrix is None or not len(self._names):
            return '', 0.0, 1.0
        sims = self._matrix @ emb / (np.linalg.norm(self._matrix, axis=1) * np.linalg.norm(emb) + 1e-9)
        best = int(np.argmax(sims))
        score = float(sims[best])
        second = float(np.sort(sims)[-2]) if len(sims) > 1 else 0.0
        return self._names[best], score, score - second

    def _pacing_delay(self) -> float:
        """计算本次推理前需要额外休眠的秒数。

        为什么必须在工作线程里做：submit() 只能限制投递频率，而队列长度是 1，
        当单帧推理耗时接近或超过投递周期时，工作线程一取完队列就立刻算下一帧，
        永远 100% 占空比，infer_fps/idle_fps 形同虚设（Pi 实测空闲桌面 CPU ~192%）。
        这里同时保证：
        1) 两次推理起点间隔不小于 1/fps（不超限）；
        2) 空闲时两次推理之间保留真实休息窗口（慢帧也不会背靠背空转）。
        """
        now_mono = time.monotonic()
        if self._last_infer_start_mono <= 0.0:
            return 0.0
        with self._standby_lock:
            sb_fps = self._standby_fps
        if sb_fps > 0:
            target_period = 1.0 / sb_fps
            by_period = (self._last_infer_start_mono + target_period) - now_mono
            min_rest = max(0.05, self._last_infer_duration * 0.5)
            by_rest = (self._last_infer_end_mono + min_rest) - now_mono
            return max(by_period, by_rest, 0.0)
        try:
            idle_after = max(0.0, float(self.config.get_float('Kiosk', 'idle_after_sec', 10.0)))
        except Exception:
            idle_after = 10.0
        is_idle = (time.time() - self._last_person_ts) > idle_after
        infer_fps = self.config.get_float('Kiosk', 'infer_fps', 0.0)
        idle_fps = self.config.get_float('Kiosk', 'idle_fps', 1.0)
        if is_idle and idle_fps > 0:
            target_period = 1.0 / float(idle_fps)
            by_period = (self._last_infer_start_mono + target_period) - now_mono
            try:
                ratio = max(0.0, min(float(self.config.get_float('Kiosk', 'idle_rest_ratio', 0.5)), 4.0))
            except Exception:
                ratio = 0.5
            min_rest = max(0.02, min(target_period, self._last_infer_duration * ratio))
            by_rest = (self._last_infer_end_mono + min_rest) - now_mono
            return max(by_period, by_rest, 0.0)
        if not is_idle and infer_fps > 0:
            target_period = 1.0 / float(infer_fps)
            return max(0.0, (self._last_infer_start_mono + target_period) - now_mono)
        return 0.0

    def run(self) -> None:
        self._running = True
        self._wake_event.clear()
        apply_cv_thread_limit(self.config)
        self._load_model()
        while self._running:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if not self._running:
                break
            if isinstance(item, tuple) and len(item) >= 3:
                frame, seq, job_ts = item[0], item[1], item[2]
            elif isinstance(item, tuple):
                frame, seq, job_ts = item[0], item[1], 0.0
            else:
                frame, seq, job_ts = item, -1, 0.0
            if frame is None or frame.size == 0 or frame.shape[0] < 4:
                continue
            # 低频（1 秒节流）感知 Web 端删特征/改设备范围/拉黑带来的人脸库变更，不每帧查库
            try:
                now_m = time.monotonic()
                if now_m - self._last_repo_check_mono >= 0.5:
                    self._last_repo_check_mono = now_m
                    if callable(getattr(self.repo, 'maybe_reload_faces', None)):
                        self.repo.maybe_reload_faces(max_age=1.2)
                rv = getattr(self.repo, '_faces_version', self._seen_faces_version)
                if rv != self._seen_faces_version:
                    self._seen_faces_version = rv
                    self._refresh()
            except Exception:
                pass
            pace = self._pacing_delay()
            if pace > 0:
                self._wake_event.wait(pace)
                if not self._running:
                    break
            self._last_infer_start_mono = time.monotonic()
            t0 = time.perf_counter()
            try:
                res = self._process(frame)
            except Exception as exc:
                res = FaceResult(reason=f'推理异常: {exc}')
                traceback.print_exc()
            finally:
                self._last_infer_end_mono = time.monotonic()
                self._last_infer_duration = max(
                    0.0, self._last_infer_end_mono - self._last_infer_start_mono)
            res.seq = int(seq)
            if getattr(res, 'faces', 0):
                self._last_person_ts = time.time()
            if job_ts:
                res.ts = float(job_ts)
            res.latency_ms = (time.perf_counter() - t0) * 1000
            self.resultReady.emit(res)

    def _process(self, frame: np.ndarray) -> FaceResult:
        if self._model is None:
            return FaceResult(reason='人脸引擎未加载')
        # 浅待机唤醒只消费 result.faces > 0（屏保期间绝不打卡/开门，见 terminal.shell._on_result）。
        # 跳过 ArcFace 512 维特征提取与 PAD 活体模型，并降低 SCRFD 检测输入尺寸，
        # 把浅待机单帧约 250–500ms 的开销压到约 90ms，避免屏保下 CPU 长期 50%+。
        if getattr(self, '_standby_presence_only', False):
            return self._process_presence(frame)
        return self._process_full(frame)

    def _process_presence(self, frame: np.ndarray) -> FaceResult:
        det = (getattr(self._model, 'det_model', None)
               or (getattr(self._model, 'models', {}) or {}).get('detection'))
        if det is None or not hasattr(det, 'detect'):
            return self._process_full(frame)
        try:
            size = int(self.config.get_int('Kiosk', 'standby_det_size', 256) or 256)
        except Exception:
            size = 256
        size = max(160, min(640, size))
        bboxes, _kpss = det.detect(frame, input_size=(size, size))
        if bboxes is None or len(bboxes) == 0:
            return FaceResult(faces=0, passed=False, reason='')
        height, width = frame.shape[:2]
        short = float(min(height, width)) or 1.0
        valid_boxes = []
        for raw_b in bboxes:
            bx1, by1, bx2, by2 = [float(v) for v in raw_b[:4]]
            fw, fh = max(1.0, bx2 - bx1), max(1.0, by2 - by1)
            if min(fw, fh) < short * 0.12:
                continue
            if fw / fh < 0.55 or fw / fh > 1.9:
                continue
            valid_boxes.append((bx1, by1, bx2, by2, fw * fh))
        if not valid_boxes:
            return FaceResult(faces=0, passed=False, reason='')
        best = max(valid_boxes, key=lambda b: b[4])
        # 硬约束：浅待机巡检输出永不携带身份、embedding 或 passed=True，杜绝误解锁路径
        return FaceResult(bbox=list(best[:4]), faces=len(valid_boxes),
                          passed=False, liveness=0.0, name='', reason='')

    def _process_full(self, frame: np.ndarray) -> FaceResult:
        faces = self._model.get(frame)
        if not faces:
            return FaceResult(faces=0)
        # 背景杂物（海报、显示器、挂钩）常被检成小脸；只保留“够大、够像正脸”的框，
        # 取面积最大的一个。阈值按画面短边比例算，和分辨率无关。
        height, width = frame.shape[:2]
        short = float(min(height, width)) or 1.0
        valid = []
        for face in faces:
            bx1, by1, bx2, by2 = [float(v) for v in face.bbox[:4]]
            fw, fh = max(1.0, bx2 - bx1), max(1.0, by2 - by1)
            if min(fw, fh) < short * 0.12:
                continue
            if fw / fh < 0.55 or fw / fh > 1.9:
                continue
            valid.append(face)
        if not valid:
            return FaceResult(faces=0)
        face = max(valid, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
        bbox = [float(v) for v in face.bbox]
        emb = np.asarray(face.embedding, dtype=np.float32)
        emb = emb / (np.linalg.norm(emb) + 1e-9)
        crop = None
        try:
            x1, y1, x2, y2 = [int(v) for v in bbox]
            x1, y1 = max(0, x1), max(0, y1)
            crop = frame[y1:y2, x1:x2].copy()
        except Exception:
            pass

        name, score, margin = self._recognize(emb)
        threshold = self.config.get_float('Kiosk', 'threshold', 0.40)
        matched = bool(name) and score >= threshold and margin >= 0.04

        # 人脸被取景框裁掉时，PAD 模型只看得到半张脸，会把真人误判成假体。
        # 这种情况直接提示调整站位，比报“活体验证未通过”更准确。
        hint = framing_hint(bbox, frame.shape)
        if matched and hint:
            now = time.time()
            if now - getattr(self, '_last_frame_log', 0.0) > 2.0:
                self._last_frame_log = now
                print(f'[liveness] 取景不合格：{hint} bbox={[round(v) for v in bbox]}')
            return FaceResult(bbox=bbox, name=name, score=score, liveness=0.0,
                              passed=False, reason=hint, faces=len(faces),
                              crop=crop, embedding=emb)

        live = self._gate.check(frame, bbox, getattr(face, 'kps', None))
        passed = matched and live.passed
        # 先报“身份”结论，再报活体：没录入的人脸本来就会失败，报“活体失败”会误导现场
        reason = ''
        if not matched:
            reason = '未注册人员' if score < threshold else '相似度差距过小'
        elif not live.passed:
            reason = '活体校验未通过'
            now = time.time()
            if now - getattr(self, '_last_live_log', 0.0) > 2.0:
                self._last_live_log = now
                print(f'[liveness] 未通过 score={live.score:.3f} mode={live.mode} '
                      f'bbox={[round(v) for v in bbox]} reasons={live.reasons}')
                self._dump_live_fail(frame, bbox)
        return FaceResult(bbox=bbox, name=name if matched else '', score=score,
                          liveness=live.score, passed=passed, reason=reason,
                          faces=len(faces), crop=crop, embedding=emb)


class TaskSignals(QObject):
    finished = Signal(object)
    failed = Signal(str)


class TaskRunner(QRunnable):
    """把注册/删除/同步等阻塞操作丢进 QThreadPool，避免卡 UI。"""

    def __init__(self, fn: Callable[[], Any]):
        super().__init__()
        self.fn = fn
        self.signals = TaskSignals()
        self.setAutoDelete(False)

    @Slot()
    def run(self) -> None:
        try:
            result = self.fn()
            self.signals.finished.emit(result)
        except Exception as exc:
            self.signals.failed.emit(str(exc))


_ACTIVE_TASKS = set()


def run_task(pool: QThreadPool, fn: Callable[[], Any],
             on_done: Optional[Callable[[Any], None]] = None,
             on_error: Optional[Callable[[str], None]] = None,
             priority: Optional[int] = None) -> None:
    runner = TaskRunner(fn)
    _ACTIVE_TASKS.add(runner)
    if on_done:
        runner.signals.finished.connect(on_done)
    if on_error:
        runner.signals.failed.connect(on_error)
    runner.signals.finished.connect(lambda *_: _ACTIVE_TASKS.discard(runner))
    runner.signals.failed.connect(lambda *_: _ACTIVE_TASKS.discard(runner))
    if priority is None:
        pool.start(runner)
    else:
        try:
            pool.start(runner, int(priority))
        except Exception:
            pool.start(runner)
