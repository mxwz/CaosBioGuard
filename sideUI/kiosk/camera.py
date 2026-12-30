"""跨平台摄像头采集层：USB/UVC、树莓派 CSI、通道色归一。

为什么单独一层：
- 同一套端侧代码要跑 Windows、Ubuntu/Debian、树莓派，USB 摄像头走 OpenCV，
  树莓派 CSI 排线摄像头必须走 picamera2，两条链路不能混在一个 ``VideoCapture`` 里；
- 不同摄像头给出的像素通道序不同（UVC 多数是 BGR，picamera2 的 ``RGB888`` 是 RGB，
  部分红外/灰度摄像头只有单通道），下游 InsightFace 只接受 BGR，必须在入口统一；
- 现场排障要能一眼看出“用的是哪个后端、什么通道、什么分辨率”。

配置（``[Camera]`` 段，缺省即可自动适配）::

    backend = auto     # auto | usb | csi | gstreamer
    index = 0          # USB 设备序号，或 /dev/videoN 里的 N
    width = 1280
    height = 720
    color = auto       # auto | bgr | rgb | gray
    fourcc = MJPG      # USB 高分辨率高帧率的常见选择；YUYV 更兼容但带宽高
    pipeline =         # backend=gstreamer 时的自定义管线
"""

from __future__ import annotations

import gc
import glob
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Optional, Tuple

import numpy as np

from platform_utils import IS_LINUX, IS_WINDOWS


@dataclass
class CameraInfo:
    """打开成功后的实际参数，用于状态栏与日志。"""

    backend: str = 'none'
    color: str = 'bgr'
    width: int = 0
    height: int = 0
    detail: str = ''

    def describe(self) -> str:
        size = f'{self.width}x{self.height}' if self.width and self.height else '?'
        text = f'{self.backend} · {self.color.upper()} · {size}'
        return f'{text} · {self.detail}' if self.detail else text


class BaseSource:
    """采集源接口：``read()`` 必须返回 BGR 的 ``uint8`` 数组或 ``None``。"""

    info = CameraInfo()

    def read(self) -> Optional[np.ndarray]:
        raise NotImplementedError

    def release(self) -> None:
        pass


def _to_bgr(frame: Optional[np.ndarray], source_color: str) -> Optional[np.ndarray]:
    """把任意采集结果归一成 BGR 三通道。"""
    if frame is None:
        return None
    if frame.ndim == 2:
        frame = np.stack([frame] * 3, axis=-1)
    elif frame.ndim == 3 and frame.shape[2] == 4:
        frame = frame[:, :, :3]
    elif frame.ndim == 3 and frame.shape[2] == 1:
        frame = np.repeat(frame, 3, axis=2)
    if frame.ndim != 3 or frame.shape[2] != 3:
        return None
    if source_color == 'rgb':
        frame = frame[:, :, ::-1]
    return np.ascontiguousarray(frame)


def _node_name(index: int) -> str:
    """Linux 下读 /sys 里的设备名，用来区分 USB 摄像头和树莓派 ISP 虚拟节点。"""
    if not IS_LINUX:
        return ''
    try:
        with open(f'/sys/class/video4linux/video{index}/name', encoding='utf-8') as fh:
            return fh.read().strip()
    except Exception:
        return ''


# 树莓派 libcamera 的 ISP 会注册一堆 video 节点：rp1-cfe-*（前端）、pispbe-*（后端 ISP）、
# rpi-hevc-dec（硬解）。它们打不开也出不了帧，自动探测必须认出来，否则会误判成“有摄像头”。
def _is_virtual_node(name: str) -> bool:
    lowered = name.lower()
    return any(tag in lowered for tag in (
        'pisp', 'unicam', 'rp1-cfe', 'rp1_cfe', 'cfe', 'codec', '-dec', '-enc'))


def _is_usb_node(name: str) -> bool:
    lowered = name.lower()
    return any(tag in lowered for tag in ('usb', 'uvc', 'webcam', 'camera'))


def _linux_candidates(preferred: int) -> list:
    """按“像真摄像头”的程度排序候选节点，preferred 放最前。

    有真实节点时完全不碰虚拟节点；只有全是虚拟节点时才退回全量（多半会失败，
    说明这台机器没接 USB 摄像头，应走 CSI）。
    """
    nodes = []
    for path in list_video_devices():
        try:
            index = int(os.path.basename(path).replace('video', ''))
        except ValueError:
            continue
        name = _node_name(index)
        if _is_virtual_node(name):
            continue
        nodes.append((0 if _is_usb_node(name) else 1, index))
    nodes.sort()
    ordered = [item[1] for item in nodes]
    if not ordered:
        ordered = real_video_devices()
    if preferred in ordered:
        ordered.remove(preferred)
        ordered.insert(0, preferred)
    return ordered


def real_video_devices() -> list:
    """只返回“像真摄像头”的节点序号（排除树莓派 ISP/解码器虚拟节点）。"""
    if not IS_LINUX:
        return []
    out = []
    for path in list_video_devices():
        try:
            index = int(os.path.basename(path).replace('video', ''))
        except ValueError:
            continue
        name = _node_name(index)
        if name and not _is_virtual_node(name):
            out.append(index)
    return out


class CVSource(BaseSource):
    """OpenCV 采集：USB/UVC 摄像头（Windows DirectShow、Linux V4L2）。

    ``index`` 给 -1 时自动探测：Linux 按 sysfs 名称排序后逐个试，读到帧才算成功，
    这样树莓派上即使插着 CSI 排线、系统又注册了一堆 ISP 虚拟节点，也不会选错。
    """

    def __init__(self, index: int, width: int, height: int, color: str = 'bgr',
                 fourcc: str = 'MJPG', backend_name: str = 'usb', scan: bool = False) -> None:
        import cv2

        self._cv2 = cv2
        self._cap = None
        self._color = color
        self._calibrated = color != 'auto'
        candidates = [index]
        if scan:
            extra = _linux_candidates(index) if IS_LINUX else [index] + [
                i for i in range(4) if i != index]
            # 最多试 6 个节点：每个最多等 1.6s，再多人也等不起
            candidates = (extra or [index])[:6]

        problems = []
        opened_index = index
        # Linux 只试 V4L2：CAP_ANY 会连带尝试 GStreamer/Obsensor，每个失败要等 3 秒
        attempts = ((cv2.CAP_V4L2,), (cv2.CAP_DSHOW,), (None,)) if IS_LINUX else (
            (cv2.CAP_DSHOW,), (None,)) if IS_WINDOWS else ((None,),)
        for candidate in candidates:
            for (cap_backend,) in attempts:
                try:
                    args = (candidate,) if cap_backend is None else (candidate, cap_backend)
                    cap = cv2.VideoCapture(*args)
                except Exception as exc:
                    problems.append(f'#{candidate}: {exc}')
                    continue
                if not cap.isOpened():
                    cap.release()
                    continue
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                if fourcc and hasattr(cv2, 'VideoWriter_fourcc'):
                    try:
                        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*fourcc[:4]))
                    except Exception:
                        pass
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
                # 真要读到一帧才算“这个节点能用”
                first = self._grab_first(cap)
                if first is None:
                    cap.release()
                    problems.append(f'#{candidate}: 打开成功但读不到帧')
                    continue
                self._cap = cap
                self._pending = first
                opened_index = candidate
                break
            if self._cap is not None:
                break
        if self._cap is None:
            detail = '；'.join(problems[:4])
            raise RuntimeError(f'无法打开摄像头 #{index}' + (f'（{detail}）' if detail else ''))

        real_w = int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        real_h = int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        name = _node_name(opened_index)
        detail = f'/dev/video{opened_index}' if IS_LINUX else f'index {opened_index}'
        if name:
            detail = f'{detail} · {name}'
        self.info = CameraInfo(
            backend=backend_name, color=self._color, width=real_w or width, height=real_h or height,
            detail=detail,
        )

    @staticmethod
    def _grab_first(cap, timeout: float = 1.6):
        """在一定时间内反复抓帧；V4L2 刚打开时前几帧常是空/黑。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            ok, frame = cap.read()
            if ok and frame is not None and getattr(frame, 'size', 0):
                return frame
            time.sleep(0.05)
        return None

    def _calibrate(self, frame) -> None:
        """color=auto：灰度摄像头只有单通道或三通道相同，自动认成 gray。"""
        if isinstance(frame, np.ndarray) and frame.ndim == 3 and frame.shape[2] == 3:
            probe = frame[::8, ::8]
            if np.array_equal(probe[:, :, 0], probe[:, :, 1]) and np.array_equal(
                    probe[:, :, 1], probe[:, :, 2]):
                self._color = 'gray'
        self._calibrated = True
        self.info.color = self._color

    def read(self) -> Optional[np.ndarray]:
        pending = getattr(self, '_pending', None)
        if pending is not None:
            self._pending = None
            ok, frame = True, pending
        else:
            ok, frame = self._cap.read()
        if not ok or frame is None:
            return None
        if not self._calibrated:
            self._calibrate(frame)
        return _to_bgr(frame, self._color)

    def release(self) -> None:
        try:
            self._cap.release()
        except Exception:
            pass


def _skin_fraction(frame: np.ndarray) -> float:
    """估计画面里“像肤色”的像素占比，用 YCrCb 的经典区间。

    只用来判断通道序：同样的像素按 BGR / RGB 两种解释解出来，哪个更像人脸肤色，
    哪个就是真实通道序。画面里没脸时会接近 0，此时靠“差异是否显著”避免误判。
    """
    try:
        import cv2
    except Exception:
        return 0.0
    if frame is None or frame.ndim != 3 or frame.shape[2] < 3:
        return 0.0
    small = np.ascontiguousarray(frame[::4, ::4, :3])
    if small.size == 0:
        return 0.0
    try:
        ycrcb = cv2.cvtColor(small, cv2.COLOR_BGR2YCrCb)
    except Exception:
        return 0.0
    y = ycrcb[:, :, 0].astype(np.int16)
    cr = ycrcb[:, :, 1].astype(np.int16)
    cb = ycrcb[:, :, 2].astype(np.int16)
    mask = (y > 40) & (cr >= 133) & (cr <= 180) & (cb >= 75) & (cb <= 130)
    return float(mask.mean())


# picamera2 的全局 CameraManager（Picamera2._cm）不是多线程安全的：
# 两个线程同时 new Picamera2() 会在 _cm.cameras[同一 index] 上互相覆盖，close 时
# 还会互相 del 对方的键。这里把 CSI 的打开/关闭串行化（只包初始化与释放，不包 read 循环）。
_CSI_OPEN_LOCK = threading.RLock()


def _dispose_picam(picam) -> None:
    """彻底释放 ``Picamera2``（含半初始化失败实例），绝不抛异常、绝不误删新实例。

    背景（树莓派实测根因）：
    - ``Picamera2.__init__`` 先 ``_cm.add(idx, self)`` 把自己塞进全局 ``_cm.cameras``
      并启动 ``listen`` 线程，随后 ``acquire`` 失败抛
      ``Camera __init__ sequence did not complete`` 时**不会移除自己、也不关 notifyme 管道**；
    - 官方 ``picam.close()`` 看到 ``self.is_open is False`` 会**直接 return**，跳过
      ``camera.release()`` / ``_cm.cleanup()`` / 关闭管道；
    - 后果是 ``_cm.cameras`` 永远非空 → ``listen`` 线程永不退出、半初始化对象被全局字典
      强引用，后续同槽位实例 ``close()`` 还会误删新实例的键或抛 ``KeyError``。

    因此这里除了 best-effort 调 ``stop()/close()``，还显式按**实例身份**清理 ``_cm.cameras``
    中属于本实例的残留项，并用实例属性置空保证重复调用绝不二次 close 同一个 fd。
    """
    if picam is None:
        return
    try:
        picam.stop()
    except Exception:
        pass
    try:
        picam.close()
    except Exception:
        pass

    # 半初始化（is_open=False）时 close() 提前返回，camera 若已 grab 仍可能未 release
    try:
        cam_obj = getattr(picam, 'camera', None)
        if cam_obj is not None:
            try:
                cam_obj.release()
            except Exception:
                pass
            try:
                picam.camera = None
            except Exception:
                pass
    except Exception:
        pass

    # 按身份清理全局注册表项：只有当前槽位里放的还是本实例才删，绝不误伤同 index 的新实例
    cm_mgr = getattr(picam, '_cm', None)
    idx = getattr(picam, 'camera_idx', None)
    stopped_listener = False
    if cm_mgr is not None and idx is not None:
        stop_thread = False
        try:
            lock = getattr(cm_mgr, '_lock', None)
            if lock is not None:
                with lock:
                    if getattr(cm_mgr, 'cameras', {}).get(idx) is picam:
                        del cm_mgr.cameras[idx]
                    if not getattr(cm_mgr, 'cameras', {}) and getattr(cm_mgr, 'running', False):
                        cm_mgr.running = False
                        stop_thread = True
            else:
                # 旧版/替身没有 _lock：退化为带身份复核的 cleanup
                if getattr(cm_mgr, 'cameras', {}).get(idx) is picam:
                    try:
                        cm_mgr.cleanup(idx)
                    except Exception:
                        pass
            if stop_thread:
                th = getattr(cm_mgr, 'thread', None)
                if (th is not None and th.is_alive()
                        and th is not threading.current_thread()):
                    try:
                        th.join(timeout=2.0)
                    except Exception:
                        pass
                stopped_listener = True
        except Exception:
            pass

    # 关闭 notifyme 管道：文件对象 close 幂等，整型 fd 用属性置空防二次 close 复用 fd
    nr = getattr(picam, 'notifymeread', None)
    if nr is not None:
        try:
            nr.close()
        except Exception:
            pass
        try:
            picam.notifymeread = None
        except Exception:
            pass
    else:
        raw_r = getattr(picam, 'notifyme_r', None)
        if raw_r is not None:
            try:
                os.close(int(raw_r))
            except Exception:
                pass
            try:
                picam.notifyme_r = None
            except Exception:
                pass
    nw = getattr(picam, 'notifyme_w', None)
    if nw is not None:
        try:
            os.close(int(nw))
        except Exception:
            pass
        try:
            picam.notifyme_w = None
        except Exception:
            pass
    # picamera2 的 listen() 退出时不调用 sel.close()：EpollSelector 被线程帧局部变量引用环
    # 挂着，纯引用计数收不掉，必须靠分代 GC 回收帧才释放 epoll fd。刚停掉 listen 线程时
    # 立刻做一次确定性回收，防止后台每次重试失败累积一个 eventpoll fd 最终耗尽句柄。
    if stopped_listener:
        try:
            gc.collect()
        except Exception:
            pass


def _cleanup_failed_picam_init(picam_cls, before_ids: set) -> None:
    """清理本次 ``Picamera2()`` 构造失败新塞进全局 ``_cm.cameras`` 的半初始化对象。"""
    cm_mgr = getattr(picam_cls, '_cm', None)
    if cm_mgr is None:
        return
    try:
        entries = list(getattr(cm_mgr, 'cameras', {}).items())
    except Exception:
        return
    for _idx, inst in entries:
        try:
            if id(inst) in before_ids:
                continue
            if getattr(inst, 'is_open', False):
                continue
            _dispose_picam(inst)
        except Exception:
            continue


class CSISource(BaseSource):
    """树莓派 CSI 摄像头：picamera2。

    通道色是最容易踩坑的地方：不同 picamera2 版本/传感器上，``BGR888`` 与
    ``RGB888`` 的实际字节序并不完全一致，写死一种就会出现“蓝脸”。这里在启动时
    用肤色占比自动判一次通道序，显式配置 ``color=bgr|rgb`` 时以配置为准。
    """

    def __init__(self, width: int, height: int, color: str = 'bgr') -> None:
        from picamera2 import Picamera2  # type: ignore  # 仅树莓派系统自带

        self._picam = None
        self._released = False
        with _CSI_OPEN_LOCK:
            cm_mgr = getattr(Picamera2, '_cm', None)
            try:
                before_ids = {id(v) for v in list(getattr(cm_mgr, 'cameras', {}).values())}
            except Exception:
                before_ids = set()
            try:
                self._picam = Picamera2()
            except Exception:
                # Picamera2.__init__ 内部失败不会清理自己注册进 _cm 的半初始化实例
                _cleanup_failed_picam_init(Picamera2, before_ids)
                raise
            try:
                fmt = 'BGR888'
                try:
                    config = self._picam.create_preview_configuration(
                        main={'size': (int(width), int(height)), 'format': fmt})
                    self._picam.configure(config)
                except Exception:
                    fmt = 'RGB888'
                    config = self._picam.create_preview_configuration(
                        main={'size': (int(width), int(height)), 'format': fmt})
                    self._picam.configure(config)
                self._picam.start()
                time.sleep(0.4)  # 首帧曝光需要稳定时间，否则第一帧全黑
                # picamera2 的格式名和内存字节序是反的：要 "BGR888" 实际拿到的是 RGB 字节，
                # 要 "RGB888" 才是 BGR 字节。默认按这个规律给，避免开机第一帧就“蓝脸”。
                self._default_color = 'rgb' if fmt == 'BGR888' else 'bgr'
                self._color = self._default_color
                self._auto = (color or 'auto').lower() not in ('bgr', 'rgb', 'gray')
                self._auto_locked = not self._auto
                self._auto_frames = 0
                auto_note = ''
                if self._auto:
                    self._color, auto_note = self._detect_color()
                else:
                    self._color = color.lower()
                self.info = CameraInfo(backend='csi', color=self._color, width=int(width),
                                       height=int(height),
                                       detail=f'picamera2 {fmt}{auto_note}')
            except Exception:
                _dispose_picam(self._picam)
                self._picam = None
                raise

    def _detect_color(self, probe=None) -> Tuple[str, str]:
        """用肤色占比判通道序；判不出来就先保持默认，之后每 10 帧再试。"""
        if probe is None:
            try:
                probe = self._picam.capture_array('main')
            except Exception:
                return self._color, ''
            self._pending_probe = probe
        if probe is None or getattr(probe, 'ndim', 0) != 3 or probe.shape[2] < 3:
            return self._color, ''
        as_bgr = _skin_fraction(probe)
        as_rgb = _skin_fraction(np.ascontiguousarray(probe[:, :, ::-1]))
        if max(as_bgr, as_rgb) < 0.04:
            return self._color, ' · 尚无肤色样本'
        # 两种解释差距不明显时不做切换，避免把木墙/米色背景误判成肤色
        if as_bgr >= max(0.04, as_rgb * 1.6):
            self._auto_locked = True
            return 'bgr', f' · 自动识色 BGR({as_bgr:.2f}/{as_rgb:.2f})'
        if as_rgb >= max(0.04, as_bgr * 1.6):
            self._auto_locked = True
            return 'rgb', f' · 自动识色 RGB({as_rgb:.2f}/{as_bgr:.2f})'
        return self._color, f' · 识色待定({as_bgr:.2f}/{as_rgb:.2f})'

    def _maybe_recheck_color(self, frame: np.ndarray) -> None:
        """摄像头刚打开时画面里可能没人：每隔 10 帧再判一次，直到有结论。"""
        if not self._auto or self._auto_locked:
            return
        self._auto_frames += 1
        if self._auto_frames % 10 != 0:
            return
        color, note = self._detect_color(np.array(frame, copy=False))
        if color != self._color:
            self._color = color
            self.info.color = color
            self.info.detail = (self.info.detail.split(' · 识色')[0]
                                + (note or '')).strip()
            print(f'[camera] 通道序自动纠正为 {color.upper()}（{note.strip(" ·")}）', flush=True)

    def read(self) -> Optional[np.ndarray]:
        pending = getattr(self, '_pending_probe', None)
        if pending is not None:
            self._pending_probe = None
            self._maybe_recheck_color(pending)
            return _to_bgr(pending, self._color)
        try:
            frame = self._picam.capture_array('main')
        except Exception:
            return None
        self._maybe_recheck_color(frame)
        return _to_bgr(frame, self._color)

    def release(self) -> None:
        if getattr(self, '_released', False):
            return
        self._released = True
        picam = self._picam
        self._picam = None
        if picam is not None:
            with _CSI_OPEN_LOCK:
                _dispose_picam(picam)


class GStreamerSource(BaseSource):
    """自定义 GStreamer 管线，给 USB 高帧率或网络摄像头用。"""

    def __init__(self, pipeline: str, width: int, height: int, color: str = 'bgr') -> None:
        import cv2

        self._cap = cv2.VideoCapture(pipeline, cv2.CAP_GSTREAMER)
        if not self._cap.isOpened():
            raise RuntimeError(f'GStreamer 管线打开失败：{pipeline}')
        self._color = color
        self.info = CameraInfo(backend='gstreamer', color=color, width=width, height=height,
                               detail=pipeline[:48])

    def read(self) -> Optional[np.ndarray]:
        ok, frame = self._cap.read()
        if not ok or frame is None:
            return None
        return _to_bgr(frame, self._color)

    def release(self) -> None:
        try:
            self._cap.release()
        except Exception:
            pass


def list_video_devices() -> list:
    """Linux 下的 V4L2 节点列表，便于日志定位到底接在哪个口。"""
    if not IS_LINUX:
        return []
    return sorted(glob.glob('/dev/video*'))


def _picamera2_available() -> bool:
    try:
        import picamera2  # noqa: F401
        return True
    except Exception:
        return False


def open_camera(backend: str = 'auto', index: int = 0, width: int = 1280, height: int = 720,
                color: str = 'auto', fourcc: str = 'MJPG',
                pipeline: str = '') -> BaseSource:
    """按配置打开摄像头，返回归一成 BGR 的采集源。

    ``backend=auto`` 的顺序：显式 CSI 环境（存在 picamera2 且没有 V4L2 节点）→ USB；
    USB 失败再退回 CSI。这样同一份配置在 Windows/UOS/Debian/树莓派都能用。
    """
    backend = (backend or 'auto').strip().lower()
    color = (color or 'auto').strip().lower()
    if color not in ('auto', 'bgr', 'rgb', 'gray'):
        color = 'auto'

    errors = []

    def _try_cv(tag: str = 'usb', scan: bool = True) -> Optional[BaseSource]:
        try:
            return CVSource(index, width, height, color=color, fourcc=fourcc, scan=scan)
        except Exception as exc:
            errors.append(f'{tag}: {exc}')
            return None

    def _try_csi() -> Optional[BaseSource]:
        try:
            return CSISource(width, height, color=color)
        except Exception as exc:
            errors.append(f'csi: {exc}')
            return None

    def _try_gst() -> Optional[BaseSource]:
        if not pipeline:
            return None
        use_color = 'bgr' if color == 'auto' else color
        try:
            return GStreamerSource(pipeline, width, height, color=use_color)
        except Exception as exc:
            errors.append(f'gstreamer: {exc}')
            return None

    source: Optional[BaseSource] = None
    if backend == 'csi':
        source = _try_csi()
    elif backend == 'usb':
        # 显式给了 index 就优先它，扫不到再用别的节点，避免插拔后编号漂移
        source = _try_cv(scan=True)
    elif backend == 'gstreamer':
        source = _try_gst()
    else:  # auto
        # 树莓派常见形态：只接 CSI（system 里一堆 ISP 虚拟节点，没有真 V4L2 摄像头）。
        # 这种机器先走 picamera2，能省掉几十秒的无效 V4L2 扫描。
        has_real_v4l = bool(real_video_devices())
        csi_tried = False
        if _picamera2_available() and not has_real_v4l:
            csi_tried = True
            source = _try_csi()
        if source is None:
            source = _try_cv(scan=True)
        # 本轮已经试过 CSI 就不要紧接着再开一次 Picamera2（失败两次纯属叠加延迟与风险）；
        # 若先走的是 USB，USB 失败后再补一次 CSI 兜底。
        if source is None and not csi_tried:
            source = _try_csi()
        if source is None:
            source = _try_gst()

    if source is None:
        raise RuntimeError('摄像头不可用' + (f'（{"; ".join(errors)}）' if errors else ''))
    return source


def probe_cameras(max_index: int = 4, skip: tuple = (), skip_backends: tuple = ()) -> list:
    """快速探测可用设备，供部署脚本/诊断页使用；不抛异常。

    Linux 只遍历真实节点（树莓派 ISP/解码器虚拟节点会被排除），
    一个都没有时再单独试 CSI，返回 ``('csi', ...)``。

    ``skip`` 用于跳过正在被别的采集线程占用的 USB 序号：远程预览/后台探测
    不能去抢识别正在用的那台设备。``skip`` 只对 USB 整数序号生效，因此占用中的
    CSI 必须额外通过 ``skip_backends=('csi',)`` 声明跳过，否则无空闲 USB 时
    下方 CSI 兜底分支会去二次打开识别正在独占的 CSI 传感器。
    """
    backends_to_skip = {str(b or '').strip().lower() for b in (skip_backends or ())}
    found = []
    if 'usb' not in backends_to_skip:
        if IS_LINUX:
            candidates = _linux_candidates(-1)[:max(1, max_index * 4)]
        else:
            candidates = list(range(max_index))
        for index in candidates:
            if index in skip:
                continue
            try:
                src = CVSource(index, 1280, 720, color='auto')
            except Exception:
                continue
            info = src.info.describe()
            src.release()
            found.append((index, info))
            if len(found) >= max_index:
                break
    if (not found and IS_LINUX and 'csi' not in backends_to_skip
            and _picamera2_available()):
        try:
            src = CSISource(1280, 720, color='auto')
        except Exception:
            return found
        info = src.info.describe()
        src.release()
        found.append(('csi', info))
    return found


def environment_hint() -> str:
    """一句话说明当前机器适合哪种摄像头接法。"""
    if IS_WINDOWS:
        return 'Windows：USB/UVC 摄像头（DirectShow）'
    real = real_video_devices()
    if real:
        names = [f'/dev/video{i}({_node_name(i) or "camera"})' for i in real[:3]]
        return 'Linux：USB/UVC ' + '、'.join(names) + ('…' if len(real) > 3 else '')
    if _picamera2_available():
        return '树莓派：CSI 摄像头（picamera2），USB 摄像头同样支持'
    nodes = list_video_devices()
    if nodes:
        return f'Linux：{len(nodes)} 个 V4L2 节点均为系统虚拟节点，需接 USB/CSI 摄像头'
    if IS_LINUX:
        return 'Linux：未检测到摄像头节点'
    return '当前平台摄像头支持有限，建议 USB/UVC'
