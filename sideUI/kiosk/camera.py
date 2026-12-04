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


class CVSource(BaseSource):
    """OpenCV 采集：USB/UVC 摄像头（Windows DirectShow、Linux V4L2）。"""

    def __init__(self, index: int, width: int, height: int, color: str = 'bgr',
                 fourcc: str = 'MJPG', backend_name: str = 'usb') -> None:
        import cv2

        self._cv2 = cv2
        self._cap = None
        self._color = color
        applied = False
        backend = default_camera_backend()
        for attempt in ((index, backend), (index, None)):
            try:
                cap = cv2.VideoCapture(*[v for v in attempt if v is not None])
            except Exception:
                continue
            if cap.isOpened():
                self._cap = cap
                applied = True
                break
            cap.release()
        if not applied or self._cap is None:
            raise RuntimeError(f'无法打开摄像头 #{index}')

        if fourcc and hasattr(cv2, 'VideoWriter_fourcc'):
            try:
                self._cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*fourcc[:4]))
            except Exception:
                pass
        self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        self._cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        real_w = int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        real_h = int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        node = ''
        if IS_LINUX:
            node = f'/dev/video{index}'
        self.info = CameraInfo(
            backend=backend_name, color=color, width=real_w or width, height=real_h or height,
            detail=node,
        )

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

    def _try_cv(tag: str = 'usb') -> Optional[BaseSource]:
        use_color = 'bgr' if color == 'auto' else color
        try:
            return CVSource(index, width, height, color=use_color, fourcc=fourcc)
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
        source = _try_cv()
    elif backend == 'gstreamer':
        source = _try_gst()
    else:  # auto
        has_v4l = bool(list_video_devices()) or not IS_LINUX
        if _picamera2_available() and not has_v4l:
            source = _try_csi()
        if source is None:
            source = _try_cv()
        if source is None:
            source = _try_csi()
        if source is None:
            source = _try_gst()

    if source is None:
        raise RuntimeError('摄像头不可用' + (f'（{"; ".join(errors)}）' if errors else ''))
    return source


def probe_cameras(max_index: int = 4) -> list:
    """快速探测可用设备，供部署脚本/诊断页使用；不抛异常。"""
    found = []
    for i in range(max_index):
        try:
            src = open_camera('usb', i)
        except Exception:
            continue
        info = src.info.describe()
        src.release()
        found.append((i, info))
    return found


def environment_hint() -> str:
    """一句话说明当前机器适合哪种摄像头接法。"""
    if IS_WINDOWS:
        return 'Windows：USB/UVC 摄像头（DirectShow）'
    devices = list_video_devices()
    if devices:
        return f'Linux：检测到 {", ".join(devices)}，USB/UVC 优先'
    if _picamera2_available():
        return '树莓派：未发现 V4L2 节点，走 CSI（picamera2）'
    if IS_LINUX:
        return 'Linux：未检测到摄像头节点'
    return '当前平台摄像头支持有限，建议 USB/UVC'
