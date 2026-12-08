"""X2000 人脸 / 掌静脉识别模组串口驱动与设备模块。

本包实现《X2000 人脸识别模组通信协议 V1.0》的明文串口通信，并提供两层接入方式：

1. **脚本式客户端** :class:`X2000Client`：发一条命令、同步读应答，适合 CLI / 临时调试；
2. **常驻设备模块** :class:`X2000Device` / :class:`X2000Service`：后台收帧、事件回调、
   自动重连、鉴权 / 录入 / 用户管理 / 抓图，适合 sideUI、门禁与考勤业务长期运行。

典型用法::

    from x2000 import X2000Client

    client = X2000Client('COM3')
    client.connect(wait_ready=True)
    print(client.get_version())
    result = client.verify(timeout=10)
    print(result.user_id, result.user_name)
    client.close()

设备模块用法::

    from x2000 import X2000Settings, X2000Service

    service = X2000Service(X2000Settings.from_config(config), hardware=hardware)
    service.add_listener(lambda ev: print(ev.kind, ev.data))
    service.start(wait_ready=True)
    outcome = service.authenticate()
    service.stop()

插件适配器按需导入，避免纯驱动场景依赖 ``biometrics`` / ``numpy``::

    from x2000.adapter import X2000DeviceAdapter
"""

from .client import (
    X2000Client,
    Reply,
    FaceState,
    VerifyResult,
    EnrollResult,
    UserInfo,
    parse_face_state,
)
from .config import X2000Settings, load_settings
from .device import X2000Device
from .errors import (
    X2000Error,
    SerialConnectionError,
    FrameParseError,
    ChecksumError,
    X2000Timeout,
    X2000ResultError,
)
from .events import (
    X2000Event,
    VerifyOutcome,
    EnrollOutcome,
    UserRecord,
)
from .service import X2000Service, open_service
from . import constants

__version__ = '0.3.0'

__all__ = [
    # 脚本式客户端
    'X2000Client',
    'Reply',
    'FaceState',
    'VerifyResult',
    'EnrollResult',
    'UserInfo',
    'parse_face_state',
    # 常驻设备模块
    'X2000Settings',
    'load_settings',
    'X2000Device',
    'X2000Service',
    'open_service',
    # 事件与结果
    'X2000Event',
    'VerifyOutcome',
    'EnrollOutcome',
    'UserRecord',
    # 异常
    'X2000Error',
    'SerialConnectionError',
    'FrameParseError',
    'ChecksumError',
    'X2000Timeout',
    'X2000ResultError',
    # 常量
    'constants',
    '__version__',
]
