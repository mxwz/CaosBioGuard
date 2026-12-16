"""AI 助手（自建对话 / 模型提供商 / 工具编排）单元测试。

覆盖：
- 提供商凭据加密与 CRUD；
- OpenAI / Anthropic 流式响应解析；
- Dify 嵌入代码解析与 Markdown 安全渲染；
- 写工具二次确认与「批准/拒绝」续跑。
"""
import json
import os

import pytest
from cryptography.fernet import Fernet

from agent_tools.assistant.api import parse_embed
from agent_tools.assistant.providers import (
    ProviderClient, ProviderError, build_anthropic_messages, resolve_endpoint,
)
from agent_tools.assistant.render import render_markdown
from agent_tools.assistant.service import ChatService
from agent_tools.assistant.store import AssistantStore, StoreError
from agent_tools.assistant.tools_catalog import ToolRunner


class StubConfig:
    def __init__(self):
        self.key = Fernet.generate_key().decode()

    def get_encryption_key(self):
        return self.key


@pytest.fixture()
def store(tmp_path):
    return AssistantStore(str(tmp_path / 'assistant.db'), StubConfig())


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------
def test_provider_secret_is_encrypted(store):
    saved = store.save_provider({
        'name': 'DeepSeek', 'kind': 'openai', 'base_url': 'https://api.deepseek.com/v1',
        'model': 'deepseek-chat', 'api_key': 'sk-secret-value', 'is_default': True,
    })
    assert saved['has_key'] is True
    assert saved['api_key_mask'].endswith('alue')

    with store._connect() as conn:
        raw = conn.execute('SELECT api_key FROM providers').fetchone()[0]
    assert 'sk-secret-value' not in raw
    assert raw.startswith('enc:v1:')

    loaded = store.get_provider(saved['id'], with_key=True)
    assert loaded['api_key'] == 'sk-secret-value'


def test_provider_update_keeps_key_when_blank(store):
    saved = store.save_provider({
        'name': 'A', 'base_url': 'http://127.0.0.1:11434/v1', 'model': 'm', 'api_key': 'key-1',
    })
    store.save_provider({
        'name': 'A2', 'base_url': 'http://127.0.0.1:11434/v1', 'model': 'm2', 'api_key': '',
    }, provider_id=saved['id'])
    loaded = store.get_provider(saved['id'], with_key=True)
    assert loaded['name'] == 'A2'
    assert loaded['api_key'] == 'key-1'


def test_provider_validation(store):
    with pytest.raises(StoreError):
        store.save_provider({'name': '', 'base_url': 'http://x', 'model': 'm'})
    with pytest.raises(StoreError):
        store.save_provider({'name': 'x', 'base_url': 'ftp://x', 'model': 'm'})


def test_conversation_and_messages(store):
    conv = store.create_conversation('新对话')
    store.add_message(conv['id'], 'user', '你好')
    assistant = store.add_message(conv['id'], 'assistant', '在的', {'status': 'done'})
    store.rename_conversation(conv['id'], '问候')

    messages = store.list_messages(conv['id'])
    assert [m['role'] for m in messages] == ['user', 'assistant']
    assert messages[1]['meta']['status'] == 'done'
    assert store.get_conversation(conv['id'])['title'] == '问候'

    store.delete_conversation(conv['id'])
    assert store.list_messages(conv['id']) == []
    assert store.get_conversation(conv['id']) is None
    assert store.get_message(assistant['id']) is None


def test_mcp_and_settings(store):
    server = store.save_mcp_server({'name': '本地', 'url': 'http://127.0.0.1:8931/mcp', 'token': 'tok'})
    with store._connect() as conn:
        raw = conn.execute('SELECT token FROM mcp_servers').fetchone()[0]
    assert raw.startswith('enc:v1:')
    store.save_mcp_tools(server['id'], [{'name': 'echo', 'description': '', 'input_schema': {}}])
    loaded = store.get_mcp_server(server['id'])
    assert loaded['tools'][0]['name'] == 'echo'

    store.set_setting('dify', {'enabled': True, 'embed_url': 'https://udify.app/chatbot/x'})
    assert store.get_setting('dify')['enabled'] is True


class StubAgency:
    def __init__(self, status='ok'):
        self.status = status
        self.calls = []

    def roster(self):
        return [{'id': 'log_agent', 'display_name': '运行日志 Agent', 'role': 'sub',
                 'description': '分析日志', 'intents': ['log_insight']}]

    def run(self, agent_id, goal='', arguments=None, trigger='assistant',
            confirmed=False, intent=''):
        self.calls.append({'agent_id': agent_id, 'goal': goal, 'trigger': trigger,
                           'confirmed': confirmed, 'intent': intent})
        if self.status == 'pending_confirmation':
            return {
                'status': 'pending_confirmation',
                'confirm_hint': '确认修改配置？',
                'pending': {'intent': 'set_config', 'arguments': {'sync_interval': 60}},
            }
        return {
            'status': 'ok',
            'agent': {'id': agent_id, 'display_name': '运行日志 Agent', 'role': 'sub'},
            'summary': '分析完成',
            'output': '# 结果',
            'run_id': 'r1',
        }


def test_runner_exposes_agent_tools():
    agency = StubAgency()
    runner = ToolRunner(None, catalog=None, store=None, agency=agency)
    runner.refresh()
    names = [entry['name'] for entry in runner.catalog()]
    assert 'agent_roster' in names
    assert 'delegate_agent' in names

    roster = runner.call('agent_roster', {})
    assert roster['status'] == 'ok'
    assert roster['result']['agents'][0]['id'] == 'log_agent'

    result = runner.call('delegate_agent', {'agent_id': 'log_agent', 'goal': '分析日志'})
    assert result['status'] == 'ok'
    assert result['result']['summary'] == '分析完成'
    assert agency.calls[0]['trigger'] == 'assistant'


def test_runner_delegate_pending_confirmation():
    runner = ToolRunner(None, catalog=None, store=None, agency=StubAgency('pending_confirmation'))
    result = runner.call('delegate_agent', {'agent_id': 'config_agent', 'goal': '改配置'})
    assert result['status'] == 'pending_confirmation'
    assert result['arguments']['intent'] == 'set_config'
    assert result['arguments']['arguments']['sync_interval'] == 60


def test_mcp_client_roundtrip():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from agent_tools.assistant.mcp_client import MCPClient

    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            payload = json.loads(self.rfile.read(length) or b'{}')
            method = payload.get('method')
            headers = {'Mcp-Session-Id': 'sess-1'}
            if method == 'initialize':
                body = {'jsonrpc': '2.0', 'id': payload.get('id'), 'result': {
                    'protocolVersion': '2025-06-18', 'serverInfo': {'name': 'fake'}}}
                raw = json.dumps(body).encode('utf-8')
                content_type = 'application/json'
            elif method == 'tools/list':
                seen['session'] = self.headers.get('Mcp-Session-Id')
                body = {'jsonrpc': '2.0', 'id': payload.get('id'), 'result': {'tools': [
                    {'name': 'echo', 'description': '回显', 'inputSchema': {'type': 'object'}}]}}
                raw = ('data: ' + json.dumps(body, ensure_ascii=False) + '\n\n').encode('utf-8')
                content_type = 'text/event-stream'
            elif method == 'tools/call':
                text = (payload.get('params') or {}).get('arguments', {}).get('text', '')
                body = {'jsonrpc': '2.0', 'id': payload.get('id'), 'result': {'content': [
                    {'type': 'text', 'text': 'echo:' + text}]}}
                raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
                content_type = 'application/json'
            else:
                raw = b''
                content_type = 'application/json'

            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(raw)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = MCPClient(f'http://127.0.0.1:{server.server_address[1]}/mcp')
        info = client.initialize()
        assert info['serverInfo']['name'] == 'fake'
        tools = client.list_tools()
        assert tools[0]['name'] == 'echo'
        assert seen['session'] == 'sess-1'
        result = client.call_tool('echo', {'text': 'hi'})
        assert result['text'] == 'echo:hi'
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 提供商协议
# ---------------------------------------------------------------------------
def test_resolve_endpoint():
    assert resolve_endpoint('https://api.deepseek.com/v1', 'openai') == \
        'https://api.deepseek.com/v1/chat/completions'
    assert resolve_endpoint('https://api.openai.com', 'openai') == \
        'https://api.openai.com/v1/chat/completions'
    assert resolve_endpoint('https://api.anthropic.com', 'anthropic') == \
        'https://api.anthropic.com/v1/messages'
    assert resolve_endpoint('http://127.0.0.1:11434/v1', 'openai') == \
        'http://127.0.0.1:11434/v1/chat/completions'


class FakeResponse:
    def __init__(self, lines, headers=None, status_code=200, payload=None):
        self._lines = lines
        self.headers = headers or {'Content-Type': 'text/event-stream'}
        self.status_code = status_code
        self._payload = payload

    def iter_lines(self, decode_unicode=False):
        for line in self._lines:
            yield line.encode('utf-8') if isinstance(line, str) else line

    def json(self):
        return self._payload

    @property
    def text(self):
        return json.dumps(self._payload or {})


def _client(kind='openai'):
    return ProviderClient({
        'kind': kind, 'base_url': 'https://example.com/v1', 'model': 'test',
        'api_key': 'sk-x', 'temperature': 0.2, 'max_tokens': 512,
    })


def test_openai_stream_parses_text_and_tool_calls(monkeypatch):
    chunks = [
        'data: {"choices":[{"delta":{"content":"你好"}}]}',
        '',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
        '"function":{"name":"query_devices","arguments":"{\\"a\\""}}]}}]}',
        '',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
        '"function":{"arguments":":1}"}}]}}]}',
        '',
        'data: [DONE]',
    ]
    client = _client()
    monkeypatch.setattr(client._session, 'post', lambda *a, **k: FakeResponse(chunks))
    events = list(client.stream_chat('sys', [{'role': 'user', 'content': 'hi'}], []))

    assert events[0] == {'type': 'text', 'text': '你好'}
    calls = [e for e in events if e['type'] == 'tool_calls'][0]['calls']
    assert calls[0]['id'] == 'call_1'
    assert calls[0]['name'] == 'query_devices'
    assert json.loads(calls[0]['arguments']) == {'a': 1}


def test_openai_non_stream_json(monkeypatch):
    payload = {
        'model': 'test',
        'choices': [{'message': {'content': '直接回答', 'tool_calls': []}}],
        'usage': {'total_tokens': 12},
    }
    client = _client()
    monkeypatch.setattr(client._session, 'post', lambda *a, **k: FakeResponse(
        [], headers={'Content-Type': 'application/json'}, payload=payload))
    events = list(client.stream_chat('sys', [{'role': 'user', 'content': 'hi'}]))
    assert {'type': 'text', 'text': '直接回答'} in events
    assert {'type': 'usage', 'usage': {'total_tokens': 12}} in events


def test_anthropic_stream_parses_tool_use(monkeypatch):
    lines = [
        'event: content_block_delta',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"查一下"}}',
        '',
        'event: content_block_start',
        'data: {"type":"content_block_start","index":1,"content_block":'
        '{"type":"tool_use","id":"toolu_1","name":"query_devices"}}',
        '',
        'event: content_block_delta',
        'data: {"type":"content_block_delta","index":1,'
        '"delta":{"type":"input_json_delta","partial_json":"{\\"x\\":2}"}}',
        '',
        'event: message_delta',
        'data: {"type":"message_delta","usage":{"output_tokens":5}}',
    ]
    client = _client('anthropic')
    monkeypatch.setattr(client._session, 'post', lambda *a, **k: FakeResponse(lines))
    events = list(client.stream_chat('sys', [{'role': 'user', 'content': 'hi'}], []))

    assert {'type': 'text', 'text': '查一下'} in events
    call = [e for e in events if e['type'] == 'tool_calls'][0]['calls'][0]
    assert call['id'] == 'toolu_1'
    assert json.loads(call['arguments']) == {'x': 2}


def test_anthropic_messages_merge_tool_results():
    messages = [
        {'role': 'user', 'content': 'hi'},
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': 't1', 'name': 'query_devices', 'arguments': '{}'}]},
        {'role': 'tool', 'tool_call_id': 't1', 'content': '{"ok":true}'},
        {'role': 'tool', 'tool_call_id': 't2', 'content': '{"ok":true}'},
    ]
    converted = build_anthropic_messages(messages)
    assert converted[0]['role'] == 'user'
    user_blocks = converted[-1]['content']
    assert [b['type'] for b in user_blocks] == ['tool_result', 'tool_result']


def test_provider_http_error_is_friendly():
    class ErrorResponse(FakeResponse):
        def __init__(self):
            super().__init__([], status_code=401, payload={'error': 'bad key'})

    client = ProviderClient({'kind': 'openai', 'base_url': 'https://x/v1', 'model': 'm'})
    client._session.post = lambda *a, **k: ErrorResponse()
    with pytest.raises(ProviderError) as exc:
        list(client.stream_chat('', [{'role': 'user', 'content': 'hi'}]))
    assert '鉴权失败' in str(exc.value)


# ---------------------------------------------------------------------------
# Dify / 渲染
# ---------------------------------------------------------------------------
def test_parse_embed():
    html = '<iframe src="https://udify.app/chatbot/abc" style="width:100%"></iframe>'
    assert parse_embed(html) == 'https://udify.app/chatbot/abc'
    assert parse_embed('https://udify.app/agent/xyz') == 'https://udify.app/agent/xyz'
    with pytest.raises(ValueError):
        parse_embed('<div>没有地址</div>')
    with pytest.raises(ValueError):
        parse_embed('javascript:alert(1)')


def test_render_markdown_escapes_html():
    html = render_markdown('<script>alert(1)</script>\n\n**加粗**')
    assert '<script>' not in html
    assert '&lt;script&gt;' in html
    assert '<strong>加粗</strong>' in html
    assert 'javascript:' not in render_markdown('[x](javascript:alert(1))')


# ---------------------------------------------------------------------------
# 工具编排
# ---------------------------------------------------------------------------
class FakeRegistry:
    def __init__(self):
        self.calls = []

    def schema_list(self):
        return [
            {'name': 'query_devices', 'description': '查设备', 'requires_confirmation': False,
             'parameters': {'type': 'object', 'properties': {}}},
            {'name': 'delete_face', 'description': '删人脸', 'requires_confirmation': True,
             'parameters': {'type': 'object', 'properties': {'name': {'type': 'string'}}}},
        ]

    def dispatch(self, name, args):
        self.calls.append((name, dict(args)))
        if name == 'delete_face' and not args.get('_confirmed'):
            return {'status': 'pending_confirmation', 'message': '需要确认',
                    'arguments': {'name': args.get('name')}}, 409
        if name == 'delete_face':
            return {'status': 'ok', 'result': {'deleted': True}}, 200
        return {'status': 'ok', 'result': {'devices': []}}, 200


@pytest.fixture()
def runner():
    registry = FakeRegistry()
    tool_runner = ToolRunner(registry, catalog=None, store=None)
    tool_runner.refresh()
    return tool_runner


def test_tool_runner_marks_write_confirmation(runner):
    assert runner.requires_confirmation('delete_face') is True
    result = runner.call('delete_face', {'name': '张三'}, confirmed=False)
    assert result['status'] == 'pending_confirmation'
    assert '需要确认' in result['hint']

    result = runner.call('delete_face', {'name': '张三'}, confirmed=True)
    assert result['status'] == 'ok'
    assert result['result'] == {'deleted': True}


def test_tool_runner_unknown_tool(runner):
    assert runner.call('nope', {})['status'] == 'error'


def test_tool_runner_specs_can_be_scoped(runner):
    names = [item['function']['name'] for item in runner.specs(['query_devices'])]
    assert names == ['query_devices']
    assert len(runner.specs()) > len(names)


def test_anthropic_payload_accepts_openai_tool_specs():
    client = ProviderClient({
        'kind': 'anthropic', 'base_url': 'https://api.anthropic.com', 'model': 'claude-test',
    })
    payload = client._payload('sys', [], [{
        'type': 'function',
        'function': {'name': 'query_devices', 'description': '查设备', 'parameters': {}},
    }], stream=False)
    assert payload['tools'][0]['name'] == 'query_devices'
    assert payload['tools'][0]['input_schema'] == {'type': 'object', 'properties': {}}


def test_runner_includes_mcp_tools(store):
    server = store.save_mcp_server({'name': 'ops', 'url': 'http://127.0.0.1:9/mcp'})
    store.save_mcp_tools(server['id'], [
        {'name': 'echo', 'description': '回显', 'input_schema': {'type': 'object'}}])
    tool_runner = ToolRunner(None, catalog=None, store=store)
    tool_runner.refresh()
    entry = tool_runner.entry('mcp_ops_echo')
    assert entry is not None
    assert entry['source'] == 'mcp'
    assert entry['requires_confirmation'] is True


# ---------------------------------------------------------------------------
# 对话编排
# ---------------------------------------------------------------------------
class FakeProvider:
    """按轮次返回预设事件的假模型。"""

    def __init__(self, script):
        self.script = script
        self.round = 0

    def stream_chat(self, system_prompt, messages, tools=None):
        index = min(self.round, len(self.script) - 1)
        self.round += 1
        for event in self.script[index](messages):
            yield event


def test_chat_service_uses_runtime_limits(store):
    service = ChatService(
        store, None,
        limits_provider=lambda: {'chat_max_rounds': {'default': 9, 'min': 2, 'max': 12}},
    )
    assert service._limit('chat_max_rounds') == 9
    assert service._limit('chat_max_images') == 3


@pytest.fixture()
def chat(store, runner, monkeypatch):
    provider = store.save_provider({
        'name': 'fake', 'kind': 'openai', 'base_url': 'http://127.0.0.1:9/v1',
        'model': 'fake-model', 'api_key': 'x', 'is_default': True,
    })
    service = ChatService(store, runner, lambda: {'version': 'test', 'device_count': 0})
    holder = {'provider': provider, 'service': service, 'monkeypatch': monkeypatch}
    return holder


def _install(chat, script):
    fake = FakeProvider(script)
    chat['monkeypatch'].setattr(ProviderClient, 'stream_chat',
                                lambda self, system, messages, tools=None: fake.stream_chat(system, messages, tools))
    return fake


def test_chat_runs_tool_and_finishes(chat):
    holder = chat
    store = holder['service'].store
    conv = store.create_conversation('新对话', holder['provider']['id'], 'fake-model')

    def first(messages):
        yield {'type': 'text', 'text': '查一下。'}
        yield {'type': 'tool_calls', 'calls': [
            {'id': 'c1', 'name': 'query_devices', 'arguments': '{}'}]}

    def second(messages):
        assert any(m['role'] == 'tool' for m in messages)
        yield {'type': 'text', 'text': '共 0 台设备。'}

    _install(holder, [first, second])
    events = list(holder['service'].stream_turn(
        conv['id'], '看看设备', [], holder['provider']['id'], 'fake-model'))

    types = [event['type'] for event in events]
    assert types == ['meta', 'delta', 'tool_start', 'tool', 'delta', 'done']
    done = events[-1]
    assert '共 0 台设备' in done['content']
    stored = store.get_message(done['message_id'])
    assert stored['meta']['status'] == 'done'
    assert stored['meta']['tool_results'][0]['name'] == 'query_devices'


def test_chat_pauses_for_write_and_resumes(chat):
    holder = chat
    store = holder['service'].store
    conv = store.create_conversation('写操作', holder['provider']['id'], 'fake-model')

    def first(messages):
        yield {'type': 'tool_calls', 'calls': [
            {'id': 'w1', 'name': 'delete_face', 'arguments': '{"name":"张三"}'}]}

    def second(messages):
        assert any(m['role'] == 'tool' for m in messages)
        yield {'type': 'text', 'text': '已处理。'}

    _install(holder, [first, second])
    events = list(holder['service'].stream_turn(
        conv['id'], '删除张三', [], holder['provider']['id'], 'fake-model'))
    assert [event['type'] for event in events] == ['meta', 'pending']
    pending = events[-1]
    assert pending['calls'][0]['name'] == 'delete_face'

    resumed = list(holder['service'].resume_turn(conv['id'], pending['message_id'], True))
    assert [event['type'] for event in resumed] == ['meta', 'tool_start', 'tool', 'delta', 'done']
    stored = store.get_message(pending['message_id'])
    assert stored['meta']['status'] == 'done'
    assert stored['meta']['tool_results'][0]['status'] == 'ok'
    # 确认后才真正执行
    assert holder['service'].runner.tool_registry.calls[-1][1].get('_confirmed') is True


def test_chat_reject_write_marks_rejected(chat):
    holder = chat
    store = holder['service'].store
    conv = store.create_conversation('拒绝', holder['provider']['id'], 'fake-model')

    def first(messages):
        yield {'type': 'tool_calls', 'calls': [
            {'id': 'w2', 'name': 'delete_face', 'arguments': '{"name":"李四"}'}]}

    def second(messages):
        yield {'type': 'text', 'text': '好的，未执行。'}

    _install(holder, [first, second])
    events = list(holder['service'].stream_turn(
        conv['id'], '删除李四', [], holder['provider']['id'], 'fake-model'))
    message_id = events[-1]['message_id']

    resumed = list(holder['service'].resume_turn(conv['id'], message_id, False))
    assert any(event['type'] == 'tool' and event['status'] == 'rejected' for event in resumed)
    stored = store.get_message(message_id)
    assert stored['meta']['tool_results'][0]['status'] == 'rejected'


def test_chat_without_provider_returns_error(store, runner):
    service = ChatService(store, runner)
    events = list(service.stream_turn('', '你好'))
    assert events[0]['type'] == 'error'
    assert events[0]['code'] == 'no_provider'


def test_history_skips_unfinished_pending(chat):
    holder = chat
    store = holder['service'].store
    conv = store.create_conversation('历史', holder['provider']['id'], 'fake-model')
    store.add_message(conv['id'], 'assistant', '', {
        'pending': [{'id': 'x', 'name': 'delete_face', 'arguments': '{}'}],
        'tool_calls': [{'id': 'x', 'name': 'delete_face', 'arguments': '{}'}],
        'tool_results': [],
    })
    history = holder['service']._history(conv['id'])
    assert history == []


def test_chat_interrupted_message_can_continue(chat):
    holder = chat
    store = holder['service'].store
    conv = store.create_conversation('续写', holder['provider']['id'], 'fake-model')
    store.add_message(conv['id'], 'user', '介绍一下系统')
    partial = store.add_message(conv['id'], 'assistant', '前半段内容。', {
        'provider_id': holder['provider']['id'], 'provider_name': 'fake',
        'model': 'fake-model', 'status': 'interrupted', 'pending': [],
    })

    def second(messages):
        assert any(m['role'] == 'assistant' and '前半段内容' in m.get('content', '') for m in messages)
        assert '系统续写提示' in (messages[-1].get('content') or '')
        yield {'type': 'text', 'text': '后半段内容。'}

    _install(holder, [second])
    events = list(holder['service'].continue_turn(conv['id'], partial['id']))
    assert events[0]['type'] == 'meta' and events[0].get('continued') is True
    assert events[-1]['type'] == 'done'
    done = events[-1]
    assert '前半段内容' in done['content'] and '后半段内容' in done['content']
    stored = store.get_message(partial['id'])
    assert stored['meta']['status'] == 'done'
    assert '后半段内容' in stored['content']


def test_chat_context_stats_and_clear(chat):
    holder = chat
    store = holder['service'].store
    conv = store.create_conversation('上下文', holder['provider']['id'], 'fake-model')
    first = store.add_message(conv['id'], 'user', '你好')
    second = store.add_message(conv['id'], 'assistant', '你好呀，有什么可以帮你？', {'status': 'done'})
    stats = holder['service'].context_stats(conv['id'])
    assert stats['message_count'] == 2
    assert stats['user_count'] == 1 and stats['assistant_count'] == 1
    assert stats['total_chars'] == len('你好') + len('你好呀，有什么可以帮你？')
    assert stats['active_messages'] == 2
    assert len(stats['messages']) == 2
    assert stats['messages'][0]['id'] == first['id']

    store.delete_message(second['id'])
    assert store.get_message(second['id']) is None
    removed = store.clear_messages(conv['id'])
    assert removed == 1
    assert store.get_message(first['id']) is None
    assert holder['service'].context_stats(conv['id'])['message_count'] == 0


def test_sse_response_has_no_connection_header():
    from flask import Flask
    from agent_tools.assistant.api import _sse_response

    app = Flask(__name__)
    with app.test_request_context('/'):
        response = _sse_response(iter([{'type': 'done', 'message_id': 'm'}]))
        assert 'Connection' not in response.headers
        body = ''.join(chunk.decode('utf-8') if isinstance(chunk, bytes) else chunk
                       for chunk in response.response)
    assert ': open' in body
    assert 'event: done' in body