"""部署服务解析与一致性校验。

不再用“一体化 / 分离式”描述部署，而用本机启用的服务组合：

- ``services = cloud``：只跑全局后台、主库、同步接收，没有终端 UI。
- ``services = edge``：只跑终端 + 本地后台 + 本地库，可离线自治。
- ``services = cloud,edge``：同一台机器兼任两者，云端调用走回环。
- 混合：主机器 ``cloud,edge``，额外边缘机器 ``edge``；全局云端始终只有一个。

``topology`` 仅作为旧配置的兼容字段保留，不再决定启动形态。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Dict, List

TRUE_VALUES = {'1', 'true', 'yes', 'on'}
OPERATION_MODES = {'offline', 'online'}
NETWORK_SCOPES = {'lan', 'public'}
SERVICES = {'cloud', 'edge'}


def _value(section: Dict[str, Any], key: str, default: str = '') -> str:
    return str(section.get(key, default) or default).strip()


def _as_bool(value: Any) -> bool:
    return str(value).strip().lower() in TRUE_VALUES


def _parse_services(deployment: Dict[str, Any], cloud_enabled: bool,
                    topology: str) -> List[str]:
    raw = _value(deployment, 'services')
    if raw:
        return sorted({s.strip().lower() for s in raw.split(',') if s.strip()})
    # 旧配置兼容：有云端开关/分离拓扑时按“边缘”理解；否则同机两者都开
    if topology == 'separated' or cloud_enabled:
        return ['edge']
    return ['cloud', 'edge']


@dataclass(frozen=True)
class DeploymentProfile:
    operation_mode: str
    network_scope: str
    services: List[str]
    topology: str  # 兼容字段：both/edge/cloud，不再驱动启动
    cloud_enabled: bool
    public_base_url: str
    sync_endpoint: str
    storage: str
    capabilities: List[str]
    warnings: List[str]
    errors: List[str]

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def has_cloud(self) -> bool:
        return 'cloud' in self.services

    @property
    def has_edge(self) -> bool:
        return 'edge' in self.services

    def to_dict(self) -> Dict[str, Any]:
        return {
            'ok': self.ok,
            'operation_mode': self.operation_mode,
            'network_scope': self.network_scope,
            'services': self.services,
            'topology': self.topology,
            'cloud_enabled': self.cloud_enabled,
            'public_base_url': self.public_base_url,
            'sync_endpoint': self.sync_endpoint,
            'storage': self.storage,
            'capabilities': self.capabilities,
            'warnings': self.warnings,
            'errors': self.errors,
        }

    @classmethod
    def from_config(cls, config_manager: Any) -> 'DeploymentProfile':
        deployment = dict(config_manager.get_section('Deployment') or {})
        general = dict(config_manager.get_section('General') or {})
        web = dict(config_manager.get_section('WebAdmin') or {})
        cloud = dict(config_manager.get_section('Cloud') or {})
        sync = dict(config_manager.get_section('Sync') or {})

        errors: List[str] = []
        warnings: List[str] = []
        cloud_enabled = _as_bool(_value(cloud, 'enabled', 'false'))

        operation_mode = _value(deployment, 'operation_mode') or _value(general, 'networkmode', 'online')
        operation_mode = operation_mode.lower()
        if operation_mode not in OPERATION_MODES:
            errors.append(f'operation_mode 只能是 offline/online，当前为 {operation_mode}')

        network_scope = _value(deployment, 'network_scope') or (
            'public' if _value(web, 'protocol', 'http').lower() == 'https' else 'lan'
        )
        network_scope = network_scope.lower()
        if network_scope not in NETWORK_SCOPES:
            errors.append(f'network_scope 只能是 lan/public，当前为 {network_scope}')

        legacy_topology = _value(deployment, 'topology', '').lower()
        services = _parse_services(deployment, cloud_enabled, legacy_topology)
        env_services = str(os.environ.get('CAOS_NODE_SERVICES') or '').strip()
        if env_services:
            env_roles = [s.strip().lower() for s in env_services.split(',') if s.strip()]
            if set(env_roles) & SERVICES:
                services = [r for r in env_roles if r in SERVICES]
        if not services:
            errors.append('[Deployment] services 不能为空，可选 cloud / edge / cloud,edge')
        unknown = set(services) - SERVICES
        if unknown:
            errors.append(f'[Deployment] services 含未知服务：{",".join(sorted(unknown))}')
        if 'cloud' in services and 'edge' in services:
            topology = 'both'
        elif 'cloud' in services:
            topology = 'cloud'
        elif 'edge' in services:
            topology = 'edge'
        else:
            topology = ''

        # 纯边缘节点的边缘同步参数写在 edge.ini 中（Web 子进程读 cloud.ini）
        sync_eff = dict(sync)
        if 'edge' in services and 'cloud' not in services:
            try:
                from managers import edge_sync_config_manager
                ecm = edge_sync_config_manager(config_manager)
                if ecm is not config_manager:
                    for k, v in (ecm.get_section('Sync') or {}).items():
                        if str(v or '').strip():
                            sync_eff[str(k)] = str(v)
                    if 'enabled' in (ecm.get_section('Cloud') or {}):
                        cloud_enabled = _as_bool(
                            (ecm.get_section('Cloud') or {}).get('enabled'))
            except Exception:
                pass

        public_base_url = _value(deployment, 'public_base_url') or _value(web, 'public_base_url')
        sync_endpoint = _value(sync_eff, 'endpoint')
        protocol = _value(web, 'protocol', 'http').lower()
        token = _value(web, 'token')
        cors_origins = _value(web, 'cors_origins')

        # 跨拓扑安全体检提示（只告警不阻断启动）
        try:
            from urllib.parse import urlsplit
            ep_host = (urlsplit(sync_endpoint).hostname or '').strip().lower() if sync_endpoint else ''
            is_loopback_ep = ep_host in ('127.0.0.1', 'localhost', '0.0.0.0', '::1', '')
            if 'cloud' in services and sync_endpoint and not is_loopback_ep:
                warnings.append(
                    '本机含 cloud 角色但 [Sync] endpoint 指向外部非回环地址：全局只支持单一云端权威，'
                    '请勿与另一台云端互相配置 endpoint 形成交叉双主同步（多主并发写无全局仲裁，风险极高）'
                )
            if 'edge' in services and 'cloud' not in services and sync_endpoint and not is_loopback_ep:
                dev_id = _value(sync_eff, 'device_id')
                if not dev_id or dev_id in ('caos-terminal-01', 'EDGE-KIOSK-01'):
                    warnings.append(
                        f'多边缘接入同一云端时 [Sync] device_id 必须各机唯一（当前为 "{dev_id or "未配置"}"，'
                        '默认设备号会导致多边缘互相覆盖配置、拉错命令队列）'
                    )
                if sync_endpoint.startswith('http://'):
                    warnings.append(
                        '跨机同步使用明文 http://：虽然 V2 签名已防篡改与重放，但报文载荷与 Bearer 头仍可能被链路窃听，'
                        '建议在云端前置 HTTPS 反代并将边缘 Sync.endpoint 配为 https://'
                    )
        except Exception:
            pass

        if operation_mode == 'offline' and network_scope == 'public':
            errors.append('离线模式不能同时声明为公网模式；公网访问需要在线服务')
        if network_scope == 'public':
            if protocol != 'https':
                errors.append('公网模式要求 [WebAdmin] protocol=https，并由反向代理配置 TLS')
            if not public_base_url:
                errors.append('公网模式需要配置 public_base_url，例如 https://guard.example.com')
            elif not public_base_url.lower().startswith('https://'):
                errors.append('public_base_url 必须以 https:// 开头')
            if token in {'change-me-to-a-long-random-token', 'change-me'}:
                errors.append('公网模式仍在使用默认管理 token')
            if not cors_origins:
                warnings.append('未配置 cors_origins：同源 PWA 可用，跨域 Web 应用将无法访问 API')
        elif operation_mode == 'online' and protocol == 'https':
            warnings.append('局域网 HTTPS 需确保终端信任证书，否则移动端可能拦截请求')

        # 只有“边缘服务”需要主动向云端同步；纯云端不要求配置 Sync.endpoint。
        if 'edge' in services and cloud_enabled:
            if not sync_endpoint:
                errors.append('边缘服务启用云端同步时需要配置 [Sync] endpoint')
            if not _value(sync_eff, 'secret'):
                errors.append('边缘服务启用云端同步时需要配置 [Sync] secret 用于 HMAC 签名')
            if network_scope == 'public' and sync_endpoint.startswith('http://'):
                errors.append('公网同步的 Sync.endpoint 必须使用 HTTPS')
        elif 'edge' in services and not sync_endpoint:
            warnings.append('边缘服务未配置同步端点：按单机离线运行，事件只进本地 outbox')
        if 'cloud' in services and 'edge' not in services:
            warnings.append('纯云端服务没有本地采集和识别能力，需要至少一个边缘节点接入')

        if operation_mode == 'offline':
            warnings.append('离线模式依赖本地缓存和 outbox，恢复网络后需执行同步对账')
        if not cloud_enabled and token in {'change-me-to-a-long-random-token', 'change-me'}:
            warnings.append('当前仍使用默认管理 token，接入网络前应替换')

        if 'cloud' in services:
            storage = '云端数据库/对象存储为全局视图；边缘 SQLite 为本地权威'
        else:
            storage = '本地 SQLite + 本地文件目录为权威库'
        capabilities = ['local_quality_gate', 'encrypted_template_store', 'sync_outbox']
        if 'edge' in services:
            capabilities += ['local_ui', 'local_web', 'offline_identify', 'local_cache']
            if cloud_enabled:
                capabilities += ['recoverable_sync', 'edge_cache']
        if 'cloud' in services:
            capabilities += ['cloud_authority', 'hmac_sync', 'mobile_access']
        if operation_mode == 'online':
            capabilities += ['online_sync']
        if network_scope == 'public':
            capabilities += ['tls', 'public_pwa']

        return cls(
            operation_mode=operation_mode,
            network_scope=network_scope,
            services=services,
            topology=topology,
            cloud_enabled=cloud_enabled,
            public_base_url=public_base_url,
            sync_endpoint=sync_endpoint,
            storage=storage,
            capabilities=sorted(set(capabilities)),
            warnings=warnings,
            errors=errors,
        )


if __name__ == '__main__':
    import json
    from managers import ConfigManager
    from config_paths import node_config_path

    current = DeploymentProfile.from_config(ConfigManager(str(node_config_path())))
    print(json.dumps(current.to_dict(), ensure_ascii=False, indent=2))
    raise SystemExit(0 if current.ok else 1)
