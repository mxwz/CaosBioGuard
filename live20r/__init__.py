"""Live 20R 指纹采集器驱动包（ZKTeco Live 20R / Live 10R，ZKFinger 10 开发包）。

- Linux：ctypes 封装 ``libzkfpcap.so`` + ``libzkfinger10.so`` 双库（``backend='cap'`` 默认）；
- Windows：ctypes 封装官方 ``libzkfp.dll`` 的 ``ZKFPM_*`` 高层接口（``backend='zkfpm'`` 默认）；
- 两平台都可通过工厂函数 ``Live20R(...)`` 创建实例，``backend='zkfpm'`` 在 Linux 上同样可用；
- ``capture_one.py`` 是独立采集子进程入口（CaosBioGuard 的指纹采集桥就调用它）。
"""

from .zkfinger_live20r import (
    ALG_LIB,
    CAP_LIB,
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    IDENTIFY_THRESHOLD,
    MAX_TEMPLATE_SIZE,
    PID_LIVE10R,
    PID_LIVE20R,
    VERIFY_THRESHOLD,
    VID_ZKTECO,
    Live20R,
    Live20RCap,
    Live20RPortable,
    XUSBDevice,
    ZKFingerError,
    default_lib_dir,
)

__all__ = [
    "ALG_LIB", "CAP_LIB", "DEFAULT_HEIGHT", "DEFAULT_WIDTH",
    "IDENTIFY_THRESHOLD", "MAX_TEMPLATE_SIZE", "PID_LIVE10R", "PID_LIVE20R",
    "VERIFY_THRESHOLD", "VID_ZKTECO", "Live20R", "Live20RCap", "Live20RPortable",
    "XUSBDevice", "ZKFingerError", "default_lib_dir",
]
