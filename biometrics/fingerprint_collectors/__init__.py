"""拔插式指纹采集器架构：驱动注册 + 采集器注册/选用/参数 + 配置持久化。"""

from .base import (
    MAX_COLLECTORS,
    MAX_KEY_LEN,
    MAX_NAME_LEN,
    CollectorDevice,
    CollectorDriver,
    CollectorParam,
)
from . import registry

__all__ = [
    'CollectorDevice', 'CollectorDriver', 'CollectorParam',
    'MAX_COLLECTORS', 'MAX_NAME_LEN', 'MAX_KEY_LEN', 'registry',
]
