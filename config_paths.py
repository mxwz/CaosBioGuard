"""配置文件路径：边缘 edge.ini、云端 cloud.ini 物理分开。

两份文件都不存在时，首次运行会直接生成；不再回退 config.ini。
旧现场可以用 deploy/split_config.py 从 config.ini 迁移一次。
"""

from __future__ import annotations

import base64
import configparser
import os
import secrets
from pathlib import Path
from typing import Dict

ROOT = Path(__file__).resolve().parent

EDGE_SECTIONS: Dict[str, Dict[str, str]] = {
    'General': {'Mode': 'Test', 'StartMode': 'Sync'},
    'Cloud': {'enabled': 'false'},
    'Deployment': {
        'operation_mode': 'online',
        'network_scope': 'lan',
        'services': 'cloud,edge',
    },
    'Kiosk': {
        'camera_index': '0',
        'fullscreen': '1',
        'threshold': '0.40',
        'liveness_mode': 'strict',
        'liveness_threshold': '0.60',
        'infer_fps': '0',
        'ort_threads': '0',
        'cooldown': '3.0',
        'device_id': 'caos-terminal-01',
        'company': 'Caos BioGuard',
        'admin_pin': '',
    },
    'UI': {'theme': 'obsidian', 'app': 'terminal',
           'cursor_hide_timeout_ms': '5000'},
    'Camera': {
        'backend': 'auto',
        'index': '0',
        'width': '1280',
        'height': '720',
        'color': 'auto',
        'fourcc': 'MJPG',
        'pipeline': '',
    },
    # 拔插式指纹采集器：collectors 为 JSON 数组，selected 为选用的采集器 id（空=自动）
    'Fingerprint': {'collectors': '[]', 'selected': ''},
    'Startup': {'autostart': '0', 'force_fullscreen': '1'},
    'Terminal': {
        'layout': 'auto',
        'exposure': 'hidden',
        'entry': 'corner',
        'entry_gesture': 'longpress',
        'admin_pin': '',
        'purpose': 'access',
    },
    'Sync': {
        'endpoint': 'http://127.0.0.1:6100/api/sync/events',
        'device_id': 'caos-terminal-01',
        'bound': 'false',
    },
}

CLOUD_SECTIONS: Dict[str, Dict[str, str]] = {
    'General': {'Mode': 'Test', 'StartMode': 'Sync'},
    'Cloud': {'enabled': 'false'},
    'MySQL': {'host': '', 'port': '3306', 'user': '', 'password': '', 'database': ''},
    'S3': {'endpoint': '', 'bucket': '', 'access_key': '', 'secret_key': ''},
    'WebAdmin': {'host': '0.0.0.0', 'port': '6100', 'protocol': 'http', 'debug': '0'},
    'Deployment': {
        'operation_mode': 'online',
        'network_scope': 'lan',
        'services': 'cloud,edge',
    },
    'Templates': {},
    'Enums': {},
}


def edge_config_path() -> Path:
    env = os.environ.get('CAOS_EDGE_CONFIG', '').strip()
    if env:
        return Path(env)
    return ROOT / 'edge.ini'


def cloud_config_path() -> Path:
    env = os.environ.get('CAOS_CONFIG_PATH', '').strip()
    if env:
        return Path(env)
    return ROOT / 'cloud.ini'


def node_config_path() -> Path:
    """启动器/部署校验看的节点配置：优先 edge.ini，纯云端机器读 cloud.ini。"""
    env = os.environ.get('CAOS_NODE_CONFIG', '').strip()
    if env:
        return Path(env)
    edge = ROOT / 'edge.ini'
    if edge.exists():
        return edge
    return ROOT / 'cloud.ini'


def _write(path: Path, sections: Dict[str, Dict[str, str]]) -> None:
    parser = configparser.ConfigParser()
    for section, values in sections.items():
        parser[section] = values
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        parser.write(fh)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _read_secret(path: Path) -> str:
    if not path.exists():
        return ''
    parser = configparser.ConfigParser()
    parser.read(path, encoding='utf-8')
    return str(parser.get('Sync', 'secret', fallback='')).strip()


def _read_value(path: Path, section: str, key: str) -> str:
    if not path.exists():
        return ''
    parser = configparser.ConfigParser()
    parser.read(path, encoding='utf-8')
    return str(parser.get(section, key, fallback='') or '').strip()


def _update_atomic(path: Path, updates: Dict[str, Dict[str, str]]) -> bool:
    """保留原有所有节/键，原子更新指定键；无变化不写盘。"""
    if not path.exists():
        return False
    parser = configparser.ConfigParser()
    parser.read(path, encoding='utf-8')
    changed = False
    for section, pairs in updates.items():
        for key, value in pairs.items():
            value = str(value or '')
            if not value:
                continue
            cur = parser.get(section, key, fallback=None) if section in parser else None
            if cur != value:
                if section not in parser:
                    parser.add_section(section)
                parser.set(section, key, value)
                changed = True
    if not changed:
        return False
    tmp = path.with_suffix(path.suffix + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as fh:
        parser.write(fh)
    tmp.replace(path)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return True


def ensure_runtime_configs() -> None:
    """保证 edge.ini / cloud.ini 存在且同机密钥一致；首次运行直接生成，不读 config.ini。

    关键安全约束：Qt 终端读 ``edge.ini``，本机 Web 子进程读 ``cloud.ini``，两者共用
    ``biometrics.db``。因此 ``encryptionkey`` 绝不能各生成一把随机密钥（否则 Qt 写的加密
    模板在 Web 端无法解密），必须沿用已有文件密钥并在同机节点上对齐为同一把钥匙。
    """
    edge = edge_config_path()
    cloud = cloud_config_path()
    # 仅当两份 ini 在同一目录（同机配对配置）时才互相继承/收敛，避免把两个无关节点配置混绑
    paired = (edge.resolve().parent == cloud.resolve().parent)

    secret = _read_secret(edge) or _read_secret(cloud) or secrets.token_hex(24)
    inherited_enc = (
        (_read_value(edge, 'Security', 'encryptionkey') or
         _read_value(cloud, 'Security', 'encryptionkey')) if paired else ''
    )
    encryption_key = (
        inherited_enc or base64.b64encode(secrets.token_bytes(32)).decode('ascii'))

    if not edge.exists():
        sections = {name: dict(values) for name, values in EDGE_SECTIONS.items()}
        sections.setdefault('Security', {})['encryptionkey'] = encryption_key
        sections.setdefault('Sync', {})['secret'] = secret
        cloud_token = _read_value(cloud, 'WebAdmin', 'token') if paired else ''
        if cloud_token:
            sections['Sync']['token'] = cloud_token
        _write(edge, sections)

    if not cloud.exists():
        sections = {name: dict(values) for name, values in CLOUD_SECTIONS.items()}
        sections.setdefault('Security', {})['encryptionkey'] = encryption_key
        sections['Security']['flask_secret_key'] = (
            _read_value(edge, 'Security', 'flask_secret_key')
            or secrets.token_hex(32))
        sections.setdefault('Sync', {})['secret'] = secret
        # 若本机是纯 edge 节点，本地 Web 也是边缘本地后台而非全局云权威，角色跟随 edge.ini
        if paired:
            edge_services = _read_value(edge, 'Deployment', 'services')
            if edge_services:
                sections.setdefault('Deployment', {})['services'] = edge_services
        _write(cloud, sections)

    if not paired or not (edge.exists() and cloud.exists()):
        return

    # 两文件均已存在：含 edge 角色的同机节点，以 edge.ini 的 encryptionkey 为准对齐 Web 端；
    # 空缺 token 互补（仅填空缺，绝不覆盖非空自定义 token）。
    edge_services = _read_value(edge, 'Deployment', 'services') or 'cloud,edge'
    has_edge = 'edge' in {s.strip().lower() for s in edge_services.split(',') if s.strip()}
    edge_enc = _read_value(edge, 'Security', 'encryptionkey')
    cloud_enc = _read_value(cloud, 'Security', 'encryptionkey')
    if has_edge and edge_enc and cloud_enc and edge_enc != cloud_enc:
        _update_atomic(cloud, {'Security': {'encryptionkey': edge_enc}})

    edge_token = _read_value(edge, 'Sync', 'token')
    cloud_token = _read_value(cloud, 'WebAdmin', 'token')
    if cloud_token and not edge_token:
        _update_atomic(edge, {'Sync': {'token': cloud_token}})
    elif edge_token and not cloud_token:
        _update_atomic(cloud, {'WebAdmin': {'token': edge_token}})
