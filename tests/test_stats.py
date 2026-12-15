"""遥测库、工具心跳与统计 API 的单元测试。"""
from flask import Flask

from agent_tools.stats import create_stats_blueprint
from agent_tools.telemetry import TelemetryStore
from agent_tools.assistant.tools_catalog import ToolRunner


def test_usage_and_tool_reports(tmp_path):
    store = TelemetryStore(str(tmp_path / 'telemetry.db'))
    store.record_usage(
        source='assistant', provider_name='DeepSeek', model='deepseek-chat',
        usage={'prompt_tokens': 100, 'completion_tokens': 40, 'total_tokens': 140,
               'prompt_tokens_details': {'cached_tokens': 20}},
        conversation_id='c1',
    )
    call_id = store.start_tool(tool='query_devices', label='设备查询', arguments={'api_key': 'secret'})
    store.heartbeat(call_id, 15)
    store.heartbeat(call_id, 30)
    store.finish_tool(call_id, status='ok', duration_ms=32000, result={'total': 2}, heartbeat_count=2)
    store.event(call_id, '完成', progress=100)

    usage = store.usage_report(days=30)
    assert usage['totals']['total'] == 140
    assert usage['totals']['cached'] == 20
    assert usage['by_model'][0]['model'] == 'deepseek-chat'
    assert usage['by_provider'][0]['provider'] == 'DeepSeek'
    assert usage['recent'][0]['total'] == 140

    report = store.tool_report(days=30)
    assert report['summary']['calls'] == 1
    assert report['summary']['ok'] == 1
    assert report['summary']['heartbeats'] == 2
    assert report['calls'][0]['tool'] == 'query_devices'
    assert report['calls'][0]['last_progress_at']
    assert 'secret' not in report['calls'][0]['args_preview']
    detail = store.tool_call(call_id)
    assert detail['last_progress_at']
    assert [event['message'] for event in detail['events']][-1] == '完成'


def test_tool_runner_records_telemetry(tmp_path):
    telemetry = TelemetryStore(str(tmp_path / 'telemetry.db'))

    class Registry:
        @staticmethod
        def schema_list():
            return [{'name': 'demo_tool', 'description': '演示', 'parameters': {}}]

        @staticmethod
        def dispatch(name, args):
            assert name == 'demo_tool'
            return {'status': 'ok', 'result': {'echo': args.get('value')}}, 200

    runner = ToolRunner(Registry(), telemetry=telemetry)
    runner.refresh()
    result = runner.call('demo_tool', {'value': 3, 'api_key': 'secret'},
                         source='assistant', conversation_id='c1')
    assert result['status'] == 'ok'
    assert result['result']['echo'] == 3
    call = telemetry.tool_report(days=1)['calls'][0]
    assert call['source'] == 'assistant'
    assert call['status'] == 'ok'
    assert call['conversation_id'] == 'c1'
    assert 'secret' not in call['args_preview']


def test_wait_for_and_tool_logs(tmp_path):
    telemetry = TelemetryStore(str(tmp_path / 'telemetry.db'))
    runner = ToolRunner(None, telemetry=telemetry, heartbeat_seconds=5)
    runner.refresh()

    waited = runner.call('wait_for', {'seconds': 1, 'reason': '测试'})
    assert waited['status'] == 'ok'
    assert waited['result']['waited_seconds'] >= 1
    assert waited['duration_ms'] >= 1000

    logs = runner.call('tool_logs', {'limit': 5})
    assert logs['status'] == 'ok'
    waited_call = next(item for item in logs['result']['calls'] if item['tool'] == 'wait_for')
    assert any('等待中' in event['message'] for event in telemetry.tool_call(waited_call['id'])['events'])


def test_stats_api(tmp_path):
    telemetry = TelemetryStore(str(tmp_path / 'telemetry.db'))
    telemetry.record_usage(source='agent', model='m', usage={'total_tokens': 7})
    call_id = telemetry.start_tool(tool='x')
    telemetry.finish_tool(call_id, status='error', error='boom')

    app = Flask(__name__)
    app.register_blueprint(create_stats_blueprint(telemetry))
    client = app.test_client()

    usage = client.get('/api/stats/usage?days=7')
    assert usage.status_code == 200
    assert usage.get_json()['totals']['total'] == 7
    tools = client.get('/api/stats/tools?days=7')
    assert tools.status_code == 200
    assert tools.get_json()['summary']['errors'] == 1
    detail = client.get(f'/api/stats/tools/{call_id}')
    assert detail.status_code == 200
    assert detail.get_json()['call']['error'] == 'boom'
    assert client.get('/api/stats/tools/not-found').status_code == 404