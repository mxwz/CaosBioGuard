"""X2000 模块配置：把 ``config.ini`` 的 ``[X2000]`` 段解析为强类型设置。

设计原则：``x2000`` 驱动层不依赖项目的 ``ConfigManager``，只要求传入一个
「能按 section 返回字典」的对象（本项目 ``ConfigManager`` 与 ``KioskConfig``
都满足），或直接传入字典，便于脚本 / 测试 / 第三方复用。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Dict, Mapping, Optional

from platform_utils import default_serial_port


def _normalize_key(key: str) -> str:
    """把 ``SerialPort`` / ``serial-port`` 统一成 ``serial_port``。"""
    return re.sub(r'[\s\-]+', '_', str(key).strip()).lower()


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {'1', 'true', 'yes', 'on', 'y'}


def _as_int(value: Any, default: int) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


# 兼容常见写法：串口 / 波特率 / 解锁时长
_ALIASES = {
    'serial_port': 'port',
    'serialport': 'port',
    'com_port': 'port',
    'baud': 'baudrate',
    'name_encoding': 'encoding',
    'unlock_duration': 'unlock_seconds',
    'auto_unlock_seconds': 'unlock_seconds',
    'reconnect': 'auto_reconnect',
    'reconnect_seconds': 'reconnect_interval',
}


@dataclass(frozen=True)
class X2000Settings:
    """X2000 模组运行参数（全部来自配置，不含协议常量）。"""

    enabled: bool = False
    port: str = ''
    baudrate: int = 115200
    encoding: str = 'utf-8'
    verify_mode: int = 0
    verify_timeout: float = 10.0
    enroll_timeout: float = 30.0
    auto_unlock: bool = False
    unlock_seconds: float = 3.0
    auto_reconnect: bool = True
    reconnect_interval: float = 5.0
    serial_timeout: float = 1.0
    ready_timeout: float = 3.0
    log_events: bool = True

    @classmethod
    def from_config(cls, config_manager: Any) -> 'X2000Settings':
        """从 ``ConfigManager`` / ``KioskConfig`` 读取 ``[X2000]`` 段。"""
        section: Dict[str, Any] = {}
        getter = getattr(config_manager, 'get_section', None)
        if callable(getter):
            try:
                section = dict(getter('X2000') or {})
            except Exception:
                section = {}
        return cls.from_section(section)

    @classmethod
    def from_section(cls, section: Optional[Mapping[str, Any]]) -> 'X2000Settings':
        """从 ``{key: value}`` 构造；键名大小写、连字符均不敏感。"""
        raw: Dict[str, Any] = {}
        for key, value in dict(section or {}).items():
            name = _normalize_key(key)
            raw[_ALIASES.get(name, name)] = value

        port = str(raw.get('port', '') or '').strip()
        if not port:
            # 树莓派板载 UART 的稳定设备名；不存在时再按平台默认探测
            try:
                from pathlib import Path
                port = '/dev/serial0' if Path('/dev/serial0').exists() else default_serial_port()
            except Exception:
                port = default_serial_port()

        baudrate = _as_int(raw.get('baudrate'), 115200)
        if baudrate <= 0:
            baudrate = 115200

        encoding = str(raw.get('encoding', 'utf-8') or 'utf-8').strip() or 'utf-8'

        verify_mode = _as_int(raw.get('verify_mode'), 0)
        verify_timeout = _as_float(raw.get('verify_timeout'), 10.0)
        enroll_timeout = _as_float(raw.get('enroll_timeout'), 30.0)
        unlock_seconds = _as_float(raw.get('unlock_seconds'), 3.0)
        reconnect_interval = _as_float(raw.get('reconnect_interval'), 5.0)
        serial_timeout = _as_float(raw.get('serial_timeout'), 1.0)
        ready_timeout = _as_float(raw.get('ready_timeout'), 3.0)

        return cls(
            enabled=_as_bool(raw.get('enabled'), False),
            port=port,
            baudrate=baudrate,
            encoding=encoding,
            verify_mode=max(0, min(255, verify_mode)),
            verify_timeout=max(1.0, min(255.0, verify_timeout)),
            enroll_timeout=max(3.0, min(255.0, enroll_timeout)),
            auto_unlock=_as_bool(raw.get('auto_unlock'), False),
            unlock_seconds=max(0.1, unlock_seconds),
            auto_reconnect=_as_bool(raw.get('auto_reconnect'), True),
            reconnect_interval=max(0.2, reconnect_interval),
            serial_timeout=max(0.05, serial_timeout),
            ready_timeout=max(0.2, ready_timeout),
            log_events=_as_bool(raw.get('log_events'), True),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def load_settings(config_manager: Any = None) -> X2000Settings:
    """便捷入口：优先读 ``[X2000]``，没有配置时返回默认值。"""
    if config_manager is None:
        return X2000Settings()
    return X2000Settings.from_config(config_manager)
