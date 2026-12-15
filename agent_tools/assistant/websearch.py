"""联网搜索源适配。

当前支持三类源：
- ``tavily``：请求体里带 ``api_key``，返回 ``results``；
- ``bocha``：Bearer 鉴权，返回 ``data.webPages.value``；
- ``custom``：部署者自建/兼容的 POST JSON 搜索接口，按常见字段尽力解析。

统一输出带 ``title/url/snippet/published_at/score`` 的结果，并附上“结果未经核实”
的提示。搜索源配置保存在 ``assistant.db``，密钥加密，页面只回掩码。
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Dict, List

import requests

DEFAULT_ENDPOINTS = {
    'tavily': 'https://api.tavily.com/search',
    'bocha': 'https://api.bocha.cn/v1/web-search',
}
BALANCE_ENDPOINTS = {
    'tavily': 'https://api.tavily.com/usage',
    'bocha': 'https://api.bocha.cn/v1/fund/remaining',
}
NOTICE = '联网结果来自第三方搜索服务，未经本站核实；引用前请打开原始链接交叉验证。'


class WebSearchError(Exception):
    def __init__(self, message: str, status: int = 0, detail: str = ''):
        super().__init__(message)
        self.status = status
        self.detail = detail


def _endpoint(config: Dict[str, Any]) -> str:
    custom = str(config.get('endpoint') or '').strip().rstrip('/')
    if custom:
        return custom
    provider = str(config.get('provider') or '').lower()
    if provider in DEFAULT_ENDPOINTS:
        return DEFAULT_ENDPOINTS[provider]
    raise WebSearchError('自定义搜索源必须填写端点')


def _headers(config: Dict[str, Any]) -> Dict[str, str]:
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    key = str(config.get('api_key') or '').strip()
    if key:
        headers['Authorization'] = f'Bearer {key}'
    return headers


def _request(method: str, url: str, config: Dict[str, Any], payload: Dict[str, Any] = None,
             timeout: int = 15) -> Any:
    try:
        response = requests.request(
            method, url, headers=_headers(config), json=payload,
            timeout=(6, max(5, min(int(timeout or 15), 60))),
        )
    except requests.RequestException as exc:
        raise WebSearchError(f'无法连接搜索服务：{exc}') from exc
    if response.status_code >= 400:
        detail = (response.text or '').strip().replace('\n', ' ')[:300]
        if response.status_code in (401, 403):
            message = '鉴权失败：搜索 API Key 无效或无权限'
        elif response.status_code == 429:
            message = '搜索服务限流或额度不足'
        else:
            message = f'搜索服务返回 HTTP {response.status_code}'
        raise WebSearchError(message, status=response.status_code, detail=detail)
    try:
        return response.json()
    except ValueError:
        text = (response.text or '').strip()
        if not text:
            return {}
        raise WebSearchError('搜索服务返回的不是 JSON', detail=text[:300])


def _first(value: Any, keys: tuple) -> Any:
    if isinstance(value, dict):
        for key in keys:
            if key in value and value[key] not in (None, ''):
                return value[key]
        for key in ('data', 'webPages', 'results', 'items'):
            if key in value:
                found = _first(value[key], keys)
                if found not in (None, ''):
                    return found
    return None


def _items(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for path in (
        ('results',), ('data', 'results'), ('data', 'webPages', 'value'),
        ('webPages', 'value'), ('data',), ('items',), ('result',),
    ):
        node: Any = data
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, list):
            return [x for x in node if isinstance(x, dict)]
    return []


def _text(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return ''


def _normalise(raw: Dict[str, Any], provider: str) -> Dict[str, Any]:
    url = _text(raw.get('url') or raw.get('link') or raw.get('href'))
    title = _text(raw.get('title') or raw.get('name') or url)
    snippet = _text(
        raw.get('snippet') or raw.get('summary') or raw.get('description')
        or raw.get('content') or raw.get('text')
    )
    published = _text(raw.get('published_at') or raw.get('datePublished')
                      or raw.get('published') or raw.get('date'))
    score = raw.get('score')
    if score is None:
        score = raw.get('relevance')
    return {
        'title': title[:200],
        'url': url,
        'snippet': snippet[:800],
        'published_at': published[:80],
        'score': score if isinstance(score, (int, float)) else None,
        'provider': provider,
    }


def search(config: Dict[str, Any], query: str, max_results: int = 5,
           timeout: int = 15) -> Dict[str, Any]:
    query = (query or '').strip()
    if not query:
        raise WebSearchError('搜索关键词不能为空')
    provider = str(config.get('provider') or 'tavily').lower()
    count = min(max(int(max_results or 5), 1), 20)
    url = _endpoint(config)
    started = time.time()
    if provider == 'tavily':
        payload = {
            'api_key': str(config.get('api_key') or ''),
            'query': query,
            'max_results': count,
            'search_depth': 'basic',
            'include_answer': False,
            'include_raw_content': False,
        }
    elif provider == 'bocha':
        payload = {'query': query, 'summary': True, 'count': count, 'page': 1}
    else:
        payload = {'query': query, 'max_results': count, 'count': count, 'limit': count}
    data = _request('POST', url, config, payload, timeout=timeout)
    items = [_normalise(x, provider) for x in _items(data)]
    items = [x for x in items if x['url'] or x['title']]
    items = items[:count]
    return {
        'query': query,
        'provider': provider,
        'results': items,
        'count': len(items),
        'elapsed_ms': int((time.time() - started) * 1000),
        'fetched_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'notice': NOTICE,
        'raw_count': len(_items(data)),
    }


def test(config: Dict[str, Any], query: str = 'Caos BioGuard 智能门禁') -> Dict[str, Any]:
    result = search(config, query, max_results=3, timeout=int(config.get('timeout') or 15))
    first = result['results'][0] if result['results'] else {}
    result['ok'] = True
    result['sample'] = first
    return result


def _format_balance(provider: str, data: Any) -> Dict[str, Any]:
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if provider == 'tavily':
        # Tavily：{"key": {"usage": 150, "limit": 1000}, "account": {...}}
        key_info = data.get('key') if isinstance(data, dict) else None
        account = data.get('account') if isinstance(data, dict) else None
        used = _first(key_info, ('usage', 'search_usage'))
        limit = _first(key_info, ('limit', 'quota'))
        if used is None:
            used = _first(account, ('plan_usage', 'usage', 'search_usage'))
        if limit is None:
            limit = _first(account, ('plan_limit', 'limit', 'quota'))
        plan = _first(account, ('current_plan', 'plan', 'name'))
        remaining = None
        try:
            if used is not None and limit is not None:
                remaining = float(limit) - float(used)
        except (TypeError, ValueError):
            remaining = None
        return {
            'supported': True, 'provider': provider, 'kind': 'quota',
            'used': used, 'limit': limit, 'remaining': remaining,
            'plan': plan if isinstance(plan, str) else '',
            'fetched_at': now, 'entries': [], 'detail': '',
        }
    if provider == 'bocha':
        balance = _first(data, ('remaining', 'balance', 'remaining_amount', 'remainingAmount', 'remainAmount', 'amount', 'fund'))
        return {
            'supported': True, 'provider': provider, 'kind': 'balance',
            'currency': 'CNY', 'remaining': balance,
            'fetched_at': now, 'entries': [], 'detail': '',
        }
    return {
        'supported': False, 'provider': provider,
        'detail': '自定义搜索源没有统一余额接口', 'entries': [], 'fetched_at': now,
    }


def balance(config: Dict[str, Any]) -> Dict[str, Any]:
    provider = str(config.get('provider') or '').lower()
    if provider not in BALANCE_ENDPOINTS:
        return {
            'supported': False, 'provider': provider,
            'detail': '该搜索源没有公开的余额接口',
            'entries': [], 'fetched_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
    data = _request('GET', BALANCE_ENDPOINTS[provider], config, timeout=15)
    return _format_balance(provider, data)


def compact(result: Dict[str, Any]) -> str:
    """把搜索结果压成给模型看的短文本，避免整段 JSON 占满上下文。"""
    lines = [f"联网搜索：{result.get('query', '')}（来源 {result.get('provider', '')}）"]
    for index, item in enumerate(result.get('results') or [], 1):
        line = f"{index}. {item.get('title') or item.get('url')}"
        if item.get('url'):
            line += f"\n   {item['url']}"
        if item.get('snippet'):
            line += f"\n   {item['snippet']}"
        lines.append(line)
    if result.get('notice'):
        lines.append(result['notice'])
    return '\n'.join(lines)