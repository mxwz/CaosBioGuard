"""模型服务中心：一级菜单页面与 JSON API。

把原来的「系统设置 → 模型服务」拆成独立入口：
- ``/models/providers`` 模型提供商（卡片式，多实例）
- ``/models/services`` 外部服务（MCP，卡片式）
- ``/models/search``   联网搜索源（卡片式）
- ``/models/dify``     Dify 嵌入与重载
- ``/models/tools``    助手能力清单

API 统一返回 ``{"status": "ok"|"error", ...}``，密钥只回掩码；测试连接、
模型清单、余额查询都属于“探测”，不会改动对话配置。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from flask import Blueprint, jsonify, redirect, render_template, request, url_for

from .api import DEFAULT_DIFY, dify_config, parse_embed
from .mcp_client import MCPClient
from .providers import ProviderError, list_presets
from .provider_probe import fetch_balance, fetch_models, probe_provider
from . import websearch


def _bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    return str(value).lower() in ('1', 'true', 'on', 'yes')


def _error(message: str, code: int = 400):
    return jsonify({'status': 'error', 'error': message}), code


def _provider_config(store, data: Dict[str, Any], provider_id: str = '',
                     require_model: bool = True, require_key: bool = False) -> Dict[str, Any]:
    stored = store.get_provider(provider_id, with_key=True) if provider_id else None
    if provider_id and stored is None:
        raise ValueError('提供商不存在')
    base_url = str(data.get('base_url') or (stored or {}).get('base_url') or '').strip().rstrip('/')
    model = str(data.get('model') or (stored or {}).get('model') or '').strip()
    kind = str(data.get('kind') or (stored or {}).get('kind') or 'openai').strip().lower()
    api_key = data.get('api_key')
    if api_key in (None, ''):
        api_key = (stored or {}).get('api_key') or ''
    if api_key == '-':
        api_key = ''
    if not base_url:
        raise ValueError('请填写 Base URL')
    if require_model and not model:
        raise ValueError('请填写模型名称')
    if require_key and not api_key:
        raise ValueError('请填写 API Key（本地模型可留空）')
    return {
        'name': str(data.get('name') or (stored or {}).get('name') or '').strip(),
        'kind': kind,
        'base_url': base_url,
        'model': model,
        'api_key': str(api_key or ''),
        'temperature': 0,
        'max_tokens': 32,
    }


def _search_config(store, data: Dict[str, Any], provider_id: str = '') -> Dict[str, Any]:
    stored = store.get_web_search_provider(provider_id, with_key=True) if provider_id else None
    if provider_id and stored is None:
        raise ValueError('搜索源不存在')
    api_key = data.get('api_key')
    if api_key in (None, ''):
        api_key = (stored or {}).get('api_key') or ''
    if api_key == '-':
        api_key = ''
    provider = str(data.get('provider') or (stored or {}).get('provider') or 'tavily').lower()
    endpoint = str(data.get('endpoint') or (stored or {}).get('endpoint') or '').strip().rstrip('/')
    if not endpoint:
        endpoint = websearch.DEFAULT_ENDPOINTS.get(provider, '')
    if not endpoint:
        raise ValueError('自定义搜索源必须填写搜索端点')
    return {
        'name': str(data.get('name') or (stored or {}).get('name') or provider).strip(),
        'provider': provider,
        'endpoint': endpoint,
        'api_key': str(api_key or ''),
        'max_results': data.get('max_results') or (stored or {}).get('max_results') or 5,
        'timeout': data.get('timeout') or (stored or {}).get('timeout') or 15,
    }


def create_model_center_blueprint(store, runner, version_text: str = '') -> Blueprint:
    bp = Blueprint('model_center', __name__)

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------
    @bp.route('/models')
    def index():
        return redirect(url_for('model_center.providers_page'))

    @bp.route('/models/providers')
    def providers_page():
        runner.refresh()
        return render_template(
            'models/providers.html',
            providers=store.list_providers(),
            presets=list_presets(),
            version_text=version_text,
        )

    @bp.route('/models/services')
    def services_page():
        return render_template(
            'models/services.html',
            mcp_servers=store.list_mcp_servers(with_token=False),
            version_text=version_text,
        )

    @bp.route('/models/search')
    def search_page():
        return render_template(
            'models/search.html',
            search_providers=store.list_web_search_providers(),
            version_text=version_text,
        )

    @bp.route('/models/dify')
    def dify_page():
        return render_template('models/dify.html', dify=dify_config(store), version_text=version_text)

    @bp.route('/models/tools')
    def tools_page():
        runner.refresh()
        catalog = runner.catalog()
        summary: Dict[str, int] = {'builtin': 0, 'skill': 0, 'mcp': 0, 'agent': 0, 'web': 0}
        for item in catalog:
            summary[item['source']] = summary.get(item['source'], 0) + 1
        return render_template(
            'models/tools.html', tools=catalog, tool_summary=summary, version_text=version_text,
        )

    # ------------------------------------------------------------------
    # 模型提供商
    # ------------------------------------------------------------------
    @bp.route('/api/models/providers', methods=['GET'])
    def api_providers():
        return jsonify({
            'status': 'ok',
            'providers': store.list_providers(),
            'presets': list_presets(),
        })

    @bp.route('/api/models/providers', methods=['POST'])
    def api_provider_create():
        data = request.get_json(silent=True) or {}
        try:
            payload = _provider_save_payload(data)
            provider = store.save_provider(payload)
        except Exception as exc:
            return _error(str(exc))
        runner.refresh()
        return jsonify({'status': 'ok', 'provider': provider}), 201

    @bp.route('/api/models/providers/<provider_id>', methods=['PATCH', 'POST'])
    def api_provider_update(provider_id):
        data = request.get_json(silent=True) or {}
        try:
            existing = store.get_provider(provider_id, with_key=False)
            if existing is None:
                return _error('提供商不存在', 404)
            payload = _provider_save_payload(data, existing)
            provider = store.save_provider(payload, provider_id=provider_id)
        except Exception as exc:
            return _error(str(exc))
        runner.refresh()
        return jsonify({'status': 'ok', 'provider': provider})

    @bp.route('/api/models/providers/<provider_id>', methods=['DELETE'])
    def api_provider_delete(provider_id):
        if store.get_provider(provider_id, with_key=False) is None:
            return _error('提供商不存在', 404)
        store.delete_provider(provider_id)
        runner.refresh()
        return jsonify({'status': 'ok'})

    @bp.route('/api/models/providers/<provider_id>/default', methods=['POST'])
    def api_provider_default(provider_id):
        if store.get_provider(provider_id, with_key=False) is None:
            return _error('提供商不存在', 404)
        store.set_default_provider(provider_id)
        return jsonify({'status': 'ok'})

    @bp.route('/api/models/providers/test', methods=['POST'])
    def api_provider_test():
        data = request.get_json(silent=True) or {}
        provider_id = str(data.get('provider_id') or '')
        try:
            config = _provider_config(store, data, provider_id=provider_id)
            result = probe_provider(config)
        except (ProviderError, ValueError) as exc:
            return jsonify({'ok': False, 'status': 'error', 'error': str(exc)})
        except Exception as exc:
            return jsonify({'ok': False, 'status': 'error', 'error': f'测试失败：{exc}'})
        if provider_id and result.get('balance', {}).get('supported'):
            store.merge_provider_extra(provider_id, {
                'balance': result['balance'],
                'balance_at': result['balance'].get('fetched_at') or '',
            })
        return jsonify({'ok': True, **result})

    @bp.route('/api/models/providers/balance', methods=['POST'])
    def api_provider_balance_draft():
        data = request.get_json(silent=True) or {}
        try:
            config = _provider_config(store, data, provider_id=str(data.get('provider_id') or ''),
                                      require_model=False)
            result = fetch_balance(config)
        except (ProviderError, ValueError) as exc:
            return jsonify({'status': 'error', 'error': str(exc), 'supported': False})
        except Exception as exc:
            return jsonify({'status': 'error', 'error': f'查询余额失败：{exc}', 'supported': False})
        return jsonify({'status': 'ok', **result})

    @bp.route('/api/models/providers/<provider_id>/balance', methods=['GET'])
    def api_provider_balance(provider_id):
        stored = store.get_provider(provider_id, with_key=True)
        if stored is None:
            return _error('提供商不存在', 404)
        try:
            result = fetch_balance(stored)
        except (ProviderError, ValueError) as exc:
            return jsonify({'status': 'error', 'error': str(exc), 'supported': False})
        except Exception as exc:
            return jsonify({'status': 'error', 'error': f'查询余额失败：{exc}', 'supported': False})
        if result.get('supported'):
            store.merge_provider_extra(provider_id, {
                'balance': result,
                'balance_at': result.get('fetched_at') or '',
            })
        return jsonify({'status': 'ok', **result})

    @bp.route('/api/models/providers/models', methods=['POST'])
    def api_provider_models():
        data = request.get_json(silent=True) or {}
        try:
            config = _provider_config(store, data, provider_id=str(data.get('provider_id') or ''),
                                      require_model=False)
            result = fetch_models(config)
        except (ProviderError, ValueError) as exc:
            return jsonify({'status': 'error', 'error': str(exc)})
        except Exception as exc:
            return jsonify({'status': 'error', 'error': f'获取模型失败：{exc}'})
        return jsonify({'status': 'ok', **result})

    # ------------------------------------------------------------------
    # 外部服务（MCP）
    # ------------------------------------------------------------------
    @bp.route('/api/models/services', methods=['GET'])
    def api_services():
        return jsonify({'status': 'ok', 'services': store.list_mcp_servers(with_token=False)})

    @bp.route('/api/models/services', methods=['POST'])
    def api_service_create():
        data = request.get_json(silent=True) or {}
        try:
            service = store.save_mcp_server({
                'name': data.get('name'), 'url': data.get('url'),
                'token': data.get('token') or '',
                'enabled': _bool(data.get('enabled'), True),
                'requires_confirmation': _bool(data.get('requires_confirmation'), True),
            })
        except Exception as exc:
            return _error(str(exc))
        runner.refresh()
        return jsonify({'status': 'ok', 'service': service}), 201

    @bp.route('/api/models/services/<server_id>', methods=['PATCH', 'POST'])
    def api_service_update(server_id):
        data = request.get_json(silent=True) or {}
        try:
            existing = store.get_mcp_server(server_id, with_token=False)
            if existing is None:
                return _error('MCP 服务不存在', 404)
            service = store.save_mcp_server({
                'name': data.get('name') if data.get('name') is not None else existing.get('name'),
                'url': data.get('url') if data.get('url') is not None else existing.get('url'),
                'token': data.get('token') if data.get('token') not in (None, '') else None,
                'enabled': _bool(data.get('enabled'), existing.get('enabled', True)),
                'requires_confirmation': _bool(
                    data.get('requires_confirmation'), existing.get('requires_confirmation', True)
                ),
            }, server_id=server_id)
        except Exception as exc:
            return _error(str(exc))
        runner.refresh()
        return jsonify({'status': 'ok', 'service': service})

    @bp.route('/api/models/services/<server_id>', methods=['DELETE'])
    def api_service_delete(server_id):
        if store.get_mcp_server(server_id, with_token=False) is None:
            return _error('MCP 服务不存在', 404)
        store.delete_mcp_server(server_id)
        runner.refresh()
        return jsonify({'status': 'ok'})

    @bp.route('/api/models/services/<server_id>/sync', methods=['POST'])
    def api_service_sync(server_id):
        server = store.get_mcp_server(server_id, with_token=True)
        if server is None:
            return _error('MCP 服务不存在', 404)
        try:
            result = MCPClient(server['url'], server.get('token') or '').test()
            tools = result.get('tools') or []
            store.save_mcp_tools(server_id, tools)
            runner.refresh()
            return jsonify({'status': 'ok', 'tools': tools, 'count': len(tools)})
        except Exception as exc:
            store.save_mcp_tools(server_id, [], str(exc))
            return jsonify({'status': 'error', 'error': str(exc)})

    # ------------------------------------------------------------------
    # 联网搜索
    # ------------------------------------------------------------------
    @bp.route('/api/models/search', methods=['GET'])
    def api_search_sources():
        return jsonify({'status': 'ok', 'providers': store.list_web_search_providers()})

    @bp.route('/api/models/search', methods=['POST'])
    def api_search_create():
        data = request.get_json(silent=True) or {}
        try:
            item = store.save_web_search_provider({
                'name': data.get('name'), 'provider': data.get('provider'),
                'endpoint': data.get('endpoint'), 'api_key': data.get('api_key') or '',
                'max_results': data.get('max_results'), 'timeout': data.get('timeout'),
                'enabled': _bool(data.get('enabled'), True),
                'is_default': _bool(data.get('is_default'), False),
            })
        except Exception as exc:
            return _error(str(exc))
        runner.refresh()
        return jsonify({'status': 'ok', 'provider': item}), 201

    @bp.route('/api/models/search/<provider_id>', methods=['PATCH', 'POST'])
    def api_search_update(provider_id):
        data = request.get_json(silent=True) or {}
        try:
            existing = store.get_web_search_provider(provider_id, with_key=False)
            if existing is None:
                return _error('搜索源不存在', 404)
            item = store.save_web_search_provider({
                'name': data.get('name') or existing['name'],
                'provider': data.get('provider') or existing['provider'],
                'endpoint': data.get('endpoint') if 'endpoint' in data else existing['endpoint'],
                'api_key': data.get('api_key') if data.get('api_key') not in (None, '') else None,
                'max_results': data.get('max_results') or existing['max_results'],
                'timeout': data.get('timeout') or existing['timeout'],
                'enabled': _bool(data.get('enabled'), existing.get('enabled', True)),
                'is_default': _bool(data.get('is_default'), existing.get('is_default', False)),
                'extra': existing.get('extra') or {},
            }, provider_id=provider_id)
        except Exception as exc:
            return _error(str(exc))
        runner.refresh()
        return jsonify({'status': 'ok', 'provider': item})

    @bp.route('/api/models/search/<provider_id>', methods=['DELETE'])
    def api_search_delete(provider_id):
        if store.get_web_search_provider(provider_id, with_key=False) is None:
            return _error('搜索源不存在', 404)
        store.delete_web_search_provider(provider_id)
        runner.refresh()
        return jsonify({'status': 'ok'})

    @bp.route('/api/models/search/<provider_id>/default', methods=['POST'])
    def api_search_default(provider_id):
        if store.get_web_search_provider(provider_id, with_key=False) is None:
            return _error('搜索源不存在', 404)
        store.set_default_web_search_provider(provider_id)
        runner.refresh()
        return jsonify({'status': 'ok'})

    @bp.route('/api/models/search/test', methods=['POST'])
    def api_search_test_draft():
        data = request.get_json(silent=True) or {}
        try:
            config = _search_config(store, data, provider_id=str(data.get('provider_id') or ''))
            result = websearch.test(config, data.get('query') or 'Caos BioGuard 智能门禁')
        except (ValueError, websearch.WebSearchError) as exc:
            return jsonify({'status': 'error', 'ok': False, 'error': str(exc)})
        except Exception as exc:
            return jsonify({'status': 'error', 'ok': False, 'error': f'测试失败：{exc}'})
        return jsonify({'status': 'ok', 'ok': True, **result})

    @bp.route('/api/models/search/<provider_id>/test', methods=['POST'])
    def api_search_test(provider_id):
        provider = store.get_web_search_provider(provider_id, with_key=True)
        if provider is None:
            return _error('搜索源不存在', 404)
        data = request.get_json(silent=True) or {}
        try:
            result = websearch.test(provider, data.get('query') or 'Caos BioGuard 智能门禁')
        except websearch.WebSearchError as exc:
            return jsonify({'status': 'error', 'ok': False, 'error': str(exc)})
        except Exception as exc:
            return jsonify({'status': 'error', 'ok': False, 'error': f'测试失败：{exc}'})
        return jsonify({'status': 'ok', 'ok': True, **result})

    @bp.route('/api/models/search/<provider_id>/balance', methods=['GET'])
    def api_search_balance(provider_id):
        provider = store.get_web_search_provider(provider_id, with_key=True)
        if provider is None:
            return _error('搜索源不存在', 404)
        try:
            result = websearch.balance(provider)
        except websearch.WebSearchError as exc:
            return jsonify({'status': 'error', 'supported': False, 'error': str(exc)})
        if result.get('supported'):
            store.merge_web_search_extra(provider_id, {'balance': result, 'balance_at': result.get('fetched_at')})
        return jsonify({'status': 'ok', **result})

    # ------------------------------------------------------------------
    # Dify
    # ------------------------------------------------------------------
    @bp.route('/api/models/dify', methods=['GET'])
    def api_dify_get():
        return jsonify({'status': 'ok', 'dify': dify_config(store)})

    @bp.route('/api/models/dify', methods=['PATCH', 'POST'])
    def api_dify_save():
        data = request.get_json(silent=True) or {}
        raw = str(data.get('embed') or data.get('embed_code') or '').strip()
        url = ''
        if raw:
            try:
                url = parse_embed(raw)
            except ValueError as exc:
                return _error(f'Dify 嵌入地址无效：{exc}')
        enabled = _bool(data.get('enabled'), False)
        if enabled and not url:
            return _error('启用 Dify 需要先填写嵌入地址或嵌入代码')
        config = {
            'enabled': enabled,
            'embed_url': url,
            'embed_code': raw,
            'title': str(data.get('title') or DEFAULT_DIFY['title']).strip(),
            'note': str(data.get('note') or DEFAULT_DIFY['note']).strip(),
        }
        store.set_setting('dify', config)
        return jsonify({'status': 'ok', 'dify': dify_config(store)})

    @bp.route('/api/models/dify/parse', methods=['POST'])
    def api_dify_parse():
        data = request.get_json(silent=True) or {}
        try:
            return jsonify({'status': 'ok', 'url': parse_embed(str(data.get('embed') or ''))})
        except ValueError as exc:
            return _error(str(exc))

    # ------------------------------------------------------------------
    # 能力清单
    # ------------------------------------------------------------------
    @bp.route('/api/models/tools', methods=['GET'])
    def api_tools():
        runner.refresh()
        catalog = runner.catalog()
        summary: Dict[str, int] = {'builtin': 0, 'skill': 0, 'mcp': 0, 'agent': 0, 'web': 0}
        for item in catalog:
            summary[item['source']] = summary.get(item['source'], 0) + 1
        return jsonify({'status': 'ok', 'tools': catalog, 'summary': summary, 'total': len(catalog)})

    return bp


def _provider_save_payload(data: Dict[str, Any], existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把管理页 JSON 转成 store 需要的结构；编辑时保留未提交的字段。"""
    old = existing or {}
    payload = {
        'name': data.get('name') or old.get('name'),
        'kind': data.get('kind') or old.get('kind') or 'openai',
        'base_url': data.get('base_url') if data.get('base_url') is not None else old.get('base_url'),
        'model': data.get('model') if data.get('model') is not None else old.get('model'),
        'models': data.get('models') if data.get('models') is not None else old.get('models') or [],
        'api_key': data.get('api_key') if data.get('api_key') not in (None, '') else '',
        'temperature': data.get('temperature') if data.get('temperature') is not None else old.get('temperature', 0.3),
        'max_tokens': data.get('max_tokens') if data.get('max_tokens') is not None else old.get('max_tokens', 2048),
        'vision': data.get('vision') if data.get('vision') is not None else old.get('vision', True),
        'enabled': data.get('enabled') if data.get('enabled') is not None else old.get('enabled', True),
        'is_default': data.get('is_default') if data.get('is_default') is not None else old.get('is_default', False),
        'extra': data.get('extra') if data.get('extra') is not None else old.get('extra') or {},
    }
    return payload