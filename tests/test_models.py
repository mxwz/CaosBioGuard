"""模型服务中心：提供商探测、搜索源解析与联网工具的单元测试。"""
from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from flask import Flask

from agent_tools.assistant import provider_probe, websearch
from agent_tools.assistant.models_api import create_model_center_blueprint
from agent_tools.assistant.providers import ProviderClient, supports_native_web_search
from agent_tools.assistant.store import AssistantStore
from agent_tools.assistant.tools_catalog import ToolRunner


class StubConfig:
    def __init__(self):
        self.key = Fernet.generate_key().decode()

    def get_encryption_key(self):
        return self.key


class FakeResponse:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status
        self.text = repr(data)

    def json(self):
        return self._data


def test_models_endpoint_variants():
    assert provider_probe.models_endpoint('https://api.openai.com/v1') == 'https://api.openai.com/v1/models'
    assert provider_probe.models_endpoint('https://open.bigmodel.cn/api/paas/v4') == 'https://open.bigmodel.cn/api/paas/v4/models'
    assert provider_probe.models_endpoint('https://api.anthropic.com') == 'https://api.anthropic.com/v1/models'
    assert provider_probe.models_endpoint('https://api.deepseek.com') == 'https://api.deepseek.com/models'
    assert provider_probe.models_endpoint('https://x.example/chat/completions') == 'https://x.example/v1/models'


def test_native_web_search_payload_and_citations():
    config = {
        'kind': 'openai', 'base_url': 'https://api.deepseek.com/v1',
        'model': 'deepseek-flash', 'api_key': 'sk-x',
    }
    assert supports_native_web_search(config)
    assert not supports_native_web_search({**config, 'model': 'deepseek-chat'})
    assert not supports_native_web_search({**config, 'extra': {'native_web_search': False}})
    client = ProviderClient(config)
    tools = [{'type': 'function', 'function': {'name': 'query_devices', 'parameters': {}}}]
    payload = client._payload('sys', [{'role': 'user', 'content': '最近有什么新闻'}], tools, True)
    assert {'type': 'deepseek_web_search'} in payload['tools']
    assert payload['tool_choice'] == 'auto'

    # 标题/摘要这类非对话补全不传 tools，不应触发厂商联网。
    plain = client._payload('sys', [{'role': 'user', 'content': '生成标题'}], None, False)
    assert 'tools' not in plain

    events = list(client._consume_full({
        'choices': [{'message': {
            'content': '答案',
            'annotations': [
                {'type': 'url_citation', 'url_citation': {'url': 'https://example.com/a', 'title': '来源 A'}},
            ],
            'server_tool_calls': [{'calls': [{'sources': [
                {'url': 'https://example.com/b', 'title': '来源 B'},
            ]}]}],
        }}],
        'usage': {'total_tokens': 12},
    }))
    citations = next(event for event in events if event['type'] == 'citations')['citations']
    assert [item['url'] for item in citations] == ['https://example.com/a', 'https://example.com/b']


def test_fetch_models_and_balance(monkeypatch):
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        if url.endswith('/models'):
            return FakeResponse({'data': [{'id': 'model-a'}, {'id': 'model-b'}, {'id': 'model-a'}]})
        return FakeResponse({'balance_infos': [{'currency': 'CNY', 'total_balance': '12.50'}]})

    monkeypatch.setattr(provider_probe.requests, 'get', fake_get)
    config = {'kind': 'openai', 'base_url': 'https://api.deepseek.com/v1', 'api_key': 'sk-x'}
    models = provider_probe.fetch_models(config)
    assert models['models'] == ['model-a', 'model-b']
    balance = provider_probe.fetch_balance(config)
    assert balance['supported'] is True
    assert balance['remaining'] == 12.5
    assert calls


def test_fetch_models_reports_http_error(monkeypatch):
    monkeypatch.setattr(provider_probe.requests, 'get', lambda *a, **k: FakeResponse({'error': 'no'}, 401))
    with pytest.raises(provider_probe.ProviderError) as exc:
        provider_probe.fetch_models({'kind': 'openai', 'base_url': 'https://api.openai.com/v1', 'api_key': 'bad'})
    assert '鉴权失败' in str(exc.value)


def test_websearch_tavily_and_bocha(monkeypatch):
    def fake_request(method, url, headers=None, json=None, timeout=None):
        if 'bocha' in url:
            return FakeResponse({'data': {'webPages': {'value': [
                {'name': '博查结果', 'url': 'https://example.com/b', 'snippet': '摘要', 'datePublished': '2026-01-01'},
            ]}}})
        return FakeResponse({'results': [
            {'title': 'Tavily 结果', 'url': 'https://example.com/a', 'content': '正文摘要', 'score': 0.9},
        ]})

    monkeypatch.setattr(websearch.requests, 'request', fake_request)
    tavily = websearch.search({'provider': 'tavily', 'api_key': 'tvly-x'}, '测试', max_results=3)
    assert tavily['count'] == 1
    assert tavily['results'][0]['title'] == 'Tavily 结果'
    assert '未经本站核实' in tavily['notice']

    bocha = websearch.search({'provider': 'bocha', 'api_key': 'sk-x'}, '测试', max_results=3)
    assert bocha['results'][0]['title'] == '博查结果'
    assert bocha['results'][0]['published_at'] == '2026-01-01'


def test_websearch_balance(monkeypatch):
    monkeypatch.setattr(websearch.requests, 'request', lambda *a, **k: FakeResponse({'data': {'remainingAmount': 20}}))
    result = websearch.balance({'provider': 'bocha', 'api_key': 'sk-x'})
    assert result['supported'] is True
    assert result['remaining'] == 20


def test_tavily_usage_parses_nested_key(monkeypatch):
    monkeypatch.setattr(websearch.requests, 'request', lambda *a, **k: FakeResponse({
        'key': {'usage': 150, 'limit': 1000},
        'account': {'current_plan': 'Bootstrap', 'plan_usage': 500, 'plan_limit': 15000},
    }))
    result = websearch.balance({'provider': 'tavily', 'api_key': 'tvly-x'})
    assert result['used'] == 150
    assert result['limit'] == 1000
    assert result['remaining'] == 850
    assert result['plan'] == 'Bootstrap'


def test_store_search_provider_flags(tmp_path):
    store = AssistantStore(str(tmp_path / 'assistant.db'), StubConfig())
    saved = store.save_web_search_provider({
        'name': '搜索', 'provider': 'tavily', 'api_key': 'tvly-secret',
        'enabled': False, 'is_default': True,
    })
    assert saved['enabled'] is False
    assert saved['has_key'] is True
    assert saved['api_key_mask'].endswith('cret')
    loaded = store.get_default_web_search_provider(with_key=True)
    assert loaded is None  # 默认源已停用，不参与工具
    store.save_web_search_provider({'name': '搜索', 'provider': 'tavily', 'enabled': True}, provider_id=saved['id'])
    assert store.get_default_web_search_provider(with_key=True)['api_key'] == 'tvly-secret'


def test_toolrunner_exposes_web_search(tmp_path, monkeypatch):
    store = AssistantStore(str(tmp_path / 'assistant.db'), StubConfig())
    store.save_web_search_provider({
        'name': '搜索', 'provider': 'tavily', 'api_key': 'tvly-secret', 'enabled': True, 'is_default': True,
    })
    runner = ToolRunner(tool_registry=None, store=store)
    runner.refresh()
    names = [spec['function']['name'] for spec in runner.specs()]
    assert 'web_search' in names
    monkeypatch.setattr(websearch, 'search', lambda *a, **k: {
        'query': 'x', 'provider': 'tavily', 'results': [], 'count': 0,
        'fetched_at': 'now', 'notice': 'notice', 'elapsed_ms': 1,
    })
    result = runner.call('web_search', {'query': 'x'})
    assert result['status'] == 'ok'
    assert result['result']['query'] == 'x'


def _client(tmp_path):
    store = AssistantStore(str(tmp_path / 'assistant.db'), StubConfig())
    runner = ToolRunner(tool_registry=None, store=store)
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(create_model_center_blueprint(store, runner))
    return app.test_client(), store


def test_provider_api_keeps_key_and_caches_balance(tmp_path, monkeypatch):
    client, store = _client(tmp_path)
    created = client.post('/api/models/providers', json={
        'name': '测试提供商', 'kind': 'openai', 'base_url': 'https://api.deepseek.com/v1',
        'model': 'deepseek-chat', 'models': ['deepseek-chat'], 'api_key': 'sk-secret',
        'enabled': True, 'is_default': True,
    })
    assert created.status_code == 201
    provider = created.get_json()['provider']
    assert provider['has_key'] is True

    updated = client.patch(
        f"/api/models/providers/{provider['id']}",
        json={'name': '改名后', 'base_url': 'https://api.deepseek.com/v1', 'model': 'deepseek-chat'},
    )
    assert updated.status_code == 200
    assert store.get_provider(provider['id'], with_key=True)['api_key'] == 'sk-secret'

    def fake_probe(config):
        assert config['api_key'] == 'sk-secret'
        return {
            'ok': True, 'model': 'deepseek-chat', 'latency_ms': 12,
            'balance': {'supported': True, 'remaining': 10.5, 'fetched_at': '2026-12-15 10:00:00'},
        }

    monkeypatch.setattr('agent_tools.assistant.models_api.probe_provider', fake_probe)
    tested = client.post('/api/models/providers/test', json={'provider_id': provider['id']})
    assert tested.status_code == 200
    assert tested.get_json()['ok'] is True
    cached = store.get_provider(provider['id'], with_key=False)
    assert cached['extra']['balance']['remaining'] == 10.5


def test_service_api_keeps_disabled_state(tmp_path):
    client, store = _client(tmp_path)
    created = client.post('/api/models/services', json={
        'name': 'MCP 测试', 'url': 'https://example.com/mcp',
        'enabled': False, 'requires_confirmation': True,
    })
    assert created.status_code == 201
    service = created.get_json()['service']
    assert service['enabled'] is False

    updated = client.patch(f"/api/models/services/{service['id']}", json={'name': '改名'})
    assert updated.status_code == 200
    assert store.get_mcp_server(service['id'])['enabled'] is False


def test_search_test_uses_saved_key_without_revealing_it(tmp_path, monkeypatch):
    client, store = _client(tmp_path)
    created = client.post('/api/models/search', json={
        'name': 'Tavily', 'provider': 'tavily', 'api_key': 'tvly-secret', 'enabled': True,
    })
    provider = created.get_json()['provider']
    seen = {}

    def fake_test(config, query=''):
        seen['key'] = config['api_key']
        seen['query'] = query
        return {'results': [], 'count': 0, 'notice': '未经本站核实'}

    monkeypatch.setattr('agent_tools.assistant.models_api.websearch.test', fake_test)
    result = client.post('/api/models/search/test', json={
        'provider_id': provider['id'], 'name': 'Tavily', 'provider': 'tavily',
        'api_key': '', 'max_results': 3,
    })
    assert result.status_code == 200
    assert seen['key'] == 'tvly-secret'


def test_probe_provider_keeps_partial_failures(monkeypatch):
    class FakeClient:
        def __init__(self, config, timeout=None):
            self.config = config

        def complete(self, *args, **kwargs):
            return {'latency_ms': 9, 'model': 'm', 'text': 'OK', 'usage': {}}

    monkeypatch.setattr(provider_probe, 'ProviderClient', FakeClient)
    monkeypatch.setattr(provider_probe, 'fetch_models', lambda config: (_ for _ in ()).throw(Exception('no models')))
    monkeypatch.setattr(provider_probe, 'fetch_balance', lambda config: {'supported': False, 'detail': 'no'})
    result = provider_probe.probe_provider({
        'kind': 'openai', 'base_url': 'https://example.com/v1', 'model': 'm', 'api_key': 'k',
    })
    assert result['ok'] is True
    assert result['models_error'] == 'no models'
    assert result['balance']['supported'] is False