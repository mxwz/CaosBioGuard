"""注意力打分：决定一个事件「多值得上心」。

显著度是纯函数，输入事件、基线、重复次数与配置，输出 0–1 分数和可解释的分量。
没有黑盒：账本里会原样保存每个分量，管理员能看到「为什么它这次上心了」。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from .events import MindEvent, risk_for

DEFAULT_WEIGHTS: Dict[str, float] = {
    'surprise': 0.30,   # 与时段基线的偏差
    'rareness': 0.20,   # 这类事件在该节点有多罕见
    'risk': 0.30,       # 事件族风险权重
    'novelty': 0.20,    # 是否第一次见
}
DEFAULT_THRESHOLDS: Dict[str, float] = {
    'deliberate': 0.55,
    'archive': 0.25,
}
DEFAULT_GOAL_RELEVANCE = 0.5
HABITUATION_WINDOW_SECONDS = 600
HABITUATION_STRENGTH = 0.6
FEEDBACK_STEP = 0.15


@dataclass
class SalienceResult:
    score: float
    components: Dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {'score': self.score, 'components': dict(self.components)}


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def feedback_multiplier(bias: Optional[Dict[str, Any]]) -> float:
    """管理员反馈偏置：重要 +0.15/次，不重要 -0.15/次，限制在 0.5–1.5。"""
    data = bias if isinstance(bias, dict) else {}
    try:
        important = float(data.get('important') or 0)
        not_important = float(data.get('not_important') or 0)
    except (TypeError, ValueError):
        important = not_important = 0.0
    return _clamp(1.0 + FEEDBACK_STEP * (important - not_important), 0.5, 1.5)


def compute_salience(event: MindEvent, *,
                     baseline: Optional[Dict[str, Any]] = None,
                     repeats: int = 0,
                     weights: Optional[Dict[str, Any]] = None,
                     risk_overrides: Optional[Dict[str, Any]] = None,
                     feedback_bias: Optional[Dict[str, Any]] = None,
                     goal_relevance: float = DEFAULT_GOAL_RELEVANCE) -> SalienceResult:
    """计算显著度。

    公式::

        base     = w1·surprise + w2·rareness + w3·risk + w4·novelty
        salience = clamp(base × (0.6 + 0.4·goal_relevance) × habituation × feedback)
    """
    base_data = baseline if isinstance(baseline, dict) else {}
    try:
        total = max(0, int(base_data.get('total') or 0))
    except (TypeError, ValueError):
        total = 0
    hours = base_data.get('hours')
    if not isinstance(hours, (list, tuple)) or len(hours) != 24:
        hours = [0] * 24
    hour = time.localtime(event.ts).tm_hour
    try:
        hour_count = max(0, int(hours[hour] or 0))
    except (TypeError, ValueError):
        hour_count = 0

    # 无基线 = 完全没预料到（1.0）；否则按「此时段占比」衡量意外程度
    surprise = 1.0 if total <= 0 else _clamp(1.0 - (hour_count + 1) / (total + 24))
    rareness = 1.0 / math.sqrt(1.0 + total)
    risk = risk_for(event.type, risk_overrides)
    novelty = 1.0 if total <= 0 else 0.25

    merged_weights = dict(DEFAULT_WEIGHTS)
    if isinstance(weights, dict):
        for key in merged_weights:
            try:
                if weights.get(key) is not None:
                    merged_weights[key] = max(0.0, float(weights[key]))
            except (TypeError, ValueError):
                continue
    weight_sum = sum(merged_weights.values()) or 1.0

    base = (
        merged_weights['surprise'] * surprise
        + merged_weights['rareness'] * rareness
        + merged_weights['risk'] * risk
        + merged_weights['novelty'] * novelty
    ) / weight_sum

    try:
        repeat_count = max(0, int(repeats))
    except (TypeError, ValueError):
        repeat_count = 0
    habituation = 1.0 / (1.0 + HABITUATION_STRENGTH * repeat_count)
    fb = feedback_multiplier(feedback_bias)
    try:
        goal = _clamp(float(goal_relevance))
    except (TypeError, ValueError):
        goal = DEFAULT_GOAL_RELEVANCE
    goal_factor = 0.6 + 0.4 * goal

    score = _clamp(base * goal_factor * habituation * fb)
    components = {
        'surprise': round(surprise, 4),
        'rareness': round(rareness, 4),
        'risk': round(risk, 4),
        'novelty': round(novelty, 4),
        'habituation': round(habituation, 4),
        'feedback': round(fb, 4),
        'goal': round(goal_factor, 4),
        'base': round(base, 4),
        'repeats': float(repeat_count),
        'baseline_total': float(total),
        'hour_count': float(hour_count),
    }
    return SalienceResult(score=round(score, 4), components=components)


def route_lane(score: float, thresholds: Optional[Dict[str, Any]] = None) -> str:
    """把分数映射到三通道：deliberate / archive / drop。"""
    merged = dict(DEFAULT_THRESHOLDS)
    if isinstance(thresholds, dict):
        for key in ('deliberate', 'archive'):
            try:
                if thresholds.get(key) is not None:
                    merged[key] = float(thresholds[key])
            except (TypeError, ValueError):
                continue
    try:
        value = float(score)
    except (TypeError, ValueError):
        value = 0.0
    if value >= merged['deliberate']:
        return 'deliberate'
    if value >= merged['archive']:
        return 'archive'
    return 'drop'
