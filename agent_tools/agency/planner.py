"""确定性意图规划器。

只做关键词到意图的归一化，不持有 Agent、不执行任务；旧分层框架里的
``RulePlanner`` 已收敛到这里，由 Agent 中心直接复用。
"""
from __future__ import annotations

from typing import List, Protocol

# 规则按书写顺序匹配，第一个命中胜出；关键词统一小写比较
_RULES: List[tuple] = [
    (('日报', '考勤报表'), 'attendance_daily_report'),
    (('健康总览', '系统总览', 'overview'), 'system_health_overview'),
    (('考勤', '打卡', 'attendance'), 'query_attendance'),
    (('门禁', '通行', 'access'), 'query_access'),
    (('统计', 'statistics'), 'query_statistics'),
    (('审计日志', '管理日志', '管理员日志'), 'query_admin_logs'),
    (('系统日志', '日志', 'log'), 'query_system_logs'),
    (('设备详情',), 'query_device_details'),
    (('设备', 'device'), 'query_devices'),
    (('删除人脸', '移除人脸'), 'delete_face'),
    (('新增人脸', '添加人脸', '录入人脸', '人脸注册'), 'add_face'),
    (('人脸', 'face'), 'list_faces'),
    (('修改配置', '设置配置', '更新配置'), 'set_config'),
    (('配置', 'config'), 'get_config'),
    (('对账', 'reconcile'), 'trigger_reconcile'),
    (('同步', 'sync'), 'trigger_sync'),
    (('健康', '诊断', 'health'), 'health_check'),
]


class Planner(Protocol):
    """意图规划器协议：输入目标与参数，输出归一化意图（无法识别返回空串）。"""

    def plan(self, goal: str, arguments: dict) -> str: ...


class RulePlanner:
    """确定性关键词规则规划器。"""

    def plan(self, goal: str, arguments: dict) -> str:
        text = (goal or '').lower()
        for keywords, intent in _RULES:
            if any(keyword in text for keyword in keywords):
                return intent
        return ''