"""管理台摄像头枚举与预览线程。

为什么单独放一层：
- 管理台要在「参数」页列出本机所有可用摄像头，并允许现场切换机位、立刻看到画面；
- 枚举和预览都会**真的去打开设备**（Windows DirectShow 首次打开 1s 起步，
  树莓派 CSI 初始化 2s 起），绝不能放在 Qt 主线程里，否则点一下下拉框，
  识别画面就跟着卡住；
- 预览是「核对机位」而不是「识别」，所以用小分辨率 + 低帧率，把 CPU 留给主视频流。

设备打开、通道序归一、树莓派虚拟节点过滤这些平台细节全部复用
``sideUI.kiosk.camera``，这里只负责把结果整理成管理台可用的选项。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from PySide6.QtCore import QThread, Signal


@dataclass(frozen=True)
class CameraOption:
    """一个可切换的摄像头机位。

    ``backend`` 与 ``[Camera] backend`` 同名：``usb`` / ``csi``；
    ``index`` 对 USB 是设备序号，对 CSI 固定为 0。
    """

    backend: str
    index: int
    label: str
    detail: str = ''

    @property
    def key(self) -> tuple:
        """配置里的等价键，用来和「当前正在使用的机位」比对。"""
        return (self.backend, self.index)

    def describe(self) -> str:
        return f'{self.label} · {self.detail}' if self.detail else self.label


def probe_camera_options(max_index: int = 4, width: int = 1280,
                         height: int = 720, skip: tuple = (),
                         skip_backends: tuple = ()) -> List[CameraOption]:
    """枚举可用摄像头；任何异常都收敛成空列表，不打断管理台。

    ``skip_backends``（如 ``('csi',)``）用于跳过正在识别占用的后端类型，避免二次打开 CSI。
    """
    try:
        from sideUI.kiosk.camera import probe_cameras
    except Exception:
        return []
    try:
        found = probe_cameras(max_index=max_index, skip=tuple(skip),
                              skip_backends=tuple(skip_backends or ()))
    except TypeError:
        # 兼容只接受旧参数 (max_index, skip) 的测试替换/扩展实现
        try:
            found = probe_cameras(max_index=max_index, skip=tuple(skip))
        except Exception:
            return []
    except Exception:
        return []
    options: List[CameraOption] = []
    for item in found or ():
        try:
            index, info = item
        except Exception:
            continue
        if isinstance(index, int) and index >= 0:
            options.append(CameraOption('usb', index, f'USB #{index}', str(info)))
        elif isinstance(index, str) and index:
            options.append(CameraOption('csi', 0, 'CSI 摄像头', str(info)))
    return options


class CameraProbeWorker(QThread):
    """后台枚举：探测要逐个打开设备，必须离开 UI 线程。

    ``skip`` / ``skip_backends`` 用于跳过主识别正在独占的机位，避免探测抢设备。
    """

    probed = Signal(object)

    def __init__(self, max_index: int = 4, parent=None, skip: tuple = (),
                 skip_backends: tuple = ()) -> None:
        super().__init__(parent)
        self._max_index = int(max_index)
        self._skip = tuple(skip or ())
        self._skip_backends = tuple(skip_backends or ())

    def run(self) -> None:
        try:
            options = probe_camera_options(self._max_index, skip=self._skip,
                                           skip_backends=self._skip_backends)
        except Exception:
            options = []
        self.probed.emit(options)


class CameraPreviewWorker(QThread):
    """指定机位的小尺寸实时预览。

    和主视频流的 ``CameraWorker`` 互斥：同一个设备同时打开会失败（或串帧），
    管理台在切换/应用前必须先 ``stop()``；应用后由 shell 重启主采集线程接管。
    """

    frameReady = Signal(object)
    statusChanged = Signal(str, bool)

    def __init__(self, option: CameraOption, width: int = 640, height: int = 480,
                 parent=None) -> None:
        super().__init__(parent)
        self.option = option
        self.width = int(width)
        self.height = int(height)
        self._running = False

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        from sideUI.kiosk.camera import CSISource, CVSource

        self._running = True
        source = None
        try:
            if self.option.backend == 'csi':
                source = CSISource(self.width, self.height, color='auto')
            else:
                # scan=False：预览只认管理员选中的那一台，别自动跳到别的节点上
                source = CVSource(self.option.index, self.width, self.height,
                                  color='auto', scan=False)
            self.statusChanged.emit(f'{self.option.label} 预览中 · {source.info.describe()}', True)
            fails = 0
            while self._running:
                frame = source.read()
                if frame is None:
                    fails += 1
                    if fails > 20:
                        self.statusChanged.emit('预览中断', False)
                        break
                    self.msleep(30)
                    continue
                fails = 0
                self.frameReady.emit(frame)
                # 管理台预览不需要满帧率：~15fps 足够核对机位，也避免抢占主视频流 CPU
                self.msleep(60)
        except Exception as exc:
            self.statusChanged.emit(f'预览不可用：{exc}', False)
        finally:
            if source is not None:
                try:
                    source.release()
                except Exception:
                    pass
            self._running = False
