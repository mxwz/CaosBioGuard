"""配置文件路径：边缘 edge.ini、云端 cloud.ini 物理分开。

旧现场只有 config.ini 时回退到它，升级不中断；拆分完成后运行期不再写旧文件。
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def edge_config_path() -> Path:
    env = os.environ.get('CAOS_EDGE_CONFIG', '').strip()
    if env:
        return Path(env)
    edge = ROOT / 'edge.ini'
    return edge if edge.exists() else ROOT / 'config.ini'


def cloud_config_path() -> Path:
    env = os.environ.get('CAOS_CONFIG_PATH', '').strip()
    if env:
        return Path(env)
    cloud = ROOT / 'cloud.ini'
    return cloud if cloud.exists() else ROOT / 'config.ini'


def node_config_path() -> Path:
    """启动器/部署校验看的节点配置：services 在 edge.ini（同机也代表本机）。"""
    env = os.environ.get('CAOS_NODE_CONFIG', '').strip()
    if env:
        return Path(env)
    edge = ROOT / 'edge.ini'
    return edge if edge.exists() else ROOT / 'config.ini'
