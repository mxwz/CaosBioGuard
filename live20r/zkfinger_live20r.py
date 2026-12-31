"""ZKTeco Live 20R 指纹采集器 Python 封装（ctypes 直调 ZKFinger 10.0 C SDK）。

官方只给了 C/C++ 头文件和动态库（Linux .so），没有 Python 包。本模块按
《ZKFinger SDK For Linux 接口开发手册》封装了两条 C 接口：

* 采集接口 libzkfpcap.so：sensorEnumDevices / sensorOpen / sensorCapture /
  sensorGetParameter / sensorStatus / sensorReboot ...
* 算法接口 libzkfinger10.so：BIOKEY_INIT_SIMPLE / BIOKEY_EXTRACT_GRAYSCALEDATA /
  BIOKEY_VERIFY / BIOKEY_GENTEMPLATE / BIOKEY_DB_ADD / BIOKEY_IDENTIFYTEMP ...

Live 20R 规格：500 dpi、300x400 灰度 RAW（8bit）、VID 0x1B55 / PID 0x0120、
模板 <= 2048 字节、USB 2.0 设备。

用法::

    from live20r import Live20R

    fp = Live20R(lib_dir="/usr/local/lib/zkfinger")   # 或环境变量 LIVE20R_LIB_DIR
    for d in fp.enum_devices():
        print(hex(d.vid), hex(d.pid), d.serial)
    fp.open(0)
    print(fp.width, fp.height)          # 300 400
    img = fp.wait_capture(timeout=15)   # bytes(w*h) 灰度 RAW，超时 None
    tpl = fp.extract(img)               # <= 2048 字节模板
    if tpl:
        print(len(tpl), fp.quality())   # 模板长度、质量 0~100
    fp.close()

重要（已在树莓派 aarch64 实测）：
SDK 的库之间会按裸文件名互相 dlopen（libzkfpcap.so -> libsilkidcap.so /
libidfprcap.so / libzkfpmodulecap.so；libzkfp.so -> libzkfinger10.so）。
如果 lib 目录不在动态链接器搜索路径中，库能加载成功、但 sensorEnumDevices 返回 -1。
所以必须满足以下之一：

1. 把 lib 目录写进 /etc/ld.so.conf.d/zkfinger.conf 后 ``sudo ldconfig``；
2. 把 .so 拷到 /usr/local/lib 后 ``sudo ldconfig``；
3. 进程启动前设置环境变量 ``LD_LIBRARY_PATH=<lib_dir>``。
"""

from __future__ import annotations

import ctypes
import os
import platform
import time
from typing import List, Optional, Sequence, Tuple, Union

_IS_WINDOWS = os.name == "nt"

MAX_TEMPLATE_SIZE = 2048
DEFAULT_WIDTH = 300
DEFAULT_HEIGHT = 400
VERIFY_THRESHOLD = 50      # BIOKEY_VERIFY 分数 0~1000，手册推荐阈值 50
IDENTIFY_THRESHOLD = 70    # BIOKEY_IDENTIFYTEMP 推荐阈值 70

# Live 20R 的 USB VID/PID（手册 3.5.2 支持设备列表）
VID_ZKTECO = 0x1B55
PID_LIVE20R = 0x0120
PID_LIVE10R = 0x0124

CAP_LIB = "libzkfpcap.dll" if _IS_WINDOWS else "libzkfpcap.so"
ALG_LIB = "libzkfinger10.dll" if _IS_WINDOWS else "libzkfinger10.so"


class ZKFingerError(RuntimeError):
    """SDK 调用失败（库缺失、设备未找到、初始化失败等）。"""


if _IS_WINDOWS:
    class XUSBDevice(ctypes.Structure):
        """fpsensor.h 里的 TXUSBDevice（Windows 分支，多出 SCSI 字段）。"""
        _pack_ = 1
        _fields_ = [
            ("vid", ctypes.c_ushort),
            ("pid", ctypes.c_ushort),
            ("szSerialNumber", ctypes.c_char * 64),
            ("bus_number", ctypes.c_uint),
            ("device_address", ctypes.c_uint),
            ("isUSBSCSI", ctypes.c_int),
            ("szDevicePath", ctypes.c_char * 512),
            ("chDrive", ctypes.c_char),
            ("extraPtr", ctypes.c_void_p),
        ]
else:
    class XUSBDevice(ctypes.Structure):
        """fpsensor.h 里的 TXUSBDevice（Linux 分支，#pragma pack(1)，共 84 字节）。"""
        _pack_ = 1
        _fields_ = [
            ("vid", ctypes.c_ushort),
            ("pid", ctypes.c_ushort),
            ("szSerialNumber", ctypes.c_char * 64),
            ("bus_number", ctypes.c_uint),
            ("device_address", ctypes.c_uint),
            ("extraPtr", ctypes.c_void_p),
        ]


def _device_serial(self) -> str:
    return self.szSerialNumber.split(b"\0", 1)[0].decode("ascii", "replace")


def _device_is_live20r(self) -> bool:
    return self.vid == VID_ZKTECO and self.pid == PID_LIVE20R


XUSBDevice.serial = property(_device_serial)
XUSBDevice.is_live20r = property(_device_is_live20r)


def default_lib_dir() -> str:
    """lib 目录查找顺序：环境变量 LIVE20R_LIB_DIR > <本模块>/libs/<arch>。"""
    env = os.environ.get("LIVE20R_LIB_DIR", "").strip()
    if env:
        return os.path.abspath(env)
    machine = platform.machine().lower()
    arch = {
        "arm64": "aarch64", "aarch64": "aarch64",
        "amd64": "x86_64", "x86_64": "x86_64",
        "i386": "x86", "i686": "x86",
        "armv7l": "arm32", "armv6l": "arm32",
        "mips64": "mips64",
    }.get(machine, machine)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "libs", arch)


def _ld_search_ok(lib_dir: str) -> bool:
    """lib 目录是否在动态链接器搜索路径里（Linux）。"""
    if _IS_WINDOWS:
        return True
    dirs = {os.path.abspath(p) for p in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep) if p}
    if os.path.abspath(lib_dir) in dirs:
        return True
    # 已被 ldconfig / 系统路径收录时，裸名也能打开
    try:
        ctypes.CDLL(CAP_LIB)
        ctypes.CDLL("libsilkidcap.so")
        return True
    except OSError:
        return False


def _ld_hint(lib_dir: str) -> str:
    return (
        f"lib 目录 {lib_dir} 不在动态链接器的搜索路径中，SDK 子库会 dlopen 不到"
        "（实测现象：库能加载，但 sensorEnumDevices 返回 -1）。任选其一：\n"
        f"  1) 临时：export LD_LIBRARY_PATH={lib_dir}:$LD_LIBRARY_PATH 后再启动进程；\n"
        f"  2) 永久：sudo sh -c 'echo {lib_dir} > /etc/ld.so.conf.d/zkfinger.conf' && sudo ldconfig\n"
        "     （或把 .so 拷到 /usr/local/lib 后 sudo ldconfig）"
    )


def _load_lib(lib_dir: str, filename: str) -> ctypes.CDLL:
    path = os.path.join(lib_dir, filename)
    if not os.path.isfile(path):
        raise ZKFingerError(f"找不到 SDK 库：{path}")
    try:
        if _IS_WINDOWS:
            return ctypes.WinDLL(path)
        return ctypes.CDLL(path)
    except OSError as exc:
        raise ZKFingerError(f"加载 {filename} 失败：{exc}") from exc


def _bind(lib: ctypes.CDLL, name: str, restype, argtypes):
    fn = getattr(lib, name, None)
    if fn is None:
        raise ZKFingerError(f"{getattr(lib, '_name', 'SDK 库')} 缺少符号 {name}")
    fn.restype = restype
    fn.argtypes = argtypes
    return fn


class Live20RCap:
    """ZKTeco Live 20R 采集器（Linux cap+alg 双库后端）：采集 + ZKFinger 10 算法。

    非线程安全：同一实例不要跨线程并发调用；结束时务必 close()。
    """

    def __init__(self, lib_dir: Optional[str] = None, *, cap_lib: str = CAP_LIB,
                 alg_lib: str = ALG_LIB, check_ld_path: bool = True):
        self.lib_dir = os.path.abspath(lib_dir) if lib_dir else default_lib_dir()
        if not os.path.isdir(self.lib_dir):
            raise ZKFingerError(
                f"lib 目录不存在：{self.lib_dir}；请把 SDK 对应架构的 .so 拷进该目录，"
                "或用参数/环境变量 LIVE20R_LIB_DIR 指定"
            )
        if check_ld_path and not _ld_search_ok(self.lib_dir):
            raise ZKFingerError(_ld_hint(self.lib_dir))

        self._cap = _load_lib(self.lib_dir, cap_lib)
        self._alg = _load_lib(self.lib_dir, alg_lib)

        # ---- 采集接口 libzkfpcap.so ----
        self._enum = _bind(self._cap, "sensorEnumDevices", ctypes.c_int,
                           [ctypes.POINTER(XUSBDevice), ctypes.c_int])
        self._open = _bind(self._cap, "sensorOpen", ctypes.c_void_p,
                           [ctypes.POINTER(XUSBDevice)])
        self._close = _bind(self._cap, "sensorClose", ctypes.c_int, [ctypes.c_void_p])
        self._capture = _bind(self._cap, "sensorCapture", ctypes.c_int,
                              [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int])
        self._get_param = _bind(self._cap, "sensorGetParameter", ctypes.c_int,
                                [ctypes.c_void_p, ctypes.c_int])
        self._set_param = _bind(self._cap, "sensorSetParameter", ctypes.c_int,
                                [ctypes.c_void_p, ctypes.c_int, ctypes.c_int])
        self._get_param_ex = _bind(self._cap, "sensorGetParameterEx", ctypes.c_int,
                                   [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                    ctypes.POINTER(ctypes.c_int)])
        self._status = _bind(self._cap, "sensorStatus", ctypes.c_int, [ctypes.c_void_p])
        self._reboot = _bind(self._cap, "sensorReboot", ctypes.c_int, [ctypes.c_void_p])
        self._reboot_ex = _bind(self._cap, "sensorRebootEx", ctypes.c_int,
                                [ctypes.POINTER(XUSBDevice)])

        # ---- 算法接口 libzkfinger10.so ----
        self._alg_init = _bind(self._alg, "BIOKEY_INIT_SIMPLE", ctypes.c_void_p,
                               [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p])
        self._alg_close = _bind(self._alg, "BIOKEY_CLOSE", ctypes.c_int, [ctypes.c_void_p])
        self._extract = _bind(self._alg, "BIOKEY_EXTRACT_GRAYSCALEDATA", ctypes.c_int,
                              [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int,
                               ctypes.c_int, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int,
                               ctypes.c_int])
        self._verify = _bind(self._alg, "BIOKEY_VERIFY", ctypes.c_int,
                             [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte),
                              ctypes.POINTER(ctypes.c_ubyte)])
        self._gen_template = _bind(self._alg, "BIOKEY_GENTEMPLATE", ctypes.c_int,
                                   [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                    ctypes.c_int, ctypes.POINTER(ctypes.c_ubyte)])
        self._quality = _bind(self._alg, "BIOKEY_GETLASTQUALITY", ctypes.c_int, [ctypes.c_void_p])
        self._db_add = _bind(self._alg, "BIOKEY_DB_ADD", ctypes.c_int,
                             [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                              ctypes.POINTER(ctypes.c_ubyte)])
        self._db_del = _bind(self._alg, "BIOKEY_DB_DEL", ctypes.c_int,
                             [ctypes.c_void_p, ctypes.c_int])
        self._db_clear = _bind(self._alg, "BIOKEY_DB_CLEAR", ctypes.c_int, [ctypes.c_void_p])
        self._db_count = _bind(self._alg, "BIOKEY_DB_COUNT", ctypes.c_int, [ctypes.c_void_p])
        self._identify = _bind(self._alg, "BIOKEY_IDENTIFYTEMP", ctypes.c_int,
                               [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte),
                                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)])
        self._alg_set_param = _bind(self._alg, "BIOKEY_SET_PARAMETER", ctypes.c_int,
                                    [ctypes.c_void_p, ctypes.c_int, ctypes.c_int])

        self._devices: List[XUSBDevice] = []
        self._dev: Optional[XUSBDevice] = None
        self._h_dev: Optional[int] = None
        self._h_alg: Optional[int] = None
        self._width = 0
        self._height = 0
        self._img = None

    # ------------------------------------------------------------------
    # 上下文管理
    # ------------------------------------------------------------------
    def __enter__(self) -> "Live20RCap":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------
    # 设备
    # ------------------------------------------------------------------
    def enum_devices(self) -> List[XUSBDevice]:
        """枚举 SDK 支持的指纹采集器（sensorEnumDevices）。"""
        arr = (XUSBDevice * 16)()
        n = int(self._enum(arr, 16))
        if n < 0:
            raise ZKFingerError(
                f"sensorEnumDevices 返回 {n}："
                "多半是 lib 目录未进动态链接器搜索路径（需 LD_LIBRARY_PATH 或 ldconfig），"
                "也可能是 USB 权限不足（需装 udev 规则）"
            )
        self._devices = [arr[i] for i in range(min(n, 16))]
        return list(self._devices)

    def open(self, index: Union[int, XUSBDevice] = 0, *, serial: Optional[str] = None,
             busnum: Optional[int] = None, devnum: Optional[int] = None) -> None:
        """打开设备并初始化算法（sensorOpen -> sensorGetParameter -> BIOKEY_INIT_SIMPLE）。

        多设备定位：``serial`` 优先按设备序列号匹配；其次 ``busnum``+``devnum``；都没有时按 ``index``。
        """
        if self._h_dev:
            raise ZKFingerError("设备已经打开，请先 close()")
        if isinstance(index, XUSBDevice):
            self._dev = index
        else:
            devs = self.enum_devices()
            if not devs:
                raise ZKFingerError(
                    "未发现指纹采集器：确认 Live 20R 已插好（lsusb 应看到 1b55:0120），"
                    "Linux 下确认已安装 udev 规则 90-zkfinger.rules"
                )
            picked = None
            if serial:
                want = str(serial).strip()
                for d in devs:
                    if d.serial == want:
                        picked = d
                        break
                if picked is None:
                    raise ZKFingerError(f"未找到序列号为 {want} 的采集器（可能已拔出）")
            elif busnum is not None and devnum is not None:
                for d in devs:
                    if int(d.bus_number) == int(busnum) and int(d.device_address) == int(devnum):
                        picked = d
                        break
                if picked is None:
                    raise ZKFingerError(f"未找到 USB {int(busnum):03d}:{int(devnum):03d} 对应的采集器（可能已拔出）")
            if picked is None:
                if not (0 <= int(index) < len(devs)):
                    raise ZKFingerError(f"设备索引越界：{index}，共 {len(devs)} 台")
                picked = devs[int(index)]
            self._dev = picked

        h = self._open(ctypes.byref(self._dev))
        if not h:
            raise ZKFingerError("sensorOpen 失败：设备被其他进程占用，或当前用户没有 USB 访问权限")
        self._h_dev = h

        self._width = int(self._get_param(h, 1))    # 1 = 指纹图像宽
        self._height = int(self._get_param(h, 2))   # 2 = 指纹图像高
        if self._width <= 0 or self._height <= 0:
            self._width, self._height = DEFAULT_WIDTH, DEFAULT_HEIGHT
        self._img = (ctypes.c_ubyte * (self._width * self._height))()

        # 手册：设备 sensorOpen 连接成功后，才可调用算法初始化
        h_alg = self._alg_init(0, self._width, self._height, None)
        if not h_alg:
            self._h_dev = None
            self._close(h)
            raise ZKFingerError("BIOKEY_INIT_SIMPLE 失败：算法库初始化失败")
        self._h_alg = h_alg

    def close(self) -> None:
        """释放算法句柄并关闭设备。可重复调用。"""
        if self._h_alg:
            try:
                self._alg_close(self._h_alg)
            finally:
                self._h_alg = None
        if self._h_dev:
            try:
                self._close(self._h_dev)
            finally:
                self._h_dev = None
        self._img = None

    @property
    def is_open(self) -> bool:
        return bool(self._h_dev and self._h_alg)

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height

    def serial_number(self) -> str:
        """设备序列号（sensorGetParameterEx(handle, 1103)）。"""
        self._require_open()
        buf = ctypes.create_string_buffer(64)
        size = ctypes.c_int(64)
        ret = self._get_param_ex(self._h_dev, 1103, buf, ctypes.byref(size))
        if ret != 0:
            return ""
        return buf.value.decode("ascii", "replace")

    def firmware_version(self) -> int:
        """固件版本号（demo 里读的 sensorGetParameter(handle, 202)）。"""
        self._require_open()
        return int(self._get_param(self._h_dev, 202))

    def status(self) -> int:
        """设备状态：0 正常；-99998 表示批量端点异常，需要 reboot。"""
        self._require_open()
        return int(self._status(self._h_dev))

    def reboot(self) -> bool:
        """重启设备（sensorReboot），0 成功。"""
        self._require_open()
        return int(self._reboot(self._h_dev)) == 0

    def set_parameter(self, code: int, value: int) -> bool:
        """sensorSetParameter：code=5 是取像模式（0 探测模式默认，1 流模式）。"""
        self._require_open()
        return int(self._set_param(self._h_dev, code, value)) == 0

    # ------------------------------------------------------------------
    # 采集 + 算法
    # ------------------------------------------------------------------
    def capture(self) -> Optional[bytes]:
        """非阻塞取一帧：成功返回 w*h 字节灰度 RAW（top-down），没按手指返回 None。"""
        self._require_open()
        n = int(self._capture(self._h_dev, self._img, self._width * self._height))
        if n <= 0:
            return None
        return bytes(self._img[:n])

    def wait_capture(self, timeout: Optional[float] = None, poll: float = 0.05) -> Optional[bytes]:
        """轮询等待手指按下，直到取到图或超时（timeout=None 表示一直等）。"""
        self._require_open()
        t0 = time.monotonic()
        while True:
            img = self.capture()
            if img is not None:
                return img
            if timeout is not None and time.monotonic() - t0 >= timeout:
                return None
            time.sleep(poll)

    def extract(self, image: bytes) -> Optional[bytes]:
        """从 RAW 灰度图提取模板（BIOKEY_EXTRACT_GRAYSCALEDATA），失败返回 None。"""
        self._require_open()
        if len(image) != self._width * self._height:
            raise ValueError(
                f"图像长度 {len(image)} 与设备尺寸 {self._width}x{self._height} 不符")
        buf = (ctypes.c_ubyte * len(image)).from_buffer_copy(image)
        out = (ctypes.c_ubyte * MAX_TEMPLATE_SIZE)()
        n = int(self._extract(self._h_alg, buf, self._width, self._height,
                              out, MAX_TEMPLATE_SIZE, 0))
        if n <= 0:
            return None
        return bytes(out[:n])

    def quality(self) -> int:
        """最近一次提取的模板质量（0~100，仅供参考）。"""
        self._require_open()
        return int(self._quality(self._h_alg))

    def verify(self, tpl1: bytes, tpl2: bytes) -> int:
        """1:1 比对两个模板，返回分数 0~1000（推荐阈值 50），出错为负数。"""
        self._require_open()
        b1 = (ctypes.c_ubyte * len(tpl1)).from_buffer_copy(tpl1)
        b2 = (ctypes.c_ubyte * len(tpl2)).from_buffer_copy(tpl2)
        return int(self._verify(self._h_alg, b1, b2))

    def gen_template(self, templates: Sequence[bytes]) -> Optional[bytes]:
        """3 次采集的模板合成登记模板（BIOKEY_GENTEMPLATE），失败返回 None。"""
        self._require_open()
        if not templates:
            return None
        arr = (ctypes.c_void_p * len(templates))()
        keep = []
        for i, tpl in enumerate(templates):
            buf = (ctypes.c_ubyte * len(tpl)).from_buffer_copy(tpl)
            keep.append(buf)
            arr[i] = ctypes.cast(buf, ctypes.c_void_p)
        out = (ctypes.c_ubyte * MAX_TEMPLATE_SIZE)()
        n = int(self._gen_template(self._h_alg, arr, len(templates), out))
        if n <= 0:
            return None
        return bytes(out[:n])

    # ---- 1:N 内存库（只存在进程内，BIOKEY_DB_CLEAR / CLOSE / 退出即释放）----
    def db_add(self, tid: int, template: bytes) -> bool:
        """加入 1:N 内存库，tid 必须 > 0。"""
        self._require_open()
        if int(tid) <= 0:
            raise ValueError("指纹 ID（TID）必须大于 0")
        buf = (ctypes.c_ubyte * len(template)).from_buffer_copy(template)
        return int(self._db_add(self._h_alg, int(tid), len(template), buf)) > 0

    def db_del(self, tid: int) -> bool:
        self._require_open()
        return int(self._db_del(self._h_alg, int(tid))) > 0

    def db_clear(self) -> bool:
        self._require_open()
        return int(self._db_clear(self._h_alg)) > 0

    def db_count(self) -> int:
        self._require_open()
        return int(self._db_count(self._h_alg))

    def identify(self, template: bytes) -> Optional[Tuple[int, int]]:
        """1:N 识别，返回 (tid, score) 或 None（未命中）。参考阈值 score >= 70。"""
        self._require_open()
        buf = (ctypes.c_ubyte * len(template)).from_buffer_copy(template)
        tid = ctypes.c_int(0)
        score = ctypes.c_int(0)
        ret = int(self._identify(self._h_alg, buf, ctypes.byref(tid), ctypes.byref(score)))
        if ret <= 0:
            return None
        return int(tid.value), int(score.value)

    # ------------------------------------------------------------------
    def _require_open(self) -> None:
        if not (self._h_dev and self._h_alg):
            raise ZKFingerError("设备尚未打开，请先调用 open()")


# ======================================================================
# 跨平台 ZKFPM 后端（Windows 使用 libzkfp.dll；Linux 可用 libzkfp.so）
# ======================================================================
# Windows 官方 SDK（ZKFinger SDK 5.0.0.32 Windows 包）没有 Linux 版的
# libzkfpcap.dll / libzkfinger10.dll，而是提供 libzkfp.dll（ZKFPM_* 高层接口，
# 内部加载 ZKFPCap.dll / fpslib.dll / fppswsk12.dll / ZKFPSensors\*）。
# Linux 的 libzkfp.so 导出同名 ZKFPM_* 接口，因此同一套代码两边通用：
#   * Windows 默认走本后端（bundled DLL 在 live20r/libs/x86_64）；
#   * Linux 默认仍走上面的 cap+alg 后端（树莓派已实测），可用 backend="zkfpm" 切换。
# 已在树莓派上用 libzkfp.so 实测：Init/GetDeviceCount/Open/GetCaptureParamsEx/
# AcquireFingerprintImage/GetParameters(1103 序列号,202 固件)/ExtractFromImage/
# MatchFinger/DBAdd/DBIdentify/DBCount 全部可用；Windows 侧已完成 DLL 加载验证
# （依赖齐全可 LoadLibrary），因当前测试机未插设备，端到端采集需插上 Live 20R 验证。

_PORTABLE_CAP_LIB = "libzkfp.dll" if _IS_WINDOWS else "libzkfp.so"
_PORTABLE_WIN_PRELOAD = (
    "libiomp5md.dll", "fppswsk12.dll", "zkfpslibLow.dll",
    "fpslib.dll", "ZKFPCap.dll", "libsilkid.dll",
)


def _gray_raw_to_bmp(image: bytes, width: int, height: int) -> bytes:
    """把 top-down 8bit 灰度 RAW 转成标准 8bit 灰度 BMP（bottom-up + 256 色调色板）。

    与官方示例 image-0.bmp 的结构一致：BITMAPFILEHEADER(14) + BITMAPINFOHEADER(40)
    + 1024 字节调色板 + 像素数据（每行 4 字节对齐）。
    """
    import struct

    w, h = int(width), int(height)
    if w <= 0 or h <= 0 or len(image) != w * h:
        raise ValueError(f"图像长度 {len(image)} 与尺寸 {w}x{h} 不符")
    row_stride = (w + 3) & ~3
    pad = b"\x00" * (row_stride - w)
    rows = []
    for y in range(h - 1, -1, -1):
        rows.append(image[y * w:(y + 1) * w])
        if pad:
            rows.append(pad)
    pixels = b"".join(rows)
    palette = b"".join(bytes((i, i, i, 0)) for i in range(256))
    off_bits = 14 + 40 + len(palette)
    file_size = off_bits + len(pixels)
    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, off_bits)
    info_header = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 8, 0, len(pixels), 500, 500, 256, 256)
    return file_header + info_header + palette + pixels


class Live20RPortable:
    """ZKFinger 10 的 ZKFPM_* 跨平台后端（Windows 首选；Linux 可选）。

    接口与 :class:`Live20RCap` 对齐（open/width/height/capture/wait_capture/extract/
    quality/verify/gen_template/db_*/identify/serial_number/firmware_version/status/
    set_parameter/reboot/close），供 ``capture_one.py`` 统一调用。
    Linux 下仍要求 lib 目录在 ``LD_LIBRARY_PATH``（libzkfp.so 会按裸名 dlopen
    libzkfinger10.so）；Windows 下通过 ``os.add_dll_directory`` + 预加载解决依赖。
    """

    def __init__(self, lib_dir: Optional[str] = None, *, check_ld_path: bool = True):
        self.lib_dir = os.path.abspath(lib_dir) if lib_dir else default_lib_dir()
        if not os.path.isdir(self.lib_dir):
            raise ZKFingerError(
                f"lib 目录不存在：{self.lib_dir}；请把 ZKFinger SDK 对应架构的 .so/.dll 拷进该目录，"
                "或用参数/环境变量 LIVE20R_LIB_DIR 指定"
            )
        if check_ld_path and not _ld_search_ok(self.lib_dir):
            raise ZKFingerError(_ld_hint(self.lib_dir))

        self._dll_dir_handle = None
        self._win_preloads: list = []
        if _IS_WINDOWS:
            try:
                self._dll_dir_handle = os.add_dll_directory(self.lib_dir)
            except Exception:
                self._dll_dir_handle = None
            old_path = os.environ.get("PATH", "")
            if self.lib_dir.lower() not in old_path.lower():
                os.environ["PATH"] = self.lib_dir + os.pathsep + old_path
            for name in _PORTABLE_WIN_PRELOAD:
                p = os.path.join(self.lib_dir, name)
                if os.path.isfile(p):
                    try:
                        self._win_preloads.append(ctypes.WinDLL(p))
                    except OSError as exc:
                        raise ZKFingerError(f"加载 Windows 依赖 {name} 失败：{exc}") from exc

        self._lib = _load_lib(self.lib_dir, _PORTABLE_CAP_LIB)

        self._init = _bind(self._lib, "ZKFPM_Init", ctypes.c_int, [])
        self._term = _bind(self._lib, "ZKFPM_Terminate", ctypes.c_int, [])
        self._count = _bind(self._lib, "ZKFPM_GetDeviceCount", ctypes.c_int, [])
        self._open_dev = _bind(self._lib, "ZKFPM_OpenDevice", ctypes.c_void_p, [ctypes.c_int])
        self._close_dev = _bind(self._lib, "ZKFPM_CloseDevice", ctypes.c_int, [ctypes.c_void_p])
        self._get_params = _bind(self._lib, "ZKFPM_GetParameters", ctypes.c_int,
                                 [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_ubyte),
                                  ctypes.POINTER(ctypes.c_uint)])
        self._set_params = _bind(self._lib, "ZKFPM_SetParameters", ctypes.c_int,
                                 [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_ubyte),
                                  ctypes.c_uint])
        self._cap_params = _bind(self._lib, "ZKFPM_GetCaptureParamsEx", ctypes.c_int,
                                 [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
                                  ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)])
        self._acq_image = _bind(self._lib, "ZKFPM_AcquireFingerprintImage", ctypes.c_int,
                                [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint])
        self._db_create = _bind(self._lib, "ZKFPM_CreateDBCache", ctypes.c_void_p, [])
        self._db_free = _bind(self._lib, "ZKFPM_CloseDBCache", ctypes.c_int, [ctypes.c_void_p])
        self._extract_img = _bind(self._lib, "ZKFPM_ExtractFromImage", ctypes.c_int,
                                  [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint,
                                   ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(ctypes.c_uint)])
        self._match = _bind(self._lib, "ZKFPM_MatchFinger", ctypes.c_int,
                            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint,
                             ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint])
        self._gen_reg = _bind(self._lib, "ZKFPM_GenRegTemplate", ctypes.c_int,
                              [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte),
                               ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(ctypes.c_ubyte),
                               ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(ctypes.c_uint)])
        self._db_add = _bind(self._lib, "ZKFPM_DBAdd", ctypes.c_int,
                             [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_ubyte),
                              ctypes.c_uint])
        self._db_del = _bind(self._lib, "ZKFPM_DBDel", ctypes.c_int,
                             [ctypes.c_void_p, ctypes.c_uint])
        self._db_clear = _bind(self._lib, "ZKFPM_DBClear", ctypes.c_int, [ctypes.c_void_p])
        self._db_count = _bind(self._lib, "ZKFPM_DBCount", ctypes.c_int,
                               [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)])
        self._db_identify = _bind(self._lib, "ZKFPM_DBIdentify", ctypes.c_int,
                                  [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_uint,
                                   ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)])

        self._inited = False
        self._h_dev: Optional[int] = None
        self._h_db: Optional[int] = None
        self._width = 0
        self._height = 0
        self._dpi = 500
        self._img = None

    def __enter__(self) -> "Live20RPortable":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ---- 设备 ----
    def enum_devices(self) -> List[object]:
        """ZKFPM 接口只暴露设备数量，不提供序列号/总线枚举；返回占位列表。"""
        if not self._inited:
            return []
        try:
            n = int(self._count())
        except Exception:
            n = 0
        return [{"index": i} for i in range(max(0, n))]

    def _ensure_inited(self) -> None:
        if self._inited:
            return
        ret = int(self._init())
        # 0 = 成功；1 = ZKFP_ERR_ALREADY_INIT（同进程已初始化过，也视为可用）
        if ret not in (0, 1):
            hint = ""
            if _IS_WINDOWS:
                hint = ("；Windows 首次使用请先以管理员身份运行一次官方 ZKFinger SDK 安装包 setup.exe"
                        "（安装 USB 驱动/系统运行库）并确认 Live 20R 已插入")
            raise ZKFingerError(f"ZKFPM_Init 失败（返回 {ret}）：采集库初始化失败{hint}")
        self._inited = True

    def _read_param(self, code: int, size: int = 64) -> bytes:
        self._require_open()
        buf = (ctypes.c_ubyte * size)()
        cb = ctypes.c_uint(size)
        ret = int(self._get_params(self._h_dev, int(code), buf, ctypes.byref(cb)))
        if ret != 0:
            return b""
        n = max(0, min(int(cb.value), size))
        return bytes(buf[:n])

    def open(self, index: Union[int, XUSBDevice] = 0, *, serial: Optional[str] = None,
             busnum: Optional[int] = None, devnum: Optional[int] = None) -> None:
        if self._h_dev:
            raise ZKFingerError("设备已经打开，请先 close()")
        self._ensure_inited()
        count = int(self._count())
        if count <= 0:
            raise ZKFingerError(
                "未发现指纹采集器：确认 Live 20R 已插好（Linux 用 lsusb、Windows 在设备管理器应看到 "
                "VID_1B55&PID_0120），Linux 下还需 udev 规则 90-zkfinger.rules"
            )
        want_serial = str(serial or "").strip()
        candidates = list(range(count))
        if not want_serial:
            idx = int(index) if not isinstance(index, XUSBDevice) else 0
            if not (0 <= idx < count):
                raise ZKFingerError(f"设备索引越界：{idx}，共 {count} 台")
            candidates = [idx]
        h = None
        for idx in candidates:
            hh = self._open_dev(int(idx))
            if not hh:
                continue
            if want_serial:
                # 打开后读序列号（参数 1103）匹配目标设备，不匹配就关掉继续找
                buf = (ctypes.c_ubyte * 64)()
                cb = ctypes.c_uint(64)
                ok_ret = int(self._get_params(hh, 1103, buf, ctypes.byref(cb)))
                sn = bytes(buf[:max(0, min(int(cb.value), 64))]).split(b"\0", 1)[0].decode("ascii", "replace") if ok_ret == 0 else ""
                if sn != want_serial:
                    self._close_dev(hh)
                    continue
            h = hh
            break
        if not h:
            if want_serial:
                raise ZKFingerError(f"未找到序列号为 {want_serial} 的采集器（可能已拔出或被占用）")
            raise ZKFingerError("ZKFPM_OpenDevice 失败：设备被其他进程占用，或当前用户没有 USB 访问权限")
        self._h_dev = h

        w = ctypes.c_int(0)
        hh = ctypes.c_int(0)
        dpi = ctypes.c_int(0)
        try:
            ret = int(self._cap_params(self._h_dev, ctypes.byref(w), ctypes.byref(hh), ctypes.byref(dpi)))
        except Exception:
            ret = -1
        if ret == 0 and w.value > 0 and hh.value > 0:
            self._width, self._height = int(w.value), int(hh.value)
            if dpi.value > 0:
                self._dpi = int(dpi.value)
        else:
            self._width, self._height = DEFAULT_WIDTH, DEFAULT_HEIGHT
        self._img = (ctypes.c_ubyte * (self._width * self._height))()

        db = self._db_create()
        if not db:
            self.close()
            raise ZKFingerError("ZKFPM_CreateDBCache 失败：算法库初始化失败")
        self._h_db = db

    def close(self) -> None:
        if self._h_db:
            try:
                self._db_free(self._h_db)
            except Exception:
                pass
            self._h_db = None
        if self._h_dev:
            try:
                self._close_dev(self._h_dev)
            except Exception:
                pass
            self._h_dev = None
        if self._inited:
            try:
                self._term()
            except Exception:
                pass
            self._inited = False
        self._img = None
        if self._dll_dir_handle is not None:
            try:
                self._dll_dir_handle.close()
            except Exception:
                pass
            self._dll_dir_handle = None
        self._win_preloads = []

    @property
    def is_open(self) -> bool:
        return bool(self._h_dev and self._h_db)

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height

    def serial_number(self) -> str:
        raw = self._read_param(1103, 64)
        return raw.split(b"\0", 1)[0].decode("ascii", "replace") if raw else ""

    def firmware_version(self) -> int:
        raw = self._read_param(202, 4)
        return int.from_bytes(raw[:4], "little") if len(raw) >= 4 else 0

    def status(self) -> int:
        self._require_open()
        return 0

    def reboot(self) -> bool:
        return False

    def set_parameter(self, code: int, value: int) -> bool:
        self._require_open()
        buf = (ctypes.c_ubyte * 4)(*int(int(value) & 0xFFFFFFFF).to_bytes(4, "little"))
        ret = int(self._set_params(self._h_dev, int(code), buf, 4))
        return ret == 0

    # ---- 采集 + 算法 ----
    def capture(self) -> Optional[bytes]:
        self._require_open()
        size = self._width * self._height
        ret = int(self._acq_image(self._h_dev, self._img, size))
        if ret != 0:
            return None
        return bytes(self._img[:size])

    def wait_capture(self, timeout: Optional[float] = None, poll: float = 0.05) -> Optional[bytes]:
        self._require_open()
        t0 = time.monotonic()
        while True:
            img = self.capture()
            if img is not None:
                return img
            if timeout is not None and time.monotonic() - t0 >= timeout:
                return None
            time.sleep(poll)

    def extract(self, image: bytes) -> Optional[bytes]:
        """BMP 临时文件 → ZKFPM_ExtractFromImage（DPI 取设备值，通常 500）提取模板。"""
        self._require_open()
        if len(image) != self._width * self._height:
            raise ValueError(
                f"图像长度 {len(image)} 与设备尺寸 {self._width}x{self._height} 不符")
        import tempfile

        bmp = _gray_raw_to_bmp(image, self._width, self._height)
        fd, path = tempfile.mkstemp(prefix="caos_fp_", suffix=".bmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(bmp)
            if _IS_WINDOWS:
                raw_path = path.encode("mbcs", "replace")
            else:
                raw_path = os.fsencode(path)
            out = (ctypes.c_ubyte * MAX_TEMPLATE_SIZE)()
            cb = ctypes.c_uint(MAX_TEMPLATE_SIZE)
            ret = int(self._extract_img(self._h_db, raw_path, int(self._dpi or 500),
                                        out, ctypes.byref(cb)))
            n = int(cb.value)
            if ret == 0 and 0 < n <= MAX_TEMPLATE_SIZE:
                return bytes(out[:n])
            return None
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def quality(self) -> int:
        # ZKFPM_ExtractFromImage 不返回质量分；返回 0 表示「未提供」。
        return 0

    def verify(self, tpl1: bytes, tpl2: bytes) -> int:
        self._require_open()
        b1 = (ctypes.c_ubyte * len(tpl1)).from_buffer_copy(tpl1)
        b2 = (ctypes.c_ubyte * len(tpl2)).from_buffer_copy(tpl2)
        return int(self._match(self._h_db, b1, len(tpl1), b2, len(tpl2)))

    def gen_template(self, templates: Sequence[bytes]) -> Optional[bytes]:
        self._require_open()
        tpls = list(templates or [])
        if not tpls:
            return None
        if len(tpls) < 3:
            return bytes(tpls[0])
        bufs = [(ctypes.c_ubyte * len(t)).from_buffer_copy(t) for t in tpls[:3]]
        out = (ctypes.c_ubyte * MAX_TEMPLATE_SIZE)()
        cb = ctypes.c_uint(MAX_TEMPLATE_SIZE)
        ret = int(self._gen_reg(self._h_db, bufs[0], bufs[1], bufs[2], out, ctypes.byref(cb)))
        n = int(cb.value)
        if ret == 0 and 0 < n <= MAX_TEMPLATE_SIZE:
            return bytes(out[:n])
        return None

    def db_add(self, tid: int, template: bytes) -> bool:
        self._require_open()
        if int(tid) <= 0:
            raise ValueError("指纹 ID（TID）必须大于 0")
        buf = (ctypes.c_ubyte * len(template)).from_buffer_copy(template)
        return int(self._db_add(self._h_db, int(tid), buf, len(template))) == 0

    def db_del(self, tid: int) -> bool:
        self._require_open()
        return int(self._db_del(self._h_db, int(tid))) == 0

    def db_clear(self) -> bool:
        self._require_open()
        return int(self._db_clear(self._h_db)) == 0

    def db_count(self) -> int:
        self._require_open()
        n = ctypes.c_uint(0)
        ret = int(self._db_count(self._h_db, ctypes.byref(n)))
        return int(n.value) if ret == 0 else 0

    def identify(self, template: bytes) -> Optional[Tuple[int, int]]:
        self._require_open()
        buf = (ctypes.c_ubyte * len(template)).from_buffer_copy(template)
        fid = ctypes.c_uint(0)
        score = ctypes.c_uint(0)
        ret = int(self._db_identify(self._h_db, buf, len(template), ctypes.byref(fid), ctypes.byref(score)))
        if ret != 0 or int(fid.value) <= 0:
            return None
        return int(fid.value), int(score.value)

    def _require_open(self) -> None:
        if not (self._h_dev and self._h_db):
            raise ZKFingerError("设备尚未打开，请先调用 open()")


def Live20R(lib_dir: Optional[str] = None, *, cap_lib: str = CAP_LIB,
             alg_lib: str = ALG_LIB, check_ld_path: bool = True,
             backend: str = "auto"):
    """创建 Live 20R 采集器实例。

    ``backend``：``auto``（Windows→zkfpm，Linux→cap）、``cap``（Linux cap+alg 双库）、
    ``zkfpm``（跨平台 libzkfp 高层接口，Windows 唯一可用后端）。
    """
    name = str(backend or "auto").strip().lower()
    if name == "auto":
        name = "zkfpm" if _IS_WINDOWS else "cap"
    if name == "zkfpm":
        return Live20RPortable(lib_dir, check_ld_path=check_ld_path)
    if name in ("cap", "legacy"):
        if _IS_WINDOWS:
            raise ZKFingerError("Windows 不支持 libzkfpcap 双库后端，请使用 backend='zkfpm' / 'auto'")
        return Live20RCap(lib_dir, cap_lib=cap_lib, alg_lib=alg_lib, check_ld_path=check_ld_path)
    raise ZKFingerError(f"未知的 Live 20R 后端：{backend}")
