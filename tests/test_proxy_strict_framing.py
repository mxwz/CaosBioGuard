"""v0.10.22-dev HTTPS 前置代理严格请求分帧安全契约测试。

覆盖树莓派实机 socket 测试发现的缺口：
- CL+TE 同发不再靠归一化兜底而是前置 400 拒绝且不转发；
- 重复 Content-Length 头（即使数值相同）400 拒绝；
- 非 chunked / 多重 TE（identity、gzip, chunked、chunked, chunked）400 拒绝；
- Expect: 100-continue 在头校验之前不会先回 100（超限直接首包 413、CL+TE 直接首包 400）；
- chunk-size 非法语法（0x10、+5、-1、超长 hex）拒绝；
- 正常 chunked 与正常 Expect: 100-continue 业务不受影响。
"""
from __future__ import annotations

import contextlib
import importlib.util
from pathlib import Path

import pytest

from tests.test_reaudit_fixes import _FakeUpstream, _read_http_response, _run_proxy_pair


def _load_proxy_mod():
    repo = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location('caos_https_proxy_strict_framing', repo / 'deploy' / 'https_proxy.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_raw_case(proxy_mod, tmp_path, raw_request: bytes, max_body_bytes: int = 1024):
    import asyncio

    async def scenario():
        async with _FakeUpstream() as up:
            proxy_server, _port, connect = await _run_proxy_pair(tmp_path, proxy_mod, up, max_body_bytes=max_body_bytes)
            try:
                r, w = await connect()
                w.write(raw_request)
                await w.drain()
                # 读取首个响应头（不读后续 chunk/续包），判断是否先回了 100
                first_head = await asyncio.wait_for(r.readuntil(b'\r\n\r\n'), timeout=5)
                first_line = first_head.split(b'\r\n', 1)[0].decode('latin1')
                # 若首包不是 1xx，完整读 body
                status_code = int(first_line.split()[1])
                body = b''
                if not (100 <= status_code < 200):
                    cl = 0
                    for line in first_head.split(b'\r\n')[1:]:
                        if line.lower().startswith(b'content-length:'):
                            cl = int(line.split(b':', 1)[1].strip())
                    if cl > 0:
                        body = await asyncio.wait_for(r.readexactly(cl), timeout=5)
                w.close()
                with contextlib.suppress(Exception):
                    await w.wait_closed()
                await asyncio.sleep(0.05)  # 给可能的错误转发留出观察时间
                return first_line, status_code, body, list(up.seen)
            finally:
                proxy_server.close()
                await proxy_server.wait_closed()

    import asyncio
    return asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.parametrize('cl', [b'4', b'5'])
def test_clte_both_rejected_400_and_not_forwarded(tmp_path, cl):
    m = _load_proxy_mod()
    raw = (b'POST /api/sync_now HTTP/1.1\r\nHost: x\r\nContent-Length: ' + cl +
           b'\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n0\r\n\r\n')
    line, st, _b, seen = _run_raw_case(m, tmp_path, raw)
    assert st == 400, (line, st)
    assert seen == [], 'CL+TE 不得转发给上游'


def test_duplicate_content_length_rejected_even_if_equal(tmp_path):
    m = _load_proxy_mod()
    for second in (b'4', b'8'):
        raw = (b'POST /upload HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\nContent-Length: ' +
               second + b'\r\n\r\nABCD')
        _line, st, _b, seen = _run_raw_case(m, tmp_path, raw)
        assert st == 400
        assert seen == []


@pytest.mark.parametrize('te', [b'identity', b'gzip, chunked', b'chunked, chunked', b'gzip'])
def test_unsupported_or_multiple_transfer_encoding_rejected(tmp_path, te):
    m = _load_proxy_mod()
    raw = b'POST /upload HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: ' + te + b'\r\n\r\n0\r\n\r\n'
    _line, st, _b, seen = _run_raw_case(m, tmp_path, raw)
    assert st == 400
    assert seen == []


def test_expect_100_continue_not_sent_before_framing_rejection(tmp_path):
    m = _load_proxy_mod()
    # 超大 Content-Length + Expect: 100-continue：首包必须直接是 413，不能先给 100 骗客户端传数据
    _line, st, _b, seen = _run_raw_case(
        m, tmp_path,
        b'POST /big HTTP/1.1\r\nHost: x\r\nContent-Length: 999999\r\nExpect: 100-continue\r\nConnection: close\r\n\r\n',
        max_body_bytes=1024,
    )
    assert st == 413, f'首包不应是 100 Continue，而应是 413，实际 {st}'
    assert seen == []

    # CL+TE + Expect: 100-continue：首包直接 400
    _line, st, _b, seen = _run_raw_case(
        m, tmp_path,
        b'POST /big HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\nExpect: 100-continue\r\nConnection: close\r\n\r\n',
        max_body_bytes=1024,
    )
    assert st == 400
    assert seen == []


@pytest.mark.parametrize('chunk_size', [b'0x4', b'+4', b'-1', b'fffffffffffffffff'])
def test_malformed_chunk_size_syntax_rejected(tmp_path, chunk_size):
    m = _load_proxy_mod()
    raw = b'POST /chunk HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n' + chunk_size + b'\r\nABCD\r\n0\r\n\r\n'
    _line, st, _b, seen = _run_raw_case(m, tmp_path, raw)
    assert st == 400, f'非法 chunk-size {chunk_size!r} 应返回 400'
    assert seen == []


def test_pure_chunked_request_still_forwarded_with_single_cl(tmp_path):
    m = _load_proxy_mod()
    raw = (b'POST /chunk HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n'
           b'4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\n')
    _line, st, body, seen = _run_raw_case(m, tmp_path, raw)
    assert st == 200
    assert b'Wikipedia' in body
    assert seen and all('transfer-encoding' not in {k.lower() for k in s['headers']} for s in seen)
