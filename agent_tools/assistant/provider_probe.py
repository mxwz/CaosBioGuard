"""模型提供商探测：拉模型清单、测试连通性、查余额。

这些能力不参与对话主链路，但对管理页很重要：
- 模型清单：OpenAI 兼容的 ``GET /models``、Anthropic 的 ``GET /v1/models``；
- 连通性：用当前模型发一次极短的 ``complete``，确认真实可调用，而不只是网络通；
- 余额：只对公开了余额/额度接口的厂商做，其余明确返回“不支持”，不猜数字。

所有探测都复用 :class:`ProviderClient` 的协议适配与错误文案，避免管理页和
实际对话对同一个错误给出两种说法。
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import requests

from .providers import ProviderClient, ProviderError


def _origin(base_url: str) -> str:
    parts = urlsplit((base_url or '').strip())
    if not parts.scheme or not parts.netloc:
        return ''
    return f'{parts.scheme}://{parts.netloc}'


def models_endpoint(base_url: str, kind: str = 'openai') -> str:
    """按 Base URL 推断模型清单地址，兼容 /v1、/v4、/api/v1 等网关路径。"""
    url = (base_url or '').strip().rstrip('/')
    if not url:
        raise ProviderError('未配置 Base URL')
    if url.endswith('/chat/completions'):
        url = url[:-len('/chat/completions')]
    if kind == 'anthropic':
        if url.endswith('/messages'):
            url = url[:-len('/messages')]
        if re.search(r'/v\d+[a-z]*$', url):
            return url + '/models'
        return url + '/v1/models'
    if 'api.deepseek.com' in url and not re.search(r'/v\d+[a-z]*$', url):
        return url + '/models'
    if re.search(r'/v\d+[a-z]*$', url):
        return url + '/models'
    return url + '/v1/models'


def _headers(config: Dict[str, Any]) -> Dict[str, str]:
    return ProviderClient(config)._headers()


def _get_json(url: str, config: Dict[str, Any], timeout: float = 25.0) -> Any:
    try:
        response = requests.get(url, headers=_headers(config), timeout=(8, timeout))
    except requests.RequestException as exc:
        raise ProviderError(f'无法连接模型服务：{exc}') from exc
    if response.status_code >= 400:
        detail = (response.text or '').strip().replace('\n', ' ')[:300]
        if response.status_code in (401, 403):
            message = '鉴权失败：API Key 无效或无权限'
        elif response.status_code == 404:
            message = '接口不存在：请检查 Base URL'
        elif response.status_code == 429:
            message = '触发限流，请稍后再试'
        else:
            message = f'请求失败（HTTP {response.status_code}）'
        raise ProviderError(message, status=response.status_code, detail=detail)
    try:
        return response.json()
    except ValueError as exc:
        raise ProviderError('模型服务返回的不是 JSON') from exc


def _pick_model_ids(data: Any) -> List[str]:
    items: List[Any] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in ('data', 'models', 'items', 'result'):
            value = data.get(key)
            if isinstance(value, list):
                items = value
                break
            if isinstance(value, dict):
                for inner in ('data', 'models', 'items'):
                    if isinstance(value.get(inner), list):
                        items = value[inner]
                        break
                if items:
                    break
    result: List[str] = []
    for item in items:
        if isinstance(item, str):
            model_id = item.strip()
        elif isinstance(item, dict):
            model_id = str(item.get('id') or item.get('name') or item.get('model') or '').strip()
        else:
            model_id = ''
        if model_id and model_id not in result:
            result.append(model_id)
    return result


def fetch_models(config: Dict[str, Any]) -> Dict[str, Any]:
    """拉取模型清单；失败时抛出可读的 ProviderError。"""
    kind = str(config.get('kind') or 'openai').lower()
    url = models_endpoint(str(config.get('base_url') or ''), kind)
    data = _get_json(url, config)
    models = _pick_model_ids(data)
    if not models:
        raise ProviderError('接口返回里没有可识别的模型 ID')
    return {'models': models, 'endpoint': url, 'count': len(models)}


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value.replace(',', ''))
        except ValueError:
            return None
    return None


def _first_number(data: Any, keys: tuple) -> Optional[float]:
    if not isinstance(data, dict):
        return None
    for key in keys:
        if key in data:
            value = _number(data.get(key))
            if value is not None:
                return value
    for container in ('data', 'balance_infos', 'account', 'usage'):
        inner = data.get(container)
        if isinstance(inner, dict):
            value = _first_number(inner, keys)
            if value is not None:
                return value
        elif isinstance(inner, list) and inner:
            value = _first_number(inner[0], keys)
            if value is not None:
                return value
    return None


def _provider_kind(config: Dict[str, Any]) -> str:
    base = str(config.get('base_url') or '').lower()
    name = str(config.get('name') or '').lower()
    if 'deepseek' in base or 'deepseek' in name:
        return 'deepseek'
    if 'openrouter' in base or 'openrouter' in name:
        return 'openrouter'
    if 'moonshot' in base or 'moonshot' in name or 'kimi' in name:
        return 'moonshot'
    if 'siliconflow' in base or 'siliconflow' in name:
        return 'siliconflow'
    return 'generic'


def fetch_balance(config: Dict[str, Any]) -> Dict[str, Any]:
    """查询余额；未登记的厂商返回 ``supported=False``。"""
    kind = _provider_kind(config)
    origin = _origin(str(config.get('base_url') or ''))
    endpoints = {
        'deepseek': (origin + '/user/balance', 'CNY'),
        'openrouter': (origin + '/api/v1/credits', 'USD'),
        'moonshot': (origin + '/v1/users/me/balance', 'CNY'),
        'siliconflow': (origin + '/v1/user/info', 'CNY'),
    }
    if kind not in endpoints:
        return {
            'supported': False,
            'provider': kind,
            'detail': '该提供商没有公开的余额/额度查询接口',
            'entries': [],
            'fetched_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
    url, currency = endpoints[kind]
    if not origin:
        return {'supported': False, 'provider': kind, 'detail': 'Base URL 不完整，无法查询余额', 'entries': []}
    started = time.time()
    data = _get_json(url, config)
    remaining = None
    used = None
    limit = None
    if kind == 'deepseek':
        infos = data.get('balance_infos') if isinstance(data, dict) else None
        first = infos[0] if isinstance(infos, list) and infos else {}
        remaining = _first_number(first, ('total_balance', 'balance'))
        if remaining is None:
            remaining = _first_number(data, ('total_balance', 'balance'))
    elif kind == 'openrouter':
        total = _first_number(data, ('total_credits',))
        used = _first_number(data, ('total_usage',))
        if total is not None and used is not None:
            remaining = total - used
    else:
        remaining = _first_number(data, ('available_balance', 'balance', 'totalBalance', 'total_balance'))
        used = _first_number(data, ('used_balance', 'used', 'chargeBalance'))
        limit = _first_number(data, ('total_balance', 'totalBalance', 'limit'))
    if remaining is None and kind == 'moonshot' and isinstance(data, dict):
        # Moonshot 的返回可能是 {data: {available_balance: ...}}
        inner = data.get('data')
        if isinstance(inner, dict):
            remaining = _first_number(inner, ('available_balance', 'balance'))
    if remaining is None:
        return {
            'supported': True,
            'provider': kind,
            'detail': '接口可访问，但没有识别到余额字段',
            'entries': [],
            'fetched_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'raw': str(data)[:300],
        }
    amount = round(float(remaining), 2)
    return {
        'supported': True,
        'provider': kind,
        'kind': 'balance',
        'currency': currency,
        'remaining': amount,
        'used': None if used is None else round(float(used), 2),
        'limit': None if limit is None else round(float(limit), 2),
        'is_available': amount > 0,
        'entries': [{'currency': currency, 'total': f'{amount:.2f}'}],
        'elapsed_ms': int((time.time() - started) * 1000),
        'fetched_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'detail': '',
    }


def probe_provider(config: Dict[str, Any], *, with_models: bool = True,
                   with_balance: bool = True) -> Dict[str, Any]:
    """一次探测：真实补全 + 可选模型清单 + 可选余额。单项失败不抹掉其他结果。"""
    if not str(config.get('base_url') or '').strip():
        raise ProviderError('请先填写 Base URL')
    if not str(config.get('model') or '').strip():
        raise ProviderError('请先填写模型名称')
    client = ProviderClient({**config, 'temperature': 0, 'max_tokens': 16}, timeout=(8, 45))
    result = client.complete(
        '你是连通性测试助手，只回复“OK”。',
        [{'role': 'user', 'content': 'ping'}], max_tokens=16,
    )
    output: Dict[str, Any] = {
        'ok': True,
        'latency_ms': result.get('latency_ms'),
        'model': result.get('model'),
        'reply': (result.get('text') or '')[:200],
        'usage': result.get('usage') or {},
    }
    if with_models:
        try:
            fetched = fetch_models(config)
            output['models'] = fetched['models']
            output['models_endpoint'] = fetched['endpoint']
        except Exception as exc:
            output['models_error'] = str(exc)
    if with_balance:
        try:
            output['balance'] = fetch_balance(config)
        except Exception as exc:
            output['balance_error'] = str(exc)
    return output