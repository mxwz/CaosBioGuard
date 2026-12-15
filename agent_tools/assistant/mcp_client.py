"""最小可用的 MCP（Model Context Protocol）客户端。

只实现助手真正需要的三个方法：``initialize`` / ``tools/list`` / ``tools/call``，
传输走 Streamable HTTP（POST JSON-RPC 2.0），同时兼容：
- 直接返回 ``application/json`` 的服务端；
- 以 ``text/event-stream`` 分块返回的服务端；
- 需要回传 ``Mcp-Session-Id`` 的有状态服务端。

不引入官方 SDK，避免给边缘端增加依赖；出错统一抛 :class:`MCPError`。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import requests

MCP_PROTOCOL_VERSION = '2025-06-18'


class MCPError(Exception):
    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        self.code = code


def _parse_sse(text: str) -> Optional[Dict[str, Any]]:
    """从 SSE 响应里取出最后一条 JSON-RPC 消息。"""
    last = None
    for line in (text or '').splitlines():
        line = line.strip()
        if not line.startswith('data:'):
            continue
        payload = line[5:].strip()
        if not payload or payload == '[DONE]':
            continue
        try:
            last = json.loads(payload)
        except ValueError:
            continue
    return last


class MCPClient:
    def __init__(self, url: str, token: str = '', timeout: float = 25.0, headers: Optional[Dict[str, str]] = None):
        self.url = (url or '').strip()
        self.token = (token or '').strip()
        self.timeout = timeout
        self.headers = dict(headers or {})
        self.session_id = ''
        self._rpc_id = 0
        self._session = requests.Session()

    # ------------------------------------------------------------------
    def _headers(self) -> Dict[str, str]:
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json, text/event-stream',
        }
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        if self.session_id:
            headers['Mcp-Session-Id'] = self.session_id
        headers.update({k: v for k, v in self.headers.items() if isinstance(v, str) and v})
        return headers

    def _post(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            response = self._session.post(
                self.url, headers=self._headers(), json=payload, timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise MCPError(f'无法连接 MCP 服务：{exc}') from exc

        session_id = response.headers.get('Mcp-Session-Id')
        if session_id:
            self.session_id = session_id

        if response.status_code >= 400:
            raise MCPError(f'MCP 服务返回 HTTP {response.status_code}', code=response.status_code)

        if not response.content:
            return None

        content_type = (response.headers.get('Content-Type') or '').lower()
        if 'text/event-stream' in content_type:
            return _parse_sse(response.text)
        try:
            return response.json()
        except ValueError:
            parsed = _parse_sse(response.text)
            if parsed is None:
                raise MCPError('MCP 服务返回了无法解析的响应')
            return parsed

    # ------------------------------------------------------------------
    def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._rpc_id += 1
        payload = {'jsonrpc': '2.0', 'id': self._rpc_id, 'method': method, 'params': params or {}}
        data = self._post(payload)
        if data is None:
            return {}
        if isinstance(data, list):
            data = next((item for item in data if item.get('id') == self._rpc_id), data[0] if data else {})
        error = data.get('error')
        if error:
            raise MCPError(error.get('message') or 'MCP 调用失败', code=error.get('code'))
        return data.get('result') or {}

    def _notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        payload = {'jsonrpc': '2.0', 'method': method, 'params': params or {}}
        try:
            self._post(payload)
        except MCPError:
            # 通知失败不影响主流程
            pass

    # ------------------------------------------------------------------
    def initialize(self) -> Dict[str, Any]:
        result = self._rpc('initialize', {
            'protocolVersion': MCP_PROTOCOL_VERSION,
            'capabilities': {},
            'clientInfo': {'name': 'CaosBioGuard', 'version': '1.0.0'},
        })
        self._notify('notifications/initialized')
        return result

    def list_tools(self) -> List[Dict[str, Any]]:
        result = self._rpc('tools/list', {})
        tools = []
        for item in result.get('tools') or []:
            name = str(item.get('name') or '').strip()
            if not name:
                continue
            tools.append({
                'name': name,
                'description': str(item.get('description') or ''),
                'input_schema': item.get('inputSchema') or {'type': 'object', 'properties': {}},
            })
        return tools

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        result = self._rpc('tools/call', {'name': name, 'arguments': arguments or {}})
        texts: List[str] = []
        for item in result.get('content') or []:
            if item.get('type') == 'text':
                texts.append(str(item.get('text') or ''))
            elif item.get('type') == 'resource':
                resource = item.get('resource') or {}
                texts.append(str(resource.get('text') or resource.get('uri') or ''))
        structured = result.get('structuredContent')
        return {
            'text': '\n'.join(t for t in texts if t),
            'structured': structured,
            'is_error': bool(result.get('isError')),
        }

    def test(self) -> Dict[str, Any]:
        info = self.initialize()
        tools = self.list_tools()
        return {
            'server': info.get('serverInfo') or {},
            'protocol': info.get('protocolVersion') or '',
            'tools': tools,
        }