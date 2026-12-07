"""X2000 插件适配器：把模组能力挂到项目的厂商 SDK 插件体系。

注意：X2000 是**自带算法、模组内完成 1:N 比对**的硬件，不向主控导出特征模板，
因此它不参与「提取模板 → 本地模板库比对」的链路。插件能力声明为
``identify`` / ``user_manage``，通过 :meth:`identify` / :meth:`enroll` 直接交互；
``extract`` 会明确抛错，避免被误当成模板型 SDK 调用。
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, List, Mapping, Optional

from biometrics.adapters.base import VendorAdapter
from biometrics.types import BioSample, BioTemplate

from .config import X2000Settings
from .client import X2000Client
from .errors import X2000Error
from .service import X2000Service

_ENV_PORT = 'CAOS_X2000_PORT'
_CONFIG_KEYS = (
    'enabled', 'port', 'baudrate', 'encoding', 'verify_mode', 'verify_timeout',
    'enroll_timeout', 'auto_unlock', 'unlock_seconds', 'auto_reconnect',
    'reconnect_interval', 'serial_timeout', 'ready_timeout', 'log_events',
)


def _project_config_section() -> Dict[str, str]:
    """读取项目 ``config.ini`` 的 ``[X2000]``（插件运行时没有 ConfigManager 注入）。"""
    import configparser
    from pathlib import Path

    path = os.environ.get('CAOS_CONFIG_PATH', '').strip()
    if not path:
        try:
            from platform_utils import project_root
            path = str(project_root() / 'config.ini')
        except Exception:
            path = 'config.ini'
    parser = configparser.ConfigParser()
    try:
        parser.read(Path(path), encoding='utf-8')
    except Exception:
        return {}
    if not parser.has_section('X2000'):
        return {}
    return dict(parser['X2000'])


class X2000DeviceAdapter(VendorAdapter):
    """X2000 人脸 / 掌静脉模组适配器。

    实例方法分两类：
    - ``check_available`` / ``extract`` / ``describe``：满足 ``VendorAdapter`` 契约；
    - ``identify`` / ``enroll`` / ``users`` / ``health``：模组专有的设备级能力。
    """

    modalities = ['face', 'palmprint']

    def __init__(self, modality: str = 'face', vendor: str = 'xitu3d',
                 config: Optional[Dict[str, Any]] = None):
        super().__init__(modality, vendor, config)
        self._service: Optional[X2000Service] = None
        self._service_lock = threading.RLock()
        self._probe: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def _section(self) -> Dict[str, Any]:
        raw: Dict[str, Any] = {}
        if isinstance(self.config, Mapping):
            nested = self.config.get('x2000')
            if isinstance(nested, Mapping):
                raw.update(dict(nested))
            for key in _CONFIG_KEYS:
                if key in self.config:
                    raw[key] = self.config[key]
        env_port = os.environ.get(_ENV_PORT, '').strip()
        if env_port:
            raw['port'] = env_port
        if not str(raw.get('port', '') or '').strip():
            raw.update(_project_config_section())
            if env_port:
                raw['port'] = env_port
        return raw

    @property
    def settings(self) -> X2000Settings:
        return X2000Settings.from_section(self._section())

    # ------------------------------------------------------------------
    # VendorAdapter 契约
    # ------------------------------------------------------------------
    def check_available(self) -> tuple[bool, str]:
        settings = self.settings
        client = X2000Client(settings.port, settings.baudrate, settings.encoding,
                             serial_timeout=settings.serial_timeout)
        try:
            client.connect(wait_ready=True, ready_timeout=min(2.0, settings.ready_timeout))
            status = client.get_status(timeout=1.0)
            version = client.get_version(timeout=1.0)
            self._probe = {
                'port': settings.port,
                'baudrate': settings.baudrate,
                'software_version': version,
                'module_status': status,
            }
            return True, ''
        except X2000Error as exc:
            return False, str(exc)
        except Exception as exc:  # 串口驱动 / 权限等
            return False, str(exc)
        finally:
            client.close()

    def extract(self, sample: BioSample) -> BioTemplate:
        raise NotImplementedError(
            'X2000 在模组内部完成 1:N 比对，不导出特征模板；'
            '请使用 identify()/enroll() 或 X2000Service，不要接入模板库链路。'
        )

    def describe(self) -> Dict[str, Any]:
        info = super().describe()
        info.update({
            'modalities': list(self.modalities),
            'capabilities': ['identify', 'user_manage'],
            'template_export': False,
            'probe': dict(self._probe),
            'settings': self.settings.to_dict(),
        })
        return info

    # ------------------------------------------------------------------
    # 设备级能力
    # ------------------------------------------------------------------
    def service(self) -> X2000Service:
        """返回常驻服务实例（首次调用时启动）。"""
        with self._service_lock:
            if self._service is None:
                self._service = X2000Service(self.settings)
                self._service.start(wait_ready=True)
            return self._service

    def identify(self, timeout: Optional[float] = None,
                 mode: Optional[int] = None) -> Dict[str, Any]:
        return self.service().authenticate(timeout=timeout, mode=mode).to_dict()

    def enroll(self, user_name: str, palm: bool = False, single: bool = True,
               admin: bool = False, timeout: Optional[float] = None) -> Dict[str, Any]:
        service = self.service()
        if palm:
            outcome = service.enroll_palm(user_name, admin=admin, timeout=timeout)
        elif single:
            outcome = service.enroll_face_single(user_name, admin=admin, timeout=timeout)
        else:
            outcome = service.enroll_face(user_name, admin=admin, timeout=timeout)
        return outcome.to_dict()

    def users(self) -> List[Dict[str, Any]]:
        return [record.to_dict() for record in self.service().users()]

    def health(self, probe: bool = True) -> Dict[str, Any]:
        if self._service is None:
            return {'connected': False, 'port': self.settings.port, 'probe': dict(self._probe)}
        return self._service.health(probe=probe)

    def close(self) -> None:
        with self._service_lock:
            if self._service is not None:
                self._service.stop()
                self._service = None

    def __enter__(self) -> 'X2000DeviceAdapter':
        self.service()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
