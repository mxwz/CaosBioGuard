"""推理负载参数：按硬件给出线程数上限/推荐值，并解析最终生效值。

ONNX Runtime 默认按物理核数开 intra-op 线程且允许自旋等待（busy-wait）：
即使没有推理任务，线程也会空转抢 CPU，4 核边缘盒子上会把整机吃满，
连带 Web 后台点击变慢。因此统一在这里决定线程数：

优先级：环境变量 ``CAOS_ORT_THREADS`` > 端侧配置 ``[Kiosk] ort_threads`` > 自动推荐值。
``ort_threads = 0`` 表示自动（用推荐值）。
"""
from __future__ import annotations

import configparser
import os
from pathlib import Path


def cpu_cores() -> int:
    return max(1, os.cpu_count() or 1)


def thread_limits() -> tuple[int, int, int]:
    """返回 (核数, 线程上限, 推荐线程数)。

    上限不超过核数；推荐值留出一半核给 UI/Web/采集，最少 1 个，最多 2 个。
    """
    cores = cpu_cores()
    max_threads = cores
    recommended = max(1, min(2, cores // 2 or 1))
    return cores, max_threads, recommended


def _edge_config_file() -> Path | None:
    """找端侧配置文件，不创建、不写盘。"""
    candidates = []
    env = os.environ.get('CAOS_EDGE_CONFIG', '').strip()
    if env:
        candidates.append(Path(env))
    try:
        from config_paths import edge_config_path  # 延迟导入，避免循环依赖
        candidates.append(Path(edge_config_path()))
    except Exception:
        pass
    candidates.append(Path(__file__).resolve().parent / 'edge.ini')
    for path in candidates:
        if path.exists():
            return path
    return None


def configured_threads() -> int:
    """读取 ``[Kiosk] ort_threads``；0 或读不到都表示自动。"""
    path = _edge_config_file()
    if not path:
        return 0
    parser = configparser.ConfigParser()
    try:
        parser.read(path, encoding='utf-8')
        return int(float(parser.get('Kiosk', 'ort_threads', fallback='0') or 0))
    except Exception:
        return 0


def resolve_ort_threads() -> int:
    """最终生效的 ORT intra-op 线程数。"""
    env = os.environ.get('CAOS_ORT_THREADS', '').strip()
    if env.isdigit() and int(env) > 0:
        return int(env)
    _, max_threads, recommended = thread_limits()
    value = configured_threads()
    if value <= 0:
        return recommended
    return max(1, min(value, max_threads))
