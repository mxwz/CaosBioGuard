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

import glob
import os
import time
from dataclasses import dataclass, field
from typing import Optional, Tuple

import numpy as np

from platform_utils import IS_LINUX, IS_WINDOWS, default_camera_backend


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


# 树莓派 libcamera 的 ISP 会注册一堆 video 节点（pispbe/unicam/rp1-cfe），
# 它们打不开也出不了帧，自动探测时必须排到最后，否则会误判成“有摄像头”。
def _is_virtual_node(name: str) -> bool:
    lowered = name.lower()
    return any(tag in lowered for tag in ('pisp', 'unicam', 'rp1-cfe', 'rp1_cci', 'codec'))


def _is_usb_node(name: str) -> bool:
    lowered = name.lower()
    return any(tag in lowered for tag in ('usb', 'uvc', 'webcam', 'camera'))


def _linux_candidates(preferred: int) -> list:
    """按“像真摄像头”的程度排序候选节点，preferred 放最前。"""
    nodes = []
    for path in list_video_devices():
        try:
            index = int(os.path.basename(path).replace('video', ''))
        except ValueError:
            continue
        name = _node_name(index)
        if _is_virtual_node(name):
            rank = 2
        elif _is_usb_node(name):
            rank = 0
        else:
            rank = 1
        nodes.append((rank, index, name))
    nodes.sort(key=lambda item: (item[0], item[1]))
    ordered = [item[1] for item in nodes]
    if preferred in ordered:
        ordered.remove(preferred)
        ordered.insert(0, preferred)
    return ordered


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

        backend = default_camera_backend()
        problems = []
        opened_index = index
        for candidate in candidates:
            for cap_backend in (backend, None):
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


class CSISource(BaseSource):
    """树莓派 CSI 摄像头：picamera2 → RGB888 → BGR。"""

    def __init__(self, width: int, height: int, color: str = 'rgb') -> None:
        from picamera2 import Picamera2  # type: ignore  # 仅树莓派系统自带

        self._picam = Picamera2()
        config = self._picam.create_preview_configuration(
            main={'size': (int(width), int(height)), 'format': 'RGB888'})
        self._picam.configure(config)
        self._picam.start()
        time.sleep(0.4)  # 首帧曝光需要稳定时间，否则第一帧全黑
        self._color = color
        self.info = CameraInfo(backend='csi', color=color, width=int(width), height=int(height),
                               detail='picamera2')

    def read(self) -> Optional[np.ndarray]:
        try:
            frame = self._picam.capture_array('main')
        except Exception:
            return None
        return _to_bgr(frame, self._color)

    def release(self) -> None:
        try:
            self._picam.stop()
            self._picam.close()
        except Exception:
            pass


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
        use_color = 'rgb' if color == 'auto' else color
        try:
            return CSISource(width, height, color=use_color)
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
        if _picamera2_available() and not list_video_devices():
            source = _try_csi()
        if source is None:
            source = _try_cv(scan=True)
        if source is None:
            source = _try_csi()
        if source is None:
            source = _try_gst()

    if source is None:
        raise RuntimeError('摄像头不可用' + (f'（{"; ".join(errors)}）' if errors else ''))
    return source


def probe_cameras(max_index: int = 4) -> list:
    """快速探测可用设备，供部署脚本/诊断页使用；不抛异常。

    Linux 上按 sysfs 名称遍历真实节点（树莓派 ISP 虚拟节点会被排到最后并自然失败），
    Windows 上按 0..max_index-1 顺序试。
    """
    found = []
    if IS_LINUX:
        candidates = _linux_candidates(-1)[:max(1, max_index * 4)]
    else:
        candidates = list(range(max_index))
    for index in candidates:
        try:
            src = CVSource(index, 1280, 720, color='auto')
        except Exception:
            continue
        info = src.info.describe()
        src.release()
        found.append((index, info))
        if len(found) >= max_index:
            break
    return found


def environment_hint() -> str:
    """一句话说明当前机器适合哪种摄像头接法。"""
    if IS_WINDOWS:
        return 'Windows：USB/UVC 摄像头（DirectShow）'
    devices = list_video_devices()
    if devices:
        real = []
        for path in devices:
            try:
                index = int(os.path.basename(path).replace('video', ''))
            except ValueError:
                continue
            name = _node_name(index)
            if name and not _is_virtual_node(name):
                real.append(f'{path}({name})')
        if real:
            return 'Linux：可用 ' + '、'.join(real[:3]) + ('…' if len(real) > 3 else '')
        return f'Linux：{len(devices)} 个 V4L2 节点均为系统虚拟节点，需接 USB/CSI 摄像头'
    if _picamera2_available():
        return '树莓派：未发现 V4L2 节点，走 CSI（picamera2）'
    if IS_LINUX:
        return 'Linux：未检测到摄像头节点'
    return '当前平台摄像头支持有限，建议 USB/UVC'
