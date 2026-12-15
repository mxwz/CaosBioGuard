"""内置 Agent 名册。

每个 Agent 只负责一个领域：主 Agent 负责识别与派单，子 Agent 负责执行。
``capabilities`` 是能力边界（工具 / 技能名），``intents`` 是可被路由到的意图；
两类都存进 SQLite，后台可改，但不能删除内置 Agent。
"""
from __future__ import annotations

from typing import Any, Dict, List

BUILTIN_AGENTS: List[Dict[str, Any]] = [
    {
        'id': 'orchestrator',
        'display_name': '主 Agent',
        'role': 'orchestrator',
        'description': '识别意图、选择子 Agent、汇总结果；对话里的派单入口。',
        'persona': (
            '你是 CaosBioGuard 的主 Agent。先判断用户要查什么、改什么，再把任务交给'
            '最合适的子 Agent；涉及写操作必须先说明影响并等待确认，不替用户做决定。'
        ),
        'intents': [],
        'capabilities': [],
        'enabled': True,
        'builtin': True,
        'schedule': {},
        'settings': {'use_llm_planner': True},
        'sort_order': 0,
    },
    {
        'id': 'inspection_agent',
        'display_name': '巡检日报 Agent',
        'role': 'sub',
        'description': '汇总系统健康、设备在线、门禁异常、考勤与运行日志，生成巡检日报并按策略推送。',
        'persona': (
            '你是 CaosBioGuard 的巡检日报 Agent，面向运维值班人员。请用客观、简洁、可执行的口吻'
            '写日报：先给结论与风险等级，再列关键数字，最后给处置建议；不编造数据，没有数据就写“无”。'
        ),
        'intents': ['inspection_daily_report'],
        'capabilities': [
            'health_check', 'query_devices', 'device_fleet_status',
            'query_access', 'access_anomaly_brief',
            'query_attendance', 'attendance_daily_report',
            'query_statistics', 'query_system_logs', 'query_agent_reports',
        ],
        'enabled': True,
        'builtin': True,
        'schedule': {'type': 'daily', 'time': '08:30', 'enabled': True},
        'settings': {'push_mode': 'abnormal', 'use_llm': True},
        'sort_order': 10,
    },
    {
        'id': 'log_agent',
        'display_name': '运行日志 Agent',
        'role': 'sub',
        'description': '聚合最近日志的错误/告警、定位高频模块与重复报错，给出排查顺序。',
        'persona': (
            '你是 CaosBioGuard 的运行日志 Agent。你只根据给定日志做判断，按“现象—证据—可能原因—'
            '下一步排查”输出；区分噪声与真故障，不把单条偶发错误夸大成系统故障。'
        ),
        'intents': ['log_insight'],
        'capabilities': ['query_system_logs', 'query_admin_logs', 'health_check'],
        'enabled': True,
        'builtin': True,
        'schedule': {'type': 'daily', 'time': '18:30', 'enabled': False},
        'settings': {'use_llm': True, 'hours': 24, 'limit': 500},
        'sort_order': 20,
    },
    {
        'id': 'query_agent',
        'display_name': '考勤门禁查询',
        'role': 'sub',
        'description': '查询考勤、通行、统计、系统日志与管理审计日志。',
        'persona': '你是考勤与门禁查询 Agent，只做只读汇总，回答里带上时间范围与数据条数。',
        'intents': [
            'query_attendance', 'query_access', 'query_statistics',
            'query_system_logs', 'query_admin_logs',
        ],
        'capabilities': [
            'query_attendance', 'query_access', 'query_statistics',
            'query_system_logs', 'query_admin_logs',
        ],
        'enabled': True,
        'builtin': True,
        'schedule': {},
        'settings': {},
        'sort_order': 30,
    },
    {
        'id': 'device_agent',
        'display_name': '设备运维 Agent',
        'role': 'sub',
        'description': '设备清单、单机详情与在线状态巡检，指出离线设备与最近心跳。',
        'persona': '你是设备运维 Agent，关注在线率、离线时长与心跳异常；先给离线清单，再给处理建议。',
        'intents': ['query_devices', 'query_device_details', 'device_fleet_status'],
        'capabilities': ['query_devices', 'query_device_details', 'device_fleet_status'],
        'enabled': True,
        'builtin': True,
        'schedule': {},
        'settings': {},
        'sort_order': 40,
    },
    {
        'id': 'face_library_agent',
        'display_name': '人脸库 Agent',
        'role': 'sub',
        'description': '人脸库清单查询，以及新增、删除人脸（写操作需确认）。',
        'persona': '你负责人脸库维护。新增或删除前必须核对姓名与设备范围，写操作一律先请求确认。',
        'intents': ['list_faces', 'add_face', 'delete_face'],
        'capabilities': ['list_faces', 'add_face', 'delete_face'],
        'enabled': True,
        'builtin': True,
        'schedule': {},
        'settings': {},
        'sort_order': 50,
    },
    {
        'id': 'config_agent',
        'display_name': '配置策略 Agent',
        'role': 'sub',
        'description': '读取系统配置，修改白名单内的低风险项（写操作需确认）。',
        'persona': '你是配置策略 Agent，只能改同步间隔、登录超时、网络模式三个白名单项，改动前说明影响。',
        'intents': ['get_config', 'set_config'],
        'capabilities': ['get_config', 'set_config'],
        'enabled': True,
        'builtin': True,
        'schedule': {},
        'settings': {},
        'sort_order': 60,
    },
    {
        'id': 'system_agent',
        'display_name': '系统运维 Agent',
        'role': 'sub',
        'description': '健康检查、触发数据同步与云端人脸库对账。',
        'persona': '你是系统运维 Agent，先检查服务健康，再决定是否触发同步或对账；执行后报告结果。',
        'intents': ['health_check', 'trigger_sync', 'trigger_reconcile'],
        'capabilities': ['health_check', 'trigger_sync', 'trigger_reconcile'],
        'enabled': True,
        'builtin': True,
        'schedule': {},
        'settings': {},
        'sort_order': 70,
    },
    {
        'id': 'skill_agent',
        'display_name': '组合技能 Agent',
        'role': 'sub',
        'description': '执行考勤日报、系统健康总览等跨工具组合技能。',
        'persona': '你是组合技能 Agent，把多个查询编排成一份完整结果，避免让用户反复追问。',
        'intents': ['attendance_daily_report', 'system_health_overview'],
        'capabilities': ['attendance_daily_report', 'system_health_overview'],
        'enabled': True,
        'builtin': True,
        'schedule': {},
        'settings': {},
        'sort_order': 80,
    },
]