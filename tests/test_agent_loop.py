"""子 Agent 多轮工具循环的单元测试。"""
import json

from agent_tools.agency.loop import AgentLoop
from agent_tools.telemetry import TelemetryStore


class FakeRunner:
    def __init__(self, entries=None, results=None):
        self.entries = entries or {
            'query_devices': {'name': 'query_devices', 'requires_confirmation': False},
            'set_config': {'name': 'set_config', 'requires_confirmation': True},
        }
        self.results = results or {'query_devices': {'status': 'ok', 'result': {'total': 2}}}
        self.calls = []

    def specs(self, names=None):
        allowed = set(names or [])
        return [
            {'type': 'function', 'function': {'name': name, 'description': '', 'parameters': {}}}
            for name in self.entries if not allowed or name in allowed
        ]

    def entry(self, name):
        return self.entries.get(name)

    def call(self, name, arguments, confirmed=False, actor=''):
        self.calls.append({'name': name, 'arguments': arguments, 'confirmed': confirmed})
        return self.results.get(name) or {'status': 'ok', 'result': {}}


class SequenceClient:
    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.seen = []

    def stream_chat(self, system_prompt, messages, tools=None):
        self.seen.append((system_prompt, list(messages), tools))
        events = self.rounds.pop(0) if self.rounds else [{'type': 'text', 'text': '完成'}]
        yield from events


def _call(name='query_devices', call_id='c1'):
    return [{'type': 'tool_calls', 'calls': [
        {'id': call_id, 'name': name, 'arguments': json.dumps({})},
    ]}]


def test_loop_calls_tool_then_answers():
    runner = FakeRunner()
    client = SequenceClient([
        _call(),
        [{'type': 'text', 'text': '设备共 2 台，在线 1 台。'}],
    ])
    engine = AgentLoop(runner, {}, max_rounds=3, client=client)
    result = engine.run('你是设备 Agent', '检查设备', ['query_devices'])

    assert result['status'] == 'ok'
    assert result['data']['rounds'] == 2
    assert result['data']['tool_calls'] == 1
    assert '在线 1 台' in result['output']
    assert runner.calls == [{'name': 'query_devices', 'arguments': {}, 'confirmed': False}]
    # 工具结果必须回填给模型，否则第二轮无法基于结果回答
    second_messages = client.seen[1][1]
    assert any(item['role'] == 'tool' and item['name'] == 'query_devices' for item in second_messages)


def test_loop_stops_on_write_confirmation():
    runner = FakeRunner()
    client = SequenceClient([_call('set_config')])
    engine = AgentLoop(runner, {}, max_rounds=3, client=client)
    result = engine.run('你是配置 Agent', '把同步间隔改成 60 秒', ['set_config'])

    assert result['status'] == 'pending_confirmation'
    assert result['pending']['tool'] == 'set_config'
    assert result['confirm_hint']
    assert runner.calls == []


def test_loop_respects_round_limit():
    runner = FakeRunner()
    client = SequenceClient([_call() for _ in range(5)])
    engine = AgentLoop(runner, {}, max_rounds=2, client=client)
    result = engine.run('你是设备 Agent', '一直查设备', ['query_devices'])

    assert result['status'] == 'ok'
    assert '2 轮思考上限' in result['output']
    assert result['data']['tool_calls'] == 2


def test_loop_rejects_tool_outside_scope():
    runner = FakeRunner()
    client = SequenceClient([
        _call('set_config'),
        [{'type': 'text', 'text': '没有权限，改用只读检查。'}],
    ])
    engine = AgentLoop(runner, {}, max_rounds=3, client=client)
    result = engine.run('你是设备 Agent', '改配置', ['query_devices'])

    assert result['status'] == 'ok'
    assert runner.calls == []


def test_loop_filters_tool_scope():
    runner = FakeRunner()
    engine = AgentLoop(runner, {}, client=SequenceClient([]))
    specs = runner.specs(['query_devices'])
    assert [item['function']['name'] for item in specs] == ['query_devices']


def test_loop_records_usage(tmp_path):
    runner = FakeRunner()
    runner.telemetry = TelemetryStore(str(tmp_path / 'telemetry.db'))
    client = SequenceClient([
        [{'type': 'text', 'text': '完成'}, {'type': 'usage', 'usage': {
            'prompt_tokens': 11, 'completion_tokens': 5, 'total_tokens': 16,
        }}],
    ])
    engine = AgentLoop(runner, {'id': 'p1', 'name': 'fake', 'model': 'm'},
                       max_rounds=2, client=client)
    result = engine.run('你是设备 Agent', '检查设备', ['query_devices'],
                        run_id='r1', agent_id='device_agent')
    assert result['status'] == 'ok'
    report = runner.telemetry.usage_report(days=1)
    assert report['totals']['total'] == 16
    assert report['by_provider'][0]['provider'] == 'fake'
    assert report['recent'][0]['model'] == 'm'