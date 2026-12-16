"""模型提供商适配层。

支持两类接口：
- ``openai``     OpenAI Chat Completions 兼容协议（DeepSeek / 通义千问 / 智谱 / Moonshot /
                 硅基流动 / OpenRouter / Ollama / vLLM / 各类 OneAPI 网关都走这一条）；
- ``anthropic``  Anthropic Messages 协议（Claude 官方与兼容网关）。

对外只暴露 ``stream_chat`` / ``complete`` 两个方法，把厂商差异收敛在内部：
调用方拿到的是与厂商无关的事件流（text / tool_calls / usage）。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, Iterable, List, Optional

import requests


class ProviderError(Exception):
    """模型调用失败（网络、鉴权、限流、协议不兼容）。"""

    def __init__(self, message: str, status: Optional[int] = None, detail: str = ''):
        super().__init__(message)
        self.status = status
        self.detail = detail


# ---------------------------------------------------------------------------
# 预设：只提供「填表提示」，不内置任何 API Key，公开仓库里也不会带作者凭据
# ---------------------------------------------------------------------------

PRESETS: List[Dict[str, Any]] = [
    {
        'key': 'deepseek', 'name': 'DeepSeek', 'kind': 'openai',
        'base_url': 'https://api.deepseek.com/v1',
        'models': ['deepseek-flash', 'deepseek-v4-pro', 'deepseek-chat', 'deepseek-reasoner'],
        'vision': True,
        'native_web_search': True,
        'note': 'deepseek-flash 支持原生联网搜索、图片输入与工具调用；旧模型名仍可手填',
    },
    {
        'key': 'dashscope', 'name': '通义千问（DashScope 兼容模式）', 'kind': 'openai',
        'base_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
        'models': ['qwen-plus', 'qwen-max', 'qwen-vl-max'],
        'vision': True,
        'note': '阿里云百炼控制台创建 Key；qwen-vl 系列可读图',
    },
    {
        'key': 'zhipu', 'name': '智谱 GLM', 'kind': 'openai',
        'base_url': 'https://open.bigmodel.cn/api/paas/v4',
        'models': ['glm-4-plus', 'glm-4v-plus', 'glm-4-flash'],
        'vision': True,
        'note': 'GLM-4V 支持图片输入',
    },
    {
        'key': 'moonshot', 'name': 'Moonshot Kimi', 'kind': 'openai',
        'base_url': 'https://api.moonshot.cn/v1',
        'models': ['moonshot-v1-8k', 'moonshot-v1-32k', 'moonshot-v1-128k'],
        'vision': False,
        'note': '长上下文见长，适合读日志与长报表',
    },
    {
        'key': 'siliconflow', 'name': '硅基流动 SiliconFlow', 'kind': 'openai',
        'base_url': 'https://api.siliconflow.cn/v1',
        'models': ['Qwen/Qwen2.5-72B-Instruct', 'deepseek-ai/DeepSeek-V3'],
        'vision': False,
        'note': '一个 Key 聚合多家开源模型',
    },
    {
        'key': 'openrouter', 'name': 'OpenRouter', 'kind': 'openai',
        'base_url': 'https://openrouter.ai/api/v1',
        'models': ['openai/gpt-4o-mini', 'anthropic/claude-3.5-sonnet'],
        'vision': True,
        'note': '聚合海外模型，注意网络可达性',
    },
    {
        'key': 'openai', 'name': 'OpenAI', 'kind': 'openai',
        'base_url': 'https://api.openai.com/v1',
        'models': ['gpt-4o-mini', 'gpt-4o'],
        'vision': True,
        'note': '官方接口，国内访问通常需要代理',
    },
    {
        'key': 'anthropic', 'name': 'Anthropic Claude', 'kind': 'anthropic',
        'base_url': 'https://api.anthropic.com',
        'models': ['claude-3-5-sonnet-latest', 'claude-3-5-haiku-latest'],
        'vision': True,
        'note': 'Messages 协议，工具调用与图片输入均支持',
    },
    {
        'key': 'ollama', 'name': 'Ollama（本机）', 'kind': 'openai',
        'base_url': 'http://127.0.0.1:11434/v1',
        'models': ['qwen2.5:7b', 'llama3.1:8b'],
        'vision': False,
        'note': '完全离线；先 ollama pull 模型，API Key 留空',
    },
    {
        'key': 'vllm', 'name': 'vLLM / 自建网关', 'kind': 'openai',
        'base_url': 'http://127.0.0.1:8000/v1',
        'models': ['Qwen/Qwen2.5-7B-Instruct'],
        'vision': False,
        'note': '兼容 OpenAI 协议的自建推理服务',
    },
    {
        'key': 'custom', 'name': '自定义（OpenAI 兼容）', 'kind': 'openai',
        'base_url': 'https://your-gateway.example.com/v1',
        'models': ['your-model'],
        'vision': True,
        'note': '任意 OpenAI 兼容网关，填完整 Base URL',
    },
]


def list_presets() -> List[Dict[str, Any]]:
    return [dict(item) for item in PRESETS]


def supports_native_web_search(config: Dict[str, Any]) -> bool:
    """判断是否启用厂商服务端联网搜索。

    DeepSeek 的 ``deepseek_web_search`` 由服务端执行，不需要本项目提供搜索源；
    管理员也可以在提供商卡片的 ``extra.native_web_search`` 里显式打开或关闭。
    """
    config = config or {}
    extra = config.get('extra') if isinstance(config.get('extra'), dict) else {}
    explicit = str(extra.get('native_web_search')).lower() in ('1', 'true', 'on', 'yes') \
        if 'native_web_search' in extra else None
    if str(config.get('kind') or 'openai').lower() != 'openai':
        return False
    if explicit is False:
        return False
    base_url = str(config.get('base_url') or '').lower()
    model = str(config.get('model') or '').strip().lower()
    flash_model = model == 'deepseek-flash' or model.startswith('deepseek-flash-') \
        or model.startswith('deepseek-v4-flash')
    if 'deepseek.com' in base_url:
        # DeepSeek 官方 Chat Completions 的 deepseek_web_search 目前要求 deepseek-flash；
        # 即使预设里勾了开关，换成 deepseek-chat 等旧模型也不能强行声明。
        return flash_model
    return bool(explicit)


def _citation_items(raw: Any) -> List[Dict[str, str]]:
    """把 OpenAI/DeepSeek 的 annotations 归一成标题 + URL。"""
    items: List[Dict[str, str]] = []
    seen = set()
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        body = entry.get('url_citation') if isinstance(entry.get('url_citation'), dict) else entry
        url = str(body.get('url') or '').strip()
        if not url or url in seen:
            continue
        seen.add(url)
        items.append({'url': url, 'title': str(body.get('title') or url).strip()[:200]})
    return items


def _server_call_citations(raw: Any) -> List[Dict[str, str]]:
    """从 DeepSeek ``server_tool_calls`` 的 sources/page 提取来源。"""
    collected: List[Dict[str, str]] = []
    for step in raw or []:
        if not isinstance(step, dict):
            continue
        for call in step.get('calls') or []:
            if not isinstance(call, dict):
                continue
            for source in call.get('sources') or []:
                collected.append(source)
            page = call.get('page')
            if isinstance(page, dict):
                collected.append(page)
    return _citation_items(collected)


def _merge_citations(*groups: List[Dict[str, str]]) -> List[Dict[str, str]]:
    merged: List[Dict[str, str]] = []
    seen = set()
    for group in groups:
        for item in group or []:
            url = str(item.get('url') or '').strip()
            if not url or url in seen:
                continue
            seen.add(url)
            merged.append({'url': url, 'title': str(item.get('title') or url)[:200]})
    return merged


def citations_markdown(citations: List[Dict[str, str]]) -> str:
    items = _merge_citations(citations)
    if not items:
        return ''
    lines = ['来源：']
    lines.extend(f'- [{item["title"]}]({item["url"]})' for item in items[:8])
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# 端点与消息格式
# ---------------------------------------------------------------------------

def resolve_endpoint(base_url: str, kind: str) -> str:
    """把用户填的 Base URL 补全成具体接口地址。"""
    url = (base_url or '').strip().rstrip('/')
    if not url:
        raise ProviderError('未配置 Base URL')
    if kind == 'anthropic':
        if url.endswith('/messages'):
            return url
        if url.endswith('/v1'):
            return url + '/messages'
        return url + '/v1/messages'
    # openai 兼容
    if url.endswith('/chat/completions'):
        return url
    if re.search(r'/v\d+[a-z]*$', url) or url.endswith('/openai'):
        return url + '/chat/completions'
    return url + '/v1/chat/completions'


def _data_url_image(url: str) -> Optional[Dict[str, str]]:
    """解析 data URL，返回 {mime, data}；非 data URL 返回 None。"""
    if not isinstance(url, str) or not url.startswith('data:image/'):
        return None
    header, _, payload = url.partition(',')
    mime = header[5:].split(';')[0] or 'image/png'
    return {'mime': mime, 'data': payload}


def _openai_content(message: Dict[str, Any]) -> Any:
    parts = message.get('parts')
    if not parts:
        return message.get('content') or ''
    blocks = []
    for part in parts:
        if part.get('type') == 'text':
            blocks.append({'type': 'text', 'text': part.get('text') or ''})
        elif part.get('type') == 'image':
            blocks.append({'type': 'image_url', 'image_url': {'url': part.get('url') or ''}})
    return blocks or (message.get('content') or '')


def build_openai_messages(system_prompt: str, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    output: List[Dict[str, Any]] = []
    if system_prompt:
        output.append({'role': 'system', 'content': system_prompt})
    for message in messages:
        role = message.get('role')
        if role == 'user':
            output.append({'role': 'user', 'content': _openai_content(message)})
        elif role == 'assistant':
            item: Dict[str, Any] = {'role': 'assistant', 'content': message.get('content') or ''}
            calls = message.get('tool_calls') or []
            if calls:
                if not item['content']:
                    item['content'] = None
                item['tool_calls'] = [
                    {
                        'id': call.get('id') or f'call_{index}',
                        'type': 'function',
                        'function': {
                            'name': call.get('name') or '',
                            'arguments': call.get('arguments') or '{}',
                        },
                    }
                    for index, call in enumerate(calls)
                ]
            output.append(item)
        elif role == 'tool':
            output.append({
                'role': 'tool',
                'tool_call_id': message.get('tool_call_id') or '',
                'content': message.get('content') or '',
            })
    return output


def _append_anthropic(message_list: List[Dict[str, Any]], role: str, blocks: List[Dict[str, Any]]) -> None:
    """Anthropic 要求 user / assistant 交替；连续同角色合并成一条。"""
    if message_list and message_list[-1]['role'] == role:
        message_list[-1]['content'].extend(blocks)
    else:
        message_list.append({'role': role, 'content': blocks})


def build_anthropic_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    output: List[Dict[str, Any]] = []
    for message in messages:
        role = message.get('role')
        if role == 'user':
            blocks: List[Dict[str, Any]] = []
            parts = message.get('parts')
            if parts:
                for part in parts:
                    if part.get('type') == 'text':
                        blocks.append({'type': 'text', 'text': part.get('text') or ''})
                    elif part.get('type') == 'image':
                        image = _data_url_image(part.get('url') or '')
                        if image:
                            blocks.append({
                                'type': 'image',
                                'source': {
                                    'type': 'base64',
                                    'media_type': image['mime'],
                                    'data': image['data'],
                                },
                            })
            else:
                blocks.append({'type': 'text', 'text': message.get('content') or ''})
            _append_anthropic(output, 'user', blocks)
        elif role == 'assistant':
            blocks = []
            if message.get('content'):
                blocks.append({'type': 'text', 'text': message.get('content')})
            for call in message.get('tool_calls') or []:
                try:
                    arguments = json.loads(call.get('arguments') or '{}')
                except (TypeError, ValueError):
                    arguments = {}
                blocks.append({
                    'type': 'tool_use',
                    'id': call.get('id') or '',
                    'name': call.get('name') or '',
                    'input': arguments,
                })
            if blocks:
                _append_anthropic(output, 'assistant', blocks)
        elif role == 'tool':
            block = {
                'type': 'tool_result',
                'tool_use_id': message.get('tool_call_id') or '',
                'content': message.get('content') or '',
            }
            _append_anthropic(output, 'user', [block])
    # Anthropic 要求首条为 user
    while output and output[0]['role'] != 'user':
        output.pop(0)
    return output


def _friendly_http_error(status: int, body: str) -> ProviderError:
    text = (body or '').strip().replace('\n', ' ')[:300]
    if status == 401 or status == 403:
        message = '鉴权失败：API Key 无效或无权限'
    elif status == 404:
        message = '接口不存在：请检查 Base URL 与模型名'
    elif status == 429:
        message = '触发限流或额度不足，请稍后再试'
    elif status >= 500:
        message = f'上游服务异常（HTTP {status}）'
    else:
        message = f'请求失败（HTTP {status}）'
    return ProviderError(message, status=status, detail=text)


class ProviderClient:
    """一个已配置提供商的调用客户端。"""

    def __init__(self, config: Dict[str, Any], timeout: tuple = (10, 180)):
        self.config = dict(config or {})
        self.kind = str(self.config.get('kind') or 'openai').lower()
        self.base_url = str(self.config.get('base_url') or '')
        self.model = str(self.config.get('model') or '')
        self.api_key = str(self.config.get('api_key') or '')
        self.native_web_search = supports_native_web_search(self.config)
        self.temperature = float(self.config.get('temperature') or 0.3)
        self.max_tokens = int(self.config.get('max_tokens') or 2048)
        self.timeout = timeout
        self._session = requests.Session()

    # ------------------------------------------------------------------
    def _headers(self) -> Dict[str, str]:
        extra = (self.config.get('extra') or {}).get('headers') or {}
        headers = {'Content-Type': 'application/json'}
        if self.kind == 'anthropic':
            headers['anthropic-version'] = '2023-06-01'
            if self.api_key:
                headers['x-api-key'] = self.api_key
        else:
            if self.api_key:
                headers['Authorization'] = f'Bearer {self.api_key}'
        for key, value in extra.items():
            if isinstance(value, str) and value:
                headers[str(key)] = value
        return headers

    def _payload(self, system_prompt: str, messages: List[Dict[str, Any]],
                 tools: Optional[List[Dict[str, Any]]], stream: bool,
                 max_tokens: Optional[int] = None) -> Dict[str, Any]:
        limit = int(max_tokens or self.max_tokens)
        if self.kind == 'anthropic':
            payload: Dict[str, Any] = {
                'model': self.model,
                'max_tokens': limit,
                'temperature': self.temperature,
                'messages': build_anthropic_messages(messages),
                'stream': stream,
            }
            if system_prompt:
                payload['system'] = system_prompt
            if tools:
                payload['tools'] = [
                    {
                        'name': (tool.get('function') or tool).get('name'),
                        'description': (tool.get('function') or tool).get('description') or '',
                        'input_schema': (tool.get('function') or tool).get('parameters')
                        or {'type': 'object', 'properties': {}},
                    }
                    for tool in tools
                    if (tool.get('function') or tool).get('name')
                ]
            return payload

        payload = {
            'model': self.model,
            'messages': build_openai_messages(system_prompt, messages),
            'temperature': self.temperature,
            'max_tokens': limit,
            'stream': stream,
        }
        requested_tools = tools
        tools = list(tools or [])
        if self.native_web_search and requested_tools is not None and not any(
            isinstance(tool, dict) and tool.get('type') == 'deepseek_web_search' for tool in tools
        ):
            # DeepSeek 的服务端联网工具：搜索与抓取都在厂商侧完成，客户端无需执行。
            tools.append({'type': 'deepseek_web_search'})
        if tools:
            payload['tools'] = tools
            payload['tool_choice'] = 'auto'
        return payload

    # ------------------------------------------------------------------
    def stream_chat(self, system_prompt: str, messages: List[Dict[str, Any]],
                    tools: Optional[List[Dict[str, Any]]] = None,
                    cancel_event=None, on_open=None) -> Iterable[Dict[str, Any]]:
        """流式调用，产出与厂商无关的事件。

        ``cancel_event`` 为 ``threading.Event``，置位后立即停止消费流；
        ``on_open(response)`` 在拿到响应对象时回调，方便调用方在取消时关闭底层连接。
        """
        if cancel_event is not None and cancel_event.is_set():
            return
        url = resolve_endpoint(self.base_url, self.kind)
        payload = self._payload(system_prompt, messages, tools, stream=True)
        try:
            response = self._session.post(
                url, headers=self._headers(), json=payload, timeout=self.timeout, stream=True,
            )
        except requests.RequestException as exc:
            raise ProviderError(f'无法连接模型服务：{exc}') from exc

        if on_open is not None:
            try:
                on_open(response)
            except Exception:
                pass
        if cancel_event is not None and cancel_event.is_set():
            try:
                response.close()
            except Exception:
                pass
            return

        try:
            if response.status_code >= 400:
                body = ''
                try:
                    body = response.text
                except Exception:
                    pass
                raise _friendly_http_error(response.status_code, body)

            content_type = (response.headers.get('Content-Type') or '').lower()
            if 'text/event-stream' not in content_type:
                # 部分网关忽略 stream 参数，直接回整包 JSON
                try:
                    data = response.json()
                except ValueError as exc:
                    raise ProviderError('模型返回了无法解析的响应') from exc
                yield from self._consume_full(data)
                return

            if self.kind == 'anthropic':
                yield from self._stream_anthropic(response)
            else:
                yield from self._stream_openai(response)
        finally:
            try:
                response.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    def _stream_openai(self, response) -> Iterable[Dict[str, Any]]:
        calls: Dict[int, Dict[str, str]] = {}
        usage: Dict[str, Any] = {}
        citations: List[Dict[str, str]] = []
        for raw_line in response.iter_lines(decode_unicode=False):
            if not raw_line:
                continue
            line = raw_line.decode('utf-8', errors='ignore').strip()
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if data == '[DONE]':
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if chunk.get('error'):
                error = chunk.get('error') or {}
                raise ProviderError(error.get('message') or '模型返回错误')
            if chunk.get('usage'):
                usage = chunk['usage']
            for choice in chunk.get('choices') or []:
                delta = choice.get('delta') or {}
                text = delta.get('content')
                if isinstance(text, str) and text:
                    yield {'type': 'text', 'text': text}
                annotations = delta.get('annotations')
                if annotations:
                    citations = _merge_citations(citations, _citation_items(annotations))
                server_calls = delta.get('server_tool_calls')
                if server_calls:
                    citations = _merge_citations(citations, _server_call_citations(server_calls))
                for call_delta in delta.get('tool_calls') or []:
                    index = int(call_delta.get('index') or 0)
                    item = calls.setdefault(index, {'id': '', 'name': '', 'arguments': ''})
                    if call_delta.get('id'):
                        item['id'] = call_delta['id']
                    function = call_delta.get('function') or {}
                    if function.get('name'):
                        item['name'] = function['name']
                    if function.get('arguments'):
                        item['arguments'] += function['arguments']
        if calls:
            yield {'type': 'tool_calls', 'calls': self._finalize_calls(calls)}
        if citations:
            yield {'type': 'citations', 'citations': citations}
        if usage:
            yield {'type': 'usage', 'usage': usage}

    @staticmethod
    def _finalize_calls(calls: Dict[int, Dict[str, str]]) -> List[Dict[str, str]]:
        result = []
        for index in sorted(calls):
            item = calls[index]
            result.append({
                'id': item.get('id') or f'call_{index}',
                'name': item.get('name') or '',
                'arguments': item.get('arguments') or '{}',
            })
        return result

    def _stream_anthropic(self, response) -> Iterable[Dict[str, Any]]:
        blocks: Dict[int, Dict[str, str]] = {}
        usage: Dict[str, Any] = {}
        event_name = ''
        for raw_line in response.iter_lines(decode_unicode=False):
            if not raw_line:
                event_name = ''
                continue
            line = raw_line.decode('utf-8', errors='ignore').strip()
            if line.startswith('event:'):
                event_name = line[6:].strip()
                continue
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            try:
                payload = json.loads(data)
            except ValueError:
                continue
            kind = payload.get('type') or event_name

            if kind == 'content_block_start':
                index = int(payload.get('index') or 0)
                block = payload.get('content_block') or {}
                if block.get('type') == 'tool_use':
                    blocks[index] = {
                        'id': block.get('id') or f'call_{index}',
                        'name': block.get('name') or '',
                        'arguments': '',
                    }
                elif block.get('type') == 'text' and block.get('text'):
                    yield {'type': 'text', 'text': block['text']}
            elif kind == 'content_block_delta':
                index = int(payload.get('index') or 0)
                delta = payload.get('delta') or {}
                if delta.get('type') == 'text_delta' and delta.get('text'):
                    yield {'type': 'text', 'text': delta['text']}
                elif delta.get('type') == 'input_json_delta':
                    item = blocks.setdefault(index, {'id': f'call_{index}', 'name': '', 'arguments': ''})
                    item['arguments'] += delta.get('partial_json') or ''
            elif kind == 'message_start':
                usage.update((payload.get('message') or {}).get('usage') or {})
            elif kind == 'message_delta':
                usage.update(payload.get('usage') or {})
            elif kind == 'error':
                error = payload.get('error') or {}
                raise ProviderError(error.get('message') or '模型返回错误')
        if blocks:
            yield {'type': 'tool_calls', 'calls': self._finalize_calls(blocks)}
        if usage:
            yield {'type': 'usage', 'usage': usage}

    # ------------------------------------------------------------------
    def _consume_full(self, data: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
        if self.kind == 'anthropic':
            for block in data.get('content') or []:
                if block.get('type') == 'text' and block.get('text'):
                    yield {'type': 'text', 'text': block['text']}
            calls = [
                {
                    'id': block.get('id') or f'call_{index}',
                    'name': block.get('name') or '',
                    'arguments': json.dumps(block.get('input') or {}, ensure_ascii=False),
                }
                for index, block in enumerate(data.get('content') or [])
                if block.get('type') == 'tool_use'
            ]
            if calls:
                yield {'type': 'tool_calls', 'calls': calls}
            if data.get('usage'):
                yield {'type': 'usage', 'usage': data['usage']}
            return

        choices = data.get('choices') or []
        if choices:
            message = choices[0].get('message') or {}
            if message.get('content'):
                yield {'type': 'text', 'text': message['content']}
            citations = _merge_citations(
                _citation_items(message.get('annotations')),
                _server_call_citations(message.get('server_tool_calls')),
            )
            if citations:
                yield {'type': 'citations', 'citations': citations}
            calls = []
            for index, call in enumerate(message.get('tool_calls') or []):
                function = call.get('function') or {}
                calls.append({
                    'id': call.get('id') or f'call_{index}',
                    'name': function.get('name') or '',
                    'arguments': function.get('arguments') or '{}',
                })
            if calls:
                yield {'type': 'tool_calls', 'calls': calls}
        if data.get('usage'):
            yield {'type': 'usage', 'usage': data['usage']}

    # ------------------------------------------------------------------
    def complete(self, system_prompt: str, messages: List[Dict[str, Any]],
                 max_tokens: int = 64) -> Dict[str, Any]:
        """非流式补全，用于「测试连接」与标题生成。"""
        url = resolve_endpoint(self.base_url, self.kind)
        payload = self._payload(system_prompt, messages, None, stream=False, max_tokens=max_tokens)
        started = time.time()
        try:
            response = self._session.post(url, headers=self._headers(), json=payload, timeout=(8, 60))
        except requests.RequestException as exc:
            raise ProviderError(f'无法连接模型服务：{exc}') from exc
        if response.status_code >= 400:
            raise _friendly_http_error(response.status_code, response.text)
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError('模型返回了无法解析的响应') from exc

        text = ''
        if self.kind == 'anthropic':
            for block in data.get('content') or []:
                if block.get('type') == 'text':
                    text += block.get('text') or ''
        else:
            choices = data.get('choices') or []
            if choices:
                text = (choices[0].get('message') or {}).get('content') or ''
        return {
            'text': text.strip(),
            'latency_ms': int((time.time() - started) * 1000),
            'model': data.get('model') or self.model,
            'usage': data.get('usage') or {},
        }