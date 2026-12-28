"""本地 HTTPS 终止代理：给浏览器一个安全上下文，人脸 / 声纹登录才能用。

为什么需要它：``navigator.mediaDevices.getUserMedia`` 只在安全上下文（HTTPS 或
localhost）里开放，而 Waitress 本身不带 TLS；现场树莓派又没有 root 去装 nginx。

默认模式（HTTP 桥接）：
- 在客户端侧终止 TLS（``https://<ip>:8443``），回源到 ``127.0.0.1:6100`` 明文 HTTP；
- 强制覆盖写入真实客户端 ``X-Forwarded-For`` 与 ``X-Forwarded-Proto: https``（清除客户端伪造头），
  并附带本机共享令牌 ``X-Caos-Proxy-Token``（保存在 ``dd/tls/proxy_token``，不入 git），
  后端 ``TrustedProxyMiddleware`` 只信任带正确令牌的回环代理，防止外部伪造来源 IP；
- 对已知长度（Content-Length）的可压缩文本响应（CSS / JS / JSON / HTML / SVG 等）做 gzip，
  显著减少 ~316KB 主题 CSS 与静态资源的局域网传输量；
- SSE 流式回复（``text/event-stream``）、MJPEG 视频流（``multipart/``）、WebSocket（``Upgrade``）、
  chunked 响应、超大响应与文件下载**一律原样直通不缓冲**，实时性不受影响；
- 非 HTTP 流量或传 ``--tcp-passthrough`` 时自动退回旧版纯 TCP 字节转发。

零第三方依赖，证书和私钥放在 ``dd/tls/``（``dd/`` 不入库）。

用法::

    python deploy/https_proxy.py                          # 默认 0.0.0.0:8443 → 127.0.0.1:6100（启用 gzip/XFF）
    python deploy/https_proxy.py --no-gzip                # 保留 XFF 透传，关闭 gzip
    python deploy/https_proxy.py --tcp-passthrough        # 完全退回旧版纯 TCP 字节转发
    python deploy/https_proxy.py --port 443 8443          # 同时听 443 与 8443（443 需特权）
    python deploy/https_proxy.py --cert dd/tls/cert.pem --key dd/tls/key.pem
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gzip
import os
import secrets
import ssl
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CHUNK = 65536
MAX_HEAD_BYTES = 65536
DEFAULT_MAX_GZIP_BYTES = 2 * 1024 * 1024  # 超过 2 MiB 的响应不缓冲压缩
DEFAULT_MAX_PROXY_BODY_BYTES = 256 * 1024 * 1024  # 非 upgrade 桥接单请求体上限：256 MiB，超限 413

_HTTP_METHODS = (
    b'GET ', b'POST ', b'PUT ', b'DELETE ', b'HEAD ',
    b'PATCH ', b'OPTIONS ', b'CONNECT ', b'TRACE ',
)
_COMPRESSIBLE_APP_TYPES = {
    'application/javascript',
    'application/json',
    'image/svg+xml',
    'application/manifest+json',
    'application/xhtml+xml',
    'application/xml',
}
_HOP_BY_HOP_DROP = {
    'connection', 'keep-alive', 'proxy-connection', 'proxy-authenticate',
    'proxy-authorization', 'te', 'trailer', 'upgrade',
}


def resolve_proxy_token(explicit: str | None = None, create: bool = False) -> str:
    """解析代理共享令牌：显式参数 > CAOS_PROXY_TOKEN 环境变量 > dd/tls/proxy_token 文件。

    冷启动并发安全：使用 O_CREAT | O_EXCL 独占创建，绝不覆盖其他进程已写入的令牌；
    若并发撞车（FileExistsError），回读磁盘上胜出的令牌保证内存与文件一致。
    """
    if explicit and explicit.strip():
        return explicit.strip()
    env_tok = os.environ.get('CAOS_PROXY_TOKEN', '').strip()
    if env_tok:
        return env_tok
    token_file = ROOT / 'dd' / 'tls' / 'proxy_token'
    try:
        if token_file.exists():
            text = token_file.read_text(encoding='utf-8').strip()
            if text:
                return text
        if create:
            token_file.parent.mkdir(parents=True, exist_ok=True)
            text = secrets.token_urlsafe(32)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            try:
                fd = os.open(str(token_file), flags, 0o600)
            except FileExistsError:
                # 另一进程抢先落盘：重读它的令牌；若对方刚创建尚未写完，做极短有界重试
                for _ in range(20):
                    with contextlib.suppress(OSError):
                        existing = token_file.read_text(encoding='utf-8').strip()
                        if existing:
                            return existing
                    time.sleep(0.01)
                raise OSError('proxy_token_exists_but_unreadable')
            try:
                with contextlib.suppress(OSError):
                    os.chmod(token_file, 0o600)
                os.write(fd, text.encode('utf-8'))
            finally:
                with contextlib.suppress(OSError):
                    os.close(fd)
            return text
    except OSError as exc:
        print(f'[https] 读取/生成代理令牌失败（回退无令牌模式）: {exc}', file=sys.stderr, flush=True)
    return ''


def _safe_close(writer: asyncio.StreamWriter | None) -> None:
    if writer is None:
        return
    with contextlib.suppress(Exception):
        writer.close()


async def _close_and_wait(writer: asyncio.StreamWriter | None) -> None:
    if writer is None:
        return
    with contextlib.suppress(Exception):
        writer.close()
        await writer.wait_closed()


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


def _looks_like_http(data: bytes) -> bool:
    return any(data.startswith(m) for m in _HTTP_METHODS)


def _parse_headers(lines: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for line in lines:
        if ':' in line:
            k, v = line.split(':', 1)
            out.append((k.strip(), v.strip()))
    return out


def _header_map(headers: list[tuple[str, str]]) -> dict[str, str]:
    return {k.lower(): v for k, v in headers}


def _client_accepts_gzip(accept_encoding: str) -> bool:
    """按 RFC 9110 解析 Accept-Encoding，正确处理 gzip;q=0 与通配符。"""
    if not accept_encoding:
        return False
    star_q = None
    for item in accept_encoding.split(','):
        parts = [p.strip() for p in item.split(';') if p.strip()]
        if not parts:
            continue
        coding = parts[0].lower()
        q = 1.0
        for param in parts[1:]:
            if param.lower().startswith('q='):
                try:
                    q = float(param[2:].strip())
                except ValueError:
                    q = 0.0
        if coding == 'gzip':
            return q > 0
        if coding == '*':
            star_q = q
    return bool(star_q is not None and star_q > 0)


def _is_compressible_content_type(content_type: str) -> bool:
    base = (content_type or '').split(';', 1)[0].strip().lower()
    if not base or base == 'text/event-stream':
        return False
    if base in _COMPRESSIBLE_APP_TYPES:
        return True
    return base.startswith('text/')


def _build_forwarded_request_headers(
    req_line: str,
    headers: list[tuple[str, str]],
    peer_ip: str,
    proxy_token: str,
    keep_upgrade: bool = False,
    body_length: int | None = None,
) -> bytes:
    drop = {'x-forwarded-for', 'x-forwarded-proto', 'x-caos-proxy-token', 'proxy-connection'}
    if not keep_upgrade:
        # 非升级桥接统一剥离 hop-by-hop 与 Expect/Transfer-Encoding，配合单一 Content-Length 杜绝 CL+TE 走私
        drop |= {'connection', 'keep-alive', 'expect', 'transfer-encoding', 'te', 'trailer', 'upgrade', 'host'}
        if body_length is not None:
            drop.add('content-length')
    out = [req_line]
    conn_tokens: set[str] = set()
    host_val = ''
    for k, v in headers:
        kl = k.lower()
        if kl == 'connection':
            conn_tokens.update(t.strip().lower() for t in v.split(',') if t.strip())
        if kl == 'host':
            host_val = v
    drop |= conn_tokens
    for k, v in headers:
        if k.lower() not in drop:
            out.append(f'{k}: {v}')
    out.append(f'X-Forwarded-For: {peer_ip}')
    out.append('X-Forwarded-Proto: https')
    if host_val:
        out.append(f'X-Forwarded-Host: {host_val}')
    if host_val and not keep_upgrade:
        out.append(f'Host: {host_val}')
    if proxy_token:
        out.append(f'X-Caos-Proxy-Token: {proxy_token}')
    if body_length is not None and not keep_upgrade:
        out.append(f'Content-Length: {int(body_length)}')
    out.append('Connection: Upgrade' if keep_upgrade else 'Connection: close')
    return ('\r\n'.join(out) + '\r\n\r\n').encode('iso-8859-1')


def _build_response_head(
    status_line: str,
    headers: list[tuple[str, str]],
    *,
    new_content_length: int | None = None,
    add_gzip: bool = False,
) -> bytes:
    drop = {'connection', 'keep-alive', 'proxy-connection'}
    if new_content_length is not None:
        drop.add('content-length')
        drop.add('transfer-encoding')
    if add_gzip:
        drop.add('content-encoding')
    out = [status_line]
    vary_values: list[str] = []
    for k, v in headers:
        kl = k.lower()
        if kl in drop:
            continue
        if kl == 'vary':
            vary_values.append(v)
            continue
        out.append(f'{k}: {v}')
    if new_content_length is not None:
        out.append(f'Content-Length: {new_content_length}')
    if add_gzip:
        out.append('Content-Encoding: gzip')
        vary_values.append('Accept-Encoding')
    out.append('Connection: close')

    if vary_values:
        tokens: list[str] = []
        for v in vary_values:
            for t in v.split(','):
                t = t.strip()
                if t and t.lower() not in [x.lower() for x in tokens]:
                    tokens.append(t)
        if '*' not in tokens:
            out.append('Vary: ' + ', '.join(tokens))
        else:
            out.append('Vary: *')
    return ('\r\n'.join(out) + '\r\n\r\n').encode('iso-8859-1')


async def _read_chunked_request_body(
    reader: asyncio.StreamReader,
    initial: bytes,
    max_body_bytes: int,
    *,
    timeout: float = 30.0,
) -> bytes:
    """有界解码 chunked 请求体（消费扩展字段与 trailer）；超限抛 ValueError('too_large')。"""
    buf = bytearray(initial)
    out = bytearray()

    async def _readline() -> bytes:
        while True:
            idx = buf.find(b'\r\n')
            if idx >= 0:
                line = bytes(buf[:idx])
                del buf[:idx + 2]
                return line
            if len(buf) > MAX_HEAD_BYTES:
                raise ValueError('chunk_line_too_long')
            chunk = await asyncio.wait_for(reader.read(CHUNK), timeout=timeout)
            if not chunk:
                raise ValueError('eof_in_chunk_line')
            buf.extend(chunk)

    async def _readn(n: int) -> bytes:
        while len(buf) < n:
            chunk = await asyncio.wait_for(reader.read(CHUNK), timeout=timeout)
            if not chunk:
                raise ValueError('eof_in_chunk_data')
            buf.extend(chunk)
        data = bytes(buf[:n])
        del buf[:n]
        return data

    while True:
        size_line = await _readline()
        hex_part = size_line.split(b';', 1)[0].strip()
        if not hex_part:
            raise ValueError('empty_chunk_size')
        # RFC 9112 chunk-size = 1*HEXDIG：不接受 0x 前缀、+/- 号，且限制 <=16 位防超大整数运算
        if not (1 <= len(hex_part) <= 16) or not all(
            48 <= c <= 57 or 65 <= c <= 70 or 97 <= c <= 102 for c in hex_part
        ):
            raise ValueError('invalid_chunk_size')
        try:
            n = int(hex_part, 16)
        except ValueError as exc:
            raise ValueError('invalid_chunk_size') from exc
        if n < 0:
            raise ValueError('negative_chunk_size')
        if n == 0:
            while True:
                trailer = await _readline()
                if not trailer:
                    break
            break
        if len(out) + n > max_body_bytes:
            raise ValueError('too_large')
        out.extend(await _readn(n))
        if await _readn(2) != b'\r\n':
            raise ValueError('missing_chunk_crlf')
    return bytes(out)


def _validate_request_framing(
    headers: list[tuple[str, str]],
    max_body_bytes: int,
) -> tuple[int, str, bytes] | None:
    """前置严格校验 HTTP 请求分帧（RFC 9112 §3.3 / §6.3），不依赖后端兜底解析。

    在任何转发或回复 100 Continue 之前执行，命中任一异常即直接返回 (状态码, 状态文本, 正文)：
    - Content-Length 与 Transfer-Encoding 同时存在 → 400（请求走私特征）
    - 多个 Content-Length 头（哪怕数值相同）或非 ASCII 数字/超长数字串 → 400
    - Transfer-Encoding 不是且仅是单一的 chunked（如 gzip, chunked / identity）→ 400
    - Content-Length 超过 max_body_bytes → 413
    """
    cl_vals = [v.strip() for k, v in headers if k.lower() == 'content-length']
    te_vals = [v.strip().lower() for k, v in headers if k.lower() == 'transfer-encoding']
    if cl_vals and te_vals:
        return (400, 'Bad Request', b'Bad Request: ambiguous Content-Length and Transfer-Encoding')
    if len(cl_vals) > 1:
        return (400, 'Bad Request', b'Bad Request: multiple Content-Length headers')
    if cl_vals:
        cl = cl_vals[0]
        if not (cl.isascii() and cl.isdigit() and len(cl) <= 12):
            return (400, 'Bad Request', b'Bad Request: invalid Content-Length')
        if int(cl) > max_body_bytes:
            return (413, 'Payload Too Large', b'Payload Too Large')
    if te_vals:
        te_tokens = [t.strip() for t in ','.join(te_vals).split(',') if t.strip()]
        if te_tokens != ['chunked']:
            return (400, 'Bad Request', b'Bad Request: unsupported Transfer-Encoding')
    return None


async def _drain_client(reader: asyncio.StreamReader) -> None:
    """静默吞掉客户端在流式响应期间发来的数据；客户端断开（EOF/异常）时返回。"""
    with contextlib.suppress(Exception):
        while True:
            chunk = await reader.read(CHUNK)
            if not chunk:
                return


async def _handle_tcp_passthrough(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    first: bytes,
    upstream_host: str,
    upstream_port: int,
) -> None:
    upstream_reader = upstream_writer = None
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(upstream_host, upstream_port, limit=262144)
    except OSError as exc:
        print(f'[https] 上游 {upstream_host}:{upstream_port} 不可达：{exc}', flush=True)
        await _close_and_wait(client_writer)
        return
    try:
        upstream_writer.write(first)
        await upstream_writer.drain()
        await asyncio.gather(
            _pump(client_reader, upstream_writer),
            _pump(upstream_reader, client_writer),
        )
    except Exception:
        pass
    finally:
        await _close_and_wait(upstream_writer)
        await _close_and_wait(client_writer)


async def _handle(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    upstream_host: str,
    upstream_port: int,
    *,
    enable_gzip: bool = True,
    max_gzip_bytes: int = DEFAULT_MAX_GZIP_BYTES,
    proxy_token: str = '',
    tcp_passthrough: bool = False,
    max_body_bytes: int = DEFAULT_MAX_PROXY_BODY_BYTES,
) -> None:
    try:
        first = await asyncio.wait_for(client_reader.read(CHUNK), timeout=30.0)
    except Exception:
        await _close_and_wait(client_writer)
        return
    if not first:
        await _close_and_wait(client_writer)
        return

    if tcp_passthrough or not _looks_like_http(first):
        await _handle_tcp_passthrough(client_reader, client_writer, first, upstream_host, upstream_port)
        return

    peer_info = client_writer.get_extra_info('peername')
    peer_ip = str(peer_info[0]) if peer_info else '127.0.0.1'
    upstream_reader = upstream_writer = None
    try:
        buf = first
        while b'\r\n\r\n' not in buf:
            if len(buf) > MAX_HEAD_BYTES:
                await _close_and_wait(client_writer)
                return
            try:
                more = await asyncio.wait_for(client_reader.read(CHUNK), timeout=30.0)
            except Exception:
                more = b''
            if not more:
                break
            buf += more

        if b'\r\n\r\n' not in buf or len(buf) > MAX_HEAD_BYTES:
            await _close_and_wait(client_writer)
            return

        head_raw, body_rest = buf.split(b'\r\n\r\n', 1)
        req_lines = head_raw.decode('iso-8859-1', errors='replace').split('\r\n')
        req_parts = req_lines[0].split()
        if not req_parts:
            await _close_and_wait(client_writer)
            return
        method = req_parts[0].upper()
        headers = _parse_headers(req_lines[1:])
        hmap = _header_map(headers)

        # 前置分帧安全校验：畸形分帧绝不转发上游，也绝不先回 100 Continue 诱使客户端发送超大 body
        framing_err = _validate_request_framing(headers, max_body_bytes)
        if framing_err is not None:
            code, status_txt, eb = framing_err
            with contextlib.suppress(Exception):
                client_writer.write(
                    f'HTTP/1.1 {code} {status_txt}\r\nContent-Type: text/plain\r\nContent-Length: {len(eb)}\r\nConnection: close\r\n\r\n'.encode('iso-8859-1')
                    + eb
                )
                await client_writer.drain()
            await _close_and_wait(client_writer)
            return

        # WebSocket / HTTP Upgrade：保持长连接双向原始转发
        if 'upgrade' in hmap:
            new_head = _build_forwarded_request_headers(req_lines[0], headers, peer_ip, proxy_token, keep_upgrade=True)
            upstream_reader, upstream_writer = await asyncio.open_connection(upstream_host, upstream_port, limit=262144)
            upstream_writer.write(new_head + body_rest)
            await upstream_writer.drain()
            await asyncio.gather(
                _pump(client_reader, upstream_writer),
                _pump(upstream_reader, client_writer),
            )
            return

        expects_continue = hmap.get('expect', '').strip().lower() == '100-continue'
        if expects_continue:
            # 本地立即确认 100 Continue；expect 不传给上游，避免上游 100 被误读为最终响应
            with contextlib.suppress(Exception):
                client_writer.write(b'HTTP/1.1 100 Continue\r\n\r\n')
                await client_writer.drain()

        is_chunked_req = 'chunked' in hmap.get('transfer-encoding', '').lower()
        try:
            if is_chunked_req:
                body = await _read_chunked_request_body(client_reader, body_rest, max_body_bytes)
            else:
                cl_raw = hmap.get('content-length', '').strip()
                if cl_raw and not cl_raw.isdigit():
                    raise ValueError('bad_content_length')
                content_length = int(cl_raw) if cl_raw else 0
                if content_length > max_body_bytes:
                    raise ValueError('too_large')
                taken = min(len(body_rest), content_length)
                chunks: list[bytes] = []
                if taken > 0:
                    chunks.append(body_rest[:taken])
                remaining = content_length - taken
                while remaining > 0:
                    chunk = await asyncio.wait_for(client_reader.read(min(CHUNK, remaining)), timeout=60.0)
                    if not chunk:
                        raise ValueError('eof_in_body')
                    chunks.append(chunk)
                    remaining -= len(chunk)
                body = b''.join(chunks)
        except ValueError as exc:
            is_large = 'too_large' in str(exc)
            status_txt = '413 Payload Too Large' if is_large else '400 Bad Request'
            eb = b'Payload Too Large' if is_large else b'Bad Request'
            with contextlib.suppress(Exception):
                client_writer.write(
                    f'HTTP/1.1 {status_txt}\r\nContent-Type: text/plain\r\nContent-Length: {len(eb)}\r\nConnection: close\r\n\r\n'.encode('iso-8859-1')
                    + eb
                )
                await client_writer.drain()
            return
        except Exception:
            return

        new_req_head = _build_forwarded_request_headers(
            req_lines[0], headers, peer_ip, proxy_token, keep_upgrade=False, body_length=len(body)
        )
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection(
                upstream_host, upstream_port, limit=262144
            )
        except OSError as exc:
            print(f'[https] 上游 {upstream_host}:{upstream_port} 不可达：{exc}', flush=True)
            err_body = b'Bad Gateway'
            client_writer.write(
                b'HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\nContent-Length: '
                + str(len(err_body)).encode() + b'\r\nConnection: close\r\n\r\n' + err_body
            )
            with contextlib.suppress(Exception):
                await client_writer.drain()
            return

        upstream_writer.write(new_req_head + body)
        await upstream_writer.drain()

        # 读取上游最终响应头：循环跳过所有 1xx 信息性响应（如 100 Continue），101 除外
        try:
            while True:
                resp_raw_head = await asyncio.wait_for(upstream_reader.readuntil(b'\r\n\r\n'), timeout=45.0)
                cand_lines = resp_raw_head[:-4].decode('iso-8859-1', errors='replace').split('\r\n')
                try:
                    cand_status = int(cand_lines[0].split()[1])
                except (IndexError, ValueError):
                    cand_status = 0
                if 100 <= cand_status < 200 and cand_status != 101:
                    continue
                resp_lines = cand_lines
                status_line = cand_lines[0]
                status_code = cand_status
                break
        except Exception:
            return
        resp_headers = _parse_headers(resp_lines[1:])
        rmap = _header_map(resp_headers)
        resp_cl_str = rmap.get('content-length', '').strip()

        can_gzip = (
            enable_gzip
            and method != 'HEAD'
            and status_code == 200
            and 'upgrade' not in rmap
            and 'content-encoding' not in rmap
            and 'transfer-encoding' not in rmap
            and _is_compressible_content_type(rmap.get('content-type', ''))
            and _client_accepts_gzip(hmap.get('accept-encoding', ''))
            and resp_cl_str.isdigit()
            and 0 < int(resp_cl_str) <= max_gzip_bytes
        )

        if can_gzip:
            try:
                raw_body = await asyncio.wait_for(upstream_reader.readexactly(int(resp_cl_str)), timeout=45.0)
            except Exception:
                return
            comp = gzip.compress(raw_body, compresslevel=6, mtime=0)
            if len(comp) < len(raw_body):
                out_head = _build_response_head(
                    status_line, resp_headers, new_content_length=len(comp), add_gzip=True
                )
                client_writer.write(out_head + comp)
            else:
                out_head = _build_response_head(
                    status_line, resp_headers, new_content_length=len(raw_body), add_gzip=False
                )
                client_writer.write(out_head + raw_body)
            await client_writer.drain()
            return

        # 非压缩（SSE / MJPEG / chunked / 大文件 / 二进制）：保留原帧格式直通，并监控客户端断开防任务泄漏
        out_head = _build_response_head(status_line, resp_headers)
        client_writer.write(out_head)
        await client_writer.drain()
        pump_task = asyncio.create_task(_pump(upstream_reader, client_writer))
        watch_task = asyncio.create_task(_drain_client(client_reader))
        done, pending = await asyncio.wait({pump_task, watch_task}, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for t in done:
            with contextlib.suppress(Exception):
                t.exception()
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionResetError,
            BrokenPipeError, ssl.SSLError, OSError):
        pass
    finally:
        await _close_and_wait(upstream_writer)
        await _close_and_wait(client_writer)


async def start_proxy_server(
    host: str,
    port: int,
    upstream_host: str,
    upstream_port: int,
    *,
    cert: str,
    key: str,
    enable_gzip: bool = True,
    max_gzip_bytes: int = DEFAULT_MAX_GZIP_BYTES,
    proxy_token: str = '',
    tcp_passthrough: bool = False,
    max_body_bytes: int = DEFAULT_MAX_PROXY_BODY_BYTES,
) -> asyncio.AbstractServer:
    """创建并监听 HTTPS 代理（不阻塞；调用方负责 ``server.close()``）。"""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    with contextlib.suppress(Exception):
        context.set_alpn_protocols(['http/1.1'])

    def _cb(reader, writer):
        return _handle(
            reader, writer, upstream_host, upstream_port,
            enable_gzip=enable_gzip, max_gzip_bytes=max_gzip_bytes,
            proxy_token=proxy_token, tcp_passthrough=tcp_passthrough,
            max_body_bytes=max_body_bytes,
        )

    return await asyncio.start_server(
        _cb, host, port,
        ssl=context, ssl_handshake_timeout=15, limit=262144,
    )


async def _serve(args: argparse.Namespace) -> None:
    proxy_token = '' if args.tcp_passthrough else resolve_proxy_token(args.proxy_token, create=True)

    servers = []
    for port in args.port:
        try:
            server = await start_proxy_server(
                args.bind, port, args.upstream_host, args.upstream_port,
                cert=args.cert, key=args.key,
                enable_gzip=not args.no_gzip,
                max_gzip_bytes=args.max_gzip_bytes,
                proxy_token=proxy_token,
                tcp_passthrough=args.tcp_passthrough,
                max_body_bytes=max(1024 * 1024, int(getattr(args, 'max_body_mb', 256)) * 1024 * 1024),
            )
        except OSError as exc:
            # 典型场景：请求了 443 但没有绑定特权端口的权限；其它端口继续起
            print(f'[https] 端口 {port} 绑定失败：{exc}', file=sys.stderr, flush=True)
            continue
        servers.append(server)
        mode = 'TCP 透传' if args.tcp_passthrough else ('HTTP 桥接(gzip)' if not args.no_gzip else 'HTTP 桥接(仅 XFF)')
        print(f'[https] 监听 {args.bind}:{port} → http://{args.upstream_host}:{args.upstream_port}'
              f'  （{mode}，证书 {args.cert}）', flush=True)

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
    parser.add_argument('--no-gzip', action='store_true', help='关闭文本响应 gzip 压缩（保留真实 IP / 协议透传）')
    parser.add_argument('--max-gzip-bytes', type=int, default=DEFAULT_MAX_GZIP_BYTES,
                        help='单响应缓冲压缩的最大字节数（默认 2 MiB）')
    parser.add_argument('--max-body-mb', type=int, default=256,
                        help='桥接模式单请求体最大 MiB（默认 256 MiB，超限返回 413）')
    parser.add_argument('--proxy-token', default=None,
                        help='X-Caos-Proxy-Token 共享令牌（默认读环境变量 CAOS_PROXY_TOKEN 或 dd/tls/proxy_token）')
    parser.add_argument('--tcp-passthrough', action='store_true',
                        help='退回旧版纯 TCP 字节转发（不解析 HTTP、不压缩、不注入 XFF）')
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
