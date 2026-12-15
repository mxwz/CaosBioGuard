"""共享能力目录与规则规划器测试。

旧分层 Agent 框架已移除；能力目录继续作为工具/技能的唯一装配层，
由 Agent 中心和 AI 助手共同使用。
"""
import pytest

from agent_tools.agency.planner import RulePlanner
from agent_tools.capabilities import (
    CapabilityCatalog,
    CapabilityError,
    CapabilityKind,
    ConfirmationRequired,
    build_catalog,
)


class FakeToolRegistry:
    def __init__(self):
        self._tools = [
            {'name': 'echo', 'description': '回显参数', 'requires_confirmation': False, 'tags': []},
            {'name': 'write_thing', 'description': '写操作', 'requires_confirmation': True, 'tags': ['写']},
            {'name': 'fail_thing', 'description': '失败操作', 'requires_confirmation': False, 'tags': []},
        ]

    def schema_list(self):
        return self._tools

    def dispatch(self, name, args):
        if name == 'echo':
            return {'status': 'ok', 'result': {'echoed': args}}, 200
        if name == 'write_thing':
            if not args.get('_confirmed'):
                return {
                    'status': 'pending_confirmation',
                    'message': '请确认写操作',
                    'arguments': args,
                }, 200
            return {'status': 'ok', 'result': {'written': True}}, 200
        return {'status': 'error', 'error': '故意失败'}, 500


def test_catalog_invoke_success_confirmation_and_unknown():
    catalog = CapabilityCatalog()

    def ok_entry(args, confirmed):
        return {'ok': True, 'args': args}

    def confirm_entry(args, confirmed):
        if not confirmed:
            raise ConfirmationRequired('需要确认', args)
        return {'confirmed': True}

    catalog.register_callable('ok_cap', ok_entry)
    catalog.register_callable('confirm_cap', confirm_entry, requires_confirmation=True)

    assert catalog.invoke('ok_cap', {'a': 1})['ok'] is True
    with pytest.raises(ConfirmationRequired):
        catalog.invoke('confirm_cap', {})
    assert catalog.invoke('confirm_cap', {}, confirmed=True) == {'confirmed': True}
    with pytest.raises(CapabilityError):
        catalog.invoke('not_exist', {})

    kinds = {c['kind'] for c in catalog.list()}
    assert kinds == {CapabilityKind.TOOL.value}


def test_build_catalog_adapts_tool_registry_and_skills():
    catalog = build_catalog(FakeToolRegistry())
    assert {'echo', 'write_thing', 'fail_thing'} <= set(catalog.names())
    assert catalog.invoke('echo', {'x': 1}) == {'echoed': {'x': 1}}

    with pytest.raises(ConfirmationRequired):
        catalog.invoke('write_thing', {'x': 1})
    assert catalog.invoke('write_thing', {'x': 1}, confirmed=True) == {'written': True}
    with pytest.raises(CapabilityError):
        catalog.invoke('fail_thing', {})

    skills = catalog.list(CapabilityKind.SKILL)
    assert {item['name'] for item in skills} >= {
        'attendance_daily_report', 'system_health_overview',
        'access_anomaly_brief', 'device_fleet_status',
    }


def test_rule_planner_keywords():
    planner = RulePlanner()
    assert planner.plan('帮我查一下今天的考勤', {}) == 'query_attendance'
    assert planner.plan('查询设备在线状态', {}) == 'query_devices'
    assert planner.plan('生成考勤日报', {}) == 'attendance_daily_report'
    assert planner.plan('触发一次数据同步', {}) == 'trigger_sync'
    assert planner.plan('无意义内容 xyz', {}) == ''