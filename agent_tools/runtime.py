"""运行时参数：默认值、可调范围与 ``min <= default <= max`` 校验。

这些参数由管理员在「Agent 中心 → 运行参数」里修改，持久化到
``web_admin/data/agents.db`` 的 ``agency_settings`` 表；子 Agent 循环、
主 Agent 编排和 AI 助手对话都从这里读取，不再散落成代码常量。

每个参数保留三个可编辑值：
- ``default``：未单独配置时使用的值；
- ``min`` / ``max``：管理员允许的范围，子 Agent 的单体配置会被夹在范围内。

``abs_min`` / ``abs_max`` 是代码级安全兜底，防止误填出极端值；正常管理
不需要改它们，也不在页面上暴露。
"""
from __future__ import annotations

from typing import Any, Dict

SPECS: Dict[str, Dict[str, Any]] = {
    'loop_max_rounds': {
        'label': '子 Agent 最大思考轮数', 'unit': '轮',
        'default': 4, 'min': 1, 'max': 12, 'abs_min': 1, 'abs_max': 100,
    },
    'loop_max_tool_calls': {
        'label': '子 Agent 最多工具调用', 'unit': '次',
        'default': 12, 'min': 1, 'max': 60, 'abs_min': 1, 'abs_max': 500,
    },
    'loop_timeout_seconds': {
        'label': '子 Agent 单次运行超时', 'unit': '秒',
        'default': 90, 'min': 10, 'max': 600, 'abs_min': 1, 'abs_max': 86400,
    },
    'tool_heartbeat_seconds': {
        'label': '工具心跳间隔', 'unit': '秒',
        'default': 15, 'min': 5, 'max': 120, 'abs_min': 1, 'abs_max': 600,
    },
    'tool_wait_max_seconds': {
        'label': '单次工具最长等待', 'unit': '秒',
        'default': 60, 'min': 1, 'max': 60, 'abs_min': 1, 'abs_max': 600,
    },
    'context_max_chars': {
        'label': '子 Agent 回填上下文预算', 'unit': '字符',
        'default': 30000, 'min': 4000, 'max': 200000, 'abs_min': 1000, 'abs_max': 1000000,
    },
    'tool_result_chars': {
        'label': '子 Agent 单个工具结果上限', 'unit': '字符',
        'default': 8000, 'min': 1000, 'max': 50000, 'abs_min': 200, 'abs_max': 200000,
    },
    'tool_compact_chars': {
        'label': '上下文压缩时单条工具结果', 'unit': '字符',
        'default': 2000, 'min': 200, 'max': 20000, 'abs_min': 100, 'abs_max': 100000,
    },
    'trace_chars': {
        'label': '执行轨迹展示上限', 'unit': '字符',
        'default': 4000, 'min': 500, 'max': 20000, 'abs_min': 100, 'abs_max': 100000,
    },
    'plan_max_steps': {
        'label': '主 Agent 最多拆分子任务', 'unit': '个',
        'default': 3, 'min': 1, 'max': 5, 'abs_min': 1, 'abs_max': 20,
    },
    'plan_parallel_workers': {
        'label': '只读并行最大并发', 'unit': '个',
        'default': 3, 'min': 1, 'max': 5, 'abs_min': 1, 'abs_max': 20,
    },
    'chat_max_rounds': {
        'label': '对话助手最大思考轮数', 'unit': '轮',
        'default': 6, 'min': 1, 'max': 30, 'abs_min': 1, 'abs_max': 100,
    },
    'chat_history_chars': {
        'label': '对话历史字符预算', 'unit': '字符',
        'default': 30000, 'min': 5000, 'max': 200000, 'abs_min': 1000, 'abs_max': 1000000,
    },
    'chat_tool_result_chars': {
        'label': '对话工具结果上限', 'unit': '字符',
        'default': 8000, 'min': 1000, 'max': 50000, 'abs_min': 200, 'abs_max': 200000,
    },
    'chat_preview_chars': {
        'label': '工具结果预览字符', 'unit': '字符',
        'default': 600, 'min': 100, 'max': 5000, 'abs_min': 50, 'abs_max': 20000,
    },
    'chat_max_images': {
        'label': '单条消息最多图片', 'unit': '张',
        'default': 3, 'min': 0, 'max': 10, 'abs_min': 0, 'abs_max': 20,
    },
}


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def default_runtime() -> Dict[str, Dict[str, Any]]:
    return {key: dict(spec) for key, spec in SPECS.items()}


def normalize_runtime(raw: Any) -> Dict[str, Dict[str, Any]]:
    """把 DB / API 里的半结构化配置规范成完整 specs；非法值回退默认。"""
    data = raw if isinstance(raw, dict) else {}
    result: Dict[str, Dict[str, Any]] = {}
    for key, spec in SPECS.items():
        item = data.get(key)
        if isinstance(item, dict):
            entry = {
                'label': spec['label'],
                'unit': spec['unit'],
                'abs_min': spec['abs_min'],
                'abs_max': spec['abs_max'],
                'default': _as_int(item.get('default'), spec['default']),
                'min': _as_int(item.get('min'), spec['min']),
                'max': _as_int(item.get('max'), spec['max']),
            }
        elif item is not None:
            entry = {
                **spec,
                'default': _as_int(item, spec['default']),
            }
        else:
            entry = dict(spec)
        entry['min'] = max(spec['abs_min'], min(spec['abs_max'], entry['min']))
        entry['max'] = max(spec['abs_min'], min(spec['abs_max'], entry['max']))
        if entry['min'] > entry['max']:
            entry['min'], entry['max'] = spec['min'], spec['max']
        entry['default'] = max(entry['min'], min(entry['max'], entry['default']))
        result[key] = entry
    return result


def validate_runtime(payload: Any) -> Dict[str, Dict[str, Any]]:
    """严格校验管理员提交值；范围倒置时抛出 ValueError。"""
    if not isinstance(payload, dict):
        raise ValueError('运行参数必须是对象')
    for key, spec in SPECS.items():
        raw = payload.get(key)
        if not isinstance(raw, dict):
            continue
        minimum = _as_int(raw.get('min'), spec['min'])
        maximum = _as_int(raw.get('max'), spec['max'])
        default = _as_int(raw.get('default'), spec['default'])
        if minimum < spec['abs_min'] or maximum > spec['abs_max']:
            raise ValueError(
                f'{spec["label"]}：允许范围必须在 {spec["abs_min"]}–{spec["abs_max"]} 内'
            )
        if minimum > maximum:
            raise ValueError(f'{spec["label"]}：最小值不能大于最大值')
        if not (minimum <= default <= maximum):
            raise ValueError(f'{spec["label"]}：默认值必须在最小值与最大值之间')
    return normalize_runtime(payload)


def effective_value(runtime: Dict[str, Dict[str, Any]], key: str) -> int:
    spec = (runtime or {}).get(key) or SPECS.get(key) or {}
    return _as_int(spec.get('default'), _as_int(SPECS.get(key, {}).get('default'), 0))


def clamp_value(runtime: Dict[str, Dict[str, Any]], key: str, value: Any) -> int:
    spec = (runtime or {}).get(key) or SPECS.get(key) or {}
    minimum = _as_int(spec.get('min'), _as_int(SPECS.get(key, {}).get('min'), 0))
    maximum = _as_int(spec.get('max'), _as_int(SPECS.get(key, {}).get('max'), minimum))
    return max(minimum, min(maximum, _as_int(value, effective_value(runtime, key))))


def public_runtime(runtime: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """返回可安全暴露给页面的字段（不含代码级 abs 兜底）。"""
    result = {}
    for key in SPECS:
        spec = runtime.get(key) or SPECS[key]
        result[key] = {
            'label': spec['label'],
            'unit': spec['unit'],
            'default': spec['default'],
            'min': spec['min'],
            'max': spec['max'],
        }
    return result


def storage_payload(runtime: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    """只持久化三个可编辑值。"""
    return {
        key: {
            'default': int(spec['default']),
            'min': int(spec['min']),
            'max': int(spec['max']),
        }
        for key, spec in runtime.items()
    }