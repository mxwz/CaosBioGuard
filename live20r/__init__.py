"""Live 20R 指纹采集器驱动包（ctypes 封装 ZKFinger 10.0 Linux SDK）。"""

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
    XUSBDevice,
    ZKFingerError,
    default_lib_dir,
)

__all__ = [
    "ALG_LIB", "CAP_LIB", "DEFAULT_HEIGHT", "DEFAULT_WIDTH",
    "IDENTIFY_THRESHOLD", "MAX_TEMPLATE_SIZE", "PID_LIVE10R", "PID_LIVE20R",
    "VERIFY_THRESHOLD", "VID_ZKTECO", "Live20R", "XUSBDevice", "ZKFingerError",
    "default_lib_dir",
]
