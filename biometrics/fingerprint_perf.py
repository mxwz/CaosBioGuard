"""指纹性能优化配置（``[Biometrics]`` 段，默认启用优化方法）。

配置项（全部可选，缺省即默认优化值）::

    [Biometrics]
    fingerprint_fast_quality = true   # 质量门控 + 模板提取共用一次预处理/增强/细节点计算
    fingerprint_fast_compare = true   # 第二阶段细节点配对改用 NumPy 精确向量化（非近似）
    fingerprint_watch_release_sec = 0.5  # --watch 采到后等手指离开的防抖等待（秒），0 关闭

安全回退：将某项显式设为 false / 0 即恢复原有实现路径；向量化保持与旧实现相同的最佳平移、
严格阈值、首次最小距离平局规则，不引入近似检索或降低质量阈值。
"""
from __future__ import annotations

from typing import Any, Dict


DEFAULTS: Dict[str, Any] = {
    'fingerprint_fast_quality': True,
    'fingerprint_fast_compare': True,
    'fingerprint_watch_release_sec': 0.5,
    'fingerprint_task_priority': True,
}


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in ('1', 'true', 'yes', 'on', 'enable', 'enabled'):
        return True
    if s in ('0', 'false', 'no', 'off', 'disable', 'disabled'):
        return False
    return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def load_perf_config(config_manager: Any = None) -> Dict[str, Any]:
    """读取 ``[Biometrics]`` 下的指纹性能配置并钳制范围；任何异常都回退默认值。"""
    out = dict(DEFAULTS)
    if config_manager is None:
        return out
    sec: Dict[str, Any] = {}
    try:
        if hasattr(config_manager, 'get_section'):
            sec = dict(config_manager.get_section('Biometrics') or {})
    except Exception:
        sec = {}
    low = {str(k).strip().lower(): v for k, v in sec.items()}
    if 'fingerprint_fast_quality' in low:
        out['fingerprint_fast_quality'] = _as_bool(low.get('fingerprint_fast_quality'), True)
    if 'fingerprint_fast_compare' in low:
        out['fingerprint_fast_compare'] = _as_bool(low.get('fingerprint_fast_compare'), True)
    if 'fingerprint_task_priority' in low:
        out['fingerprint_task_priority'] = _as_bool(low.get('fingerprint_task_priority'), True)
    if 'fingerprint_watch_release_sec' in low:
        try:
            val = _as_float(low.get('fingerprint_watch_release_sec'), 0.5)
        except Exception:
            val = 0.5
        out['fingerprint_watch_release_sec'] = max(0.0, min(10.0, val))
    return out


def fetch_watch_release_sec(config_manager: Any = None) -> float:
    return float(load_perf_config(config_manager).get('fingerprint_watch_release_sec', 0.5))
