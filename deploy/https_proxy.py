"""本地 HTTPS 终止代理：给浏览器一个安全上下文，人脸 / 声纹登录才能用。

为什么需要它：``navigator.mediaDevices.getUserMedia`` 只在安全上下文（HTTPS 或
localhost）里开放，而 Waitress 本身不带 TLS；现场树莓派又没有 root 去装 nginx。
这里用纯标准库（asyncio + ssl）把 ``https://<ip>:8443`` 的字节流原样转给
``127.0.0.1:6100`` 的明文后台，TLS 只在客户端一侧终止。

- 不做 HTTP 解析，纯 TCP 转发，WebSocket / 长连接 / 大文件上传都不受影响；
- 自签证书即可：浏览器点一次“继续访问”之后仍是安全上下文；
- 无第三方依赖，证书和私钥放在 ``dd/tls/``（``dd/`` 不入库）。

用法::

    python deploy/https_proxy.py                          # 默认 0.0.0.0:8443 → 127.0.0.1:6100
    python deploy/https_proxy.py --port 443 8443          # 同时听 443 与 8443（443 需特权）
    python deploy/https_proxy.py --cert dd/tls/cert.pem --key dd/tls/key.pem
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ssl
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CHUNK = 65536


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """单向搬运字节，任意一侧断开就收工。"""
    try:
        while True:
            chunk = await reader.read(CHUNK)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError, ssl.SSLError,
            asyncio.IncompleteReadError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _handle(client_reader: asyncio.StreamReader,
                  client_writer: asyncio.StreamWriter,
                  upstream_host: str,
                  upstream_port: int) -> None:
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(upstream_host, upstream_port)
    except OSError as exc:
        print(f'[https] 上游 {upstream_host}:{upstream_port} 不可达：{exc}', flush=True)
        with contextlib.suppress(Exception):
            client_writer.close()
        return

    await asyncio.gather(
        _pump(client_reader, upstream_writer),
        _pump(upstream_reader, client_writer),
    )
    with contextlib.suppress(Exception):
        await client_writer.wait_closed()


async def _serve(args: argparse.Namespace) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(args.cert, args.key)

    servers = []
    for port in args.port:
        try:
            server = await asyncio.start_server(
                lambda reader, writer: _handle(reader, writer, args.upstream_host, args.upstream_port),
                args.bind,
                port,
                ssl=context,
                ssl_handshake_timeout=15,
            )
        except OSError as exc:
            # 典型场景：请求了 443 但没有绑定特权端口的权限；其它端口继续起
            print(f'[https] 端口 {port} 绑定失败：{exc}', file=sys.stderr, flush=True)
            continue
        servers.append(server)
        print(f'[https] 监听 {args.bind}:{port} → http://{args.upstream_host}:{args.upstream_port}'
              f'  （证书 {args.cert}）', flush=True)

    if not servers:
        raise OSError('没有任何端口监听成功')

    await asyncio.gather(*(server.serve_forever() for server in servers))


def main() -> int:
    parser = argparse.ArgumentParser(description='Caos BioGuard 本地 HTTPS 终止代理（标准库实现）')
    parser.add_argument('--bind', default='0.0.0.0', help='监听地址，默认 0.0.0.0')
    parser.add_argument('--port', type=int, nargs='+', default=[8443],
                        help='监听端口，可给多个：--port 443 8443；默认 8443')
    parser.add_argument('--upstream-host', default='127.0.0.1', help='回源地址，默认 127.0.0.1')
    parser.add_argument('--upstream-port', type=int, default=6100, help='回源端口，默认 6100')
    parser.add_argument('--cert', default=str(ROOT / 'dd' / 'tls' / 'cert.pem'), help='证书链路径')
    parser.add_argument('--key', default=str(ROOT / 'dd' / 'tls' / 'key.pem'), help='私钥路径')
    args = parser.parse_args()

    for path in (args.cert, args.key):
        if not Path(path).exists():
            print(f'[https] 缺少证书文件：{path}', file=sys.stderr, flush=True)
            return 2

    try:
        asyncio.run(_serve(args))
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print(f'[https] 启动失败：{exc}', file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())