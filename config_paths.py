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
        'cooldown': '3.0',
        'device_id': 'caos-terminal-01',
        'company': 'Caos BioGuard',
        'admin_pin': '',
    },
    'UI': {'theme': 'obsidian', 'app': 'terminal'},
    'Camera': {
        'backend': 'auto',
        'index': '0',
        'width': '1280',
        'height': '720',
        'color': 'auto',
        'fourcc': 'MJPG',
        'pipeline': '',
    },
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
    'WebAdmin': {'host': '0.0.0.0', 'port': '6100', 'protocol': 'http'},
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


def ensure_runtime_configs() -> None:
    """保证 edge.ini / cloud.ini 存在；首次运行直接生成，不写 config.ini。

    只有两份文件都不存在、且现场还留着旧 config.ini 时，才做一次迁移拆分。
    """
    edge = edge_config_path()
    cloud = cloud_config_path()
    if edge.exists() and cloud.exists():
        return

    legacy = ROOT / 'config.ini'
    if not edge.exists() and not cloud.exists() and legacy.exists():
        try:
            from deploy.split_config import split
            split(legacy, edge, cloud, force=False)
            return
        except SystemExit:
            pass

    secret = _read_secret(edge) or _read_secret(cloud) or secrets.token_hex(24)
    encryption_key = (
        base64.b64encode(secrets.token_bytes(32)).decode('ascii'))

    if not edge.exists():
        sections = {name: dict(values) for name, values in EDGE_SECTIONS.items()}
        sections.setdefault('Security', {})['encryptionkey'] = encryption_key
        sections.setdefault('Sync', {})['secret'] = secret
        _write(edge, sections)

    if not cloud.exists():
        sections = {name: dict(values) for name, values in CLOUD_SECTIONS.items()}
        sections.setdefault('Security', {})['encryptionkey'] = encryption_key
        sections['Security']['flask_secret_key'] = secrets.token_hex(32)
        sections.setdefault('Sync', {})['secret'] = secret
        _write(cloud, sections)
