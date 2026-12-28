"""终端本机 IPC：让同机的 Web 后台能**同步**请求「应用机位」，并当场拿到回执。

为什么不是命令文件：文件只能"投递 + 事后轮询"，终端忙的时候后台只能回 pending，
调用方拿不到确定结果。这里用回环 HTTP（仅 127.0.0.1、临时端口、一次性 token）：

- 不占固定端口，不会和别的服务撞；
- 只有本机进程能连，且要带 ``dd/live/ipc.json`` 里的 token；
- 请求返回时设备已经切完，回执是确定的。

命令文件仍保留为降级通道：终端没起 IPC（`--preview`、或启动失败）时后台退回文件。
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional

ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / 'dd' / 'live'
IPC_PATH = LIVE_DIR / 'ipc.json'
MAX_IPC_BODY = 1024 * 1024  # IPC 控制指令上限 1 MiB，防止慢连接/大包耗尽线程


class _Handler(BaseHTTPRequestHandler):
    server_version = 'CaosTerminalIpc/1'

    def log_message(self, *args):  # 静默：别把每次握手写进终端日志
        return

    def _send(self, code: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/ping':
            return self._send(200, {'ok': True, 'service': 'caos-terminal-ipc',
                                    'port': self.server.server_address[1]})
        return self._send(404, {'ok': False, 'message': 'not found'})

    def do_POST(self):
        route = getattr(self.server, 'ipc_routes', {}).get(self.path)
        if self.path != '/camera/apply' and route is None:
            return self._send(404, {'ok': False, 'message': 'not found'})
        token = self.headers.get('X-Caos-Ipc', '')
        if not hmac.compare_digest(token, getattr(self.server, 'ipc_token', '')):
            return self._send(403, {'ok': False, 'message': 'token 校验失败'})
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except (TypeError, ValueError):
            return self._send(400, {'ok': False, 'message': '非法 Content-Length'})
        if length < 0:
            return self._send(400, {'ok': False, 'message': '非法 Content-Length'})
        if length > MAX_IPC_BODY:
            return self._send(413, {'ok': False, 'message': '请求体过大'})
        try:
            payload = json.loads(self.rfile.read(length) or b'{}')
        except Exception:
            return self._send(400, {'ok': False, 'message': '请求体不是合法 JSON'})
        if not isinstance(payload, dict):
            return self._send(400, {'ok': False, 'message': '请求体必须是 JSON 对象'})
        try:
            handler = route or self.server.ipc_handler
            result = handler(payload) or {}
        except Exception as exc:
            return self._send(500, {'ok': False, 'message': f'执行失败：{exc}'})
        if not isinstance(result, dict):
            return self._send(500, {'ok': False, 'message': '处理函数没有返回结果'})
        return self._send(200, result)


class CameraIpcServer:
    """终端侧的最小 IPC：一个回环端口 + 一个 token。

    默认只服务「应用机位」；其他命令（如清空管理员 PIN）用 ``routes`` 追加，
    路径与处理函数一一对应，鉴权仍走同一个 token。
    """

    def __init__(self, handler: Callable[[Dict[str, Any]], Dict[str, Any]],
                 routes: Optional[Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]] = None) -> None:
        self._handler = handler
        self._routes = dict(routes or {})
        self.token = secrets.token_urlsafe(18)
        self.port = 0
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> int:
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        httpd.daemon_threads = True
        httpd.ipc_token = self.token
        httpd.ipc_handler = self._handler
        httpd.ipc_routes = self._routes
        self._httpd = httpd
        self.port = httpd.server_address[1]
        self._thread = threading.Thread(target=httpd.serve_forever,
                                        name='caos-camera-ipc', daemon=True)
        self._thread.start()
        self._publish()
        return self.port

    def _publish(self) -> None:
        try:
            LIVE_DIR.mkdir(parents=True, exist_ok=True)
            payload = {'port': self.port, 'token': self.token, 'pid': os.getpid(),
                       'ts': round(time.time(), 3), 'protocol': 1}
            tmp = IPC_PATH.with_name(f'{IPC_PATH.name}.{os.getpid()}.tmp')
            tmp.write_text(json.dumps(payload), encoding='utf-8')
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, IPC_PATH)
            try:
                os.chmod(IPC_PATH, 0o600)
            except OSError:
                pass
        except Exception:
            pass

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        try:
            IPC_PATH.unlink(missing_ok=True)
        except Exception:
            pass
