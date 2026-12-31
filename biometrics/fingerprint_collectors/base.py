"""指纹采集器驱动插件的基础类型（拔插式采集器架构）。

设计目标：
- 采集器型号与驱动解耦：接入新型号只需新增一个 ``CollectorDriver`` 子类并在
  ``plugins/fingerprint_collectors/`` 放置驱动模块（或在代码内注册），无需修改
  录入/核验/策略/能力矩阵代码；
- 驱动自描述参数（params schema），云端与终端管理台按同一份 schema 渲染设置项
  并在服务端做白名单 + 范围钳制，绝不接受任意键/任意值；
- 设备实例带稳定 ``key``（优先 USB 序列号，其次 PnP InstanceId / USB 节点），
  同时插入多台同型号采集器也能区分、注册、选用，插拔后 key 不变。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

MAX_COLLECTORS = 16
MAX_NAME_LEN = 40
MAX_KEY_LEN = 160


@dataclass(frozen=True)
class CollectorParam:
    """驱动参数描述（白名单 schema）。"""

    name: str
    label: str
    kind: str = 'int'            # int | select | bool
    default: Any = 0
    minimum: Optional[int] = None
    maximum: Optional[int] = None
    options: Tuple[Tuple[Any, str], ...] = ()
    help: str = ''

    def normalize(self, value: Any) -> Any:
        if self.kind == 'int':
            try:
                v = int(value)
            except (TypeError, ValueError):
                v = int(self.default)
            if self.minimum is not None:
                v = max(int(self.minimum), v)
            if self.maximum is not None:
                v = min(int(self.maximum), v)
            return v
        if self.kind == 'select':
            allowed = [opt[0] for opt in self.options]
            if value in allowed:
                return value
            sval = str(value)
            for opt in allowed:
                if str(opt) == sval:
                    return opt
            return self.default if self.default in allowed else (allowed[0] if allowed else '')
        if self.kind == 'bool':
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in ('1', 'true', 'yes', 'on')
        return str(value if value is not None else '')[:120]

    def to_dict(self) -> Dict[str, Any]:
        return {
            'name': self.name,
            'label': self.label,
            'kind': self.kind,
            'default': self.default,
            'min': self.minimum,
            'max': self.maximum,
            'options': [{'value': v, 'label': label} for v, label in self.options],
            'help': self.help,
        }


@dataclass
class CollectorDevice:
    """探测到的一台指纹采集器（一次探测结果，不持久化）。"""

    key: str
    driver_id: str
    name: str
    vendor: str = ''
    model: str = ''
    serial: str = ''
    location: str = ''
    online: bool = True
    detail: str = ''
    address: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'key': self.key,
            'driver_id': self.driver_id,
            'name': self.name,
            'vendor': self.vendor,
            'model': self.model,
            'serial': self.serial,
            'location': self.location,
            'online': bool(self.online),
            'detail': self.detail,
        }


class CollectorDriver:
    """指纹采集器驱动基类。

    子类至少覆盖：``driver_id`` / ``display_name`` / ``probe_devices`` / ``capture``。
    """

    driver_id: str = ''
    display_name: str = ''
    vendor: str = ''
    description: str = ''
    params: Tuple[CollectorParam, ...] = ()

    def ready(self) -> Tuple[bool, str]:
        """驱动运行库是否就绪（不探测设备）。"""
        return True, ''

    def probe_devices(self) -> List[CollectorDevice]:
        """枚举当前在线的采集器；失败时返回空列表（不得抛异常影响其他驱动）。"""
        return []

    def capture(self, collector: Dict[str, Any], timeout: float,
                params: Dict[str, Any], raw_out: Optional[str] = None) -> Dict[str, Any]:
        """按采集器配置采集一帧，返回与 ``capture_fingerprint`` 一致的 dict。"""
        raise NotImplementedError

    def param_schema(self) -> List[Dict[str, Any]]:
        return [p.to_dict() for p in self.params]

    def default_params(self) -> Dict[str, Any]:
        return {p.name: p.normalize(p.default) for p in self.params}

    def normalize_params(self, raw: Any) -> Dict[str, Any]:
        """只保留 schema 中声明的参数并钳制范围；未知键丢弃。"""
        out = self.default_params()
        if not isinstance(raw, dict):
            return out
        for p in self.params:
            if p.name in raw and raw[p.name] is not None:
                out[p.name] = p.normalize(raw[p.name])
        return out
