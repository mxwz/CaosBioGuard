"""生物特征/同步 SQLite 存储路径解析。

支持通过 ``CAOS_DATA_DIR`` 指定数据目录根（用于测试隔离、容器卷挂载）；
未设置该环境变量时 100% 保持原路径，生产行为零变化。
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DD_DIR = PROJECT_ROOT / 'dd'


def data_dir() -> Path:
    """返回默认数据目录：``CAOS_DATA_DIR`` 非空时用它，否则返回项目根下 ``dd/``。"""
    env_dir = os.environ.get('CAOS_DATA_DIR', '').strip()
    return Path(env_dir) if env_dir else DEFAULT_DD_DIR


def resolve_store_db_path(db_path: str) -> str:
    """仅在显式设置 ``CAOS_DATA_DIR`` 时把默认 ``dd/`` 下的库文件重定向过去。

    传入显式自定义目录（非项目默认 ``dd/`` 目录）的绝对路径原样保留，
    避免把单测自行指定的临时库再次改写。
    """
    env_dir = os.environ.get('CAOS_DATA_DIR', '').strip()
    if not env_dir or not db_path:
        return db_path
    raw = Path(str(db_path))
    target_root = Path(env_dir)
    if raw.is_absolute():
        try:
            raw.resolve().relative_to(DEFAULT_DD_DIR.resolve())
            return str(target_root / raw.name)
        except (ValueError, OSError):
            return str(db_path)
    clean = [p for p in raw.parts if p != '.']
    if clean and clean[0] == 'dd':
        return str(target_root / raw.name)
    return str(db_path)
