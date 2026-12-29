"""边缘侧接口共用的鉴权与「本机终端 IPC」小工具。

机位服务和安全服务都要回答同一个问题：
1. 这次请求是不是有权限的（复用云边同步的 HMAC，没配密钥时退化为 Bearer token）；
2. 端侧界面到底在不在跑（只有它起了本机 IPC，才能给出确定回执）。

集中在这里，避免两个蓝图各写一份鉴权、慢慢走样。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

from flask import Request


def sync_secret(config_manager) -> str:
    return (os.environ.get('CAOS_SYNC_HMAC_SECRET')
            or os.environ.get('CAOS_HMAC_SECRET')
            or str((config_manager.get_section('Sync') or {}).get('hmac_secret') or '')
            or str((config_manager.get_section('Security') or {}).get('sync_hmac_secret') or '')
            or str((config_manager.get_section('Sync') or {}).get('secret') or ''))


def sync_token(config_manager) -> str:
    # 与 web_admin.app._expected_token('sync')、managers._sync_bearer 保持完全一致的优先级
    return (os.environ.get('CAOS_SYNC_TOKEN')
            or str((config_manager.get_section('Security') or {}).get('sync_token') or '')
            or str((config_manager.get_section('Sync') or {}).get('token') or '')
            or str(config_manager.get_web_admin_config().get('token') or ''))


def authorized(config_manager, request: Request) -> bool:
    """HMAC V2 优先（绑定 method + path/query + body + nonce，配了 secret 就必须带 V2 签名），否则看 Bearer token。

    仅当显式设置 ``CAOS_SYNC_ALLOW_LEGACY=1`` 或 ``[Sync] allow_legacy_signature=true`` 时才兼容旧 V1。
    """
    try:
        from web_admin.device_guard import secret_candidates
        secrets_list = secret_candidates(config_manager)
    except Exception:
        secrets_list = []
    if not secrets_list:
        single = sync_secret(config_manager)
        if single:
            secrets_list = [single]
    if secrets_list:
        from biometrics.sync import allow_legacy_signature, verify_request_signature
        try:
            allow_legacy = allow_legacy_signature(config_manager)
        except Exception:
            allow_legacy = allow_legacy_signature(None)
        raw_q = request.query_string.decode('utf-8', errors='replace') if request.query_string else ''
        target = request.path + (f'?{raw_q}' if raw_q else '')
        ok, _reason = verify_request_signature(
            secrets_list, request.method, target, request.get_data(cache=True),
            request.headers, allow_legacy=allow_legacy, path_decoded=True)
        return bool(ok)
    token = sync_token(config_manager)
    if not token:
        return False
    auth = request.headers.get('Authorization', '')
    if not auth.startswith('Bearer '):
        return False
    return hmac.compare_digest(auth[7:].strip(), token)


def ipc_info(live_dir: Path) -> Optional[Dict[str, Any]]:
    try:
        info = json.loads((Path(live_dir) / 'ipc.json').read_text(encoding='utf-8'))
    except (TypeError, ValueError, OSError, json.JSONDecodeError):
        return None
    try:
        port = int(info.get('port') or 0)
        token = str(info.get('token') or '')
    except (TypeError, ValueError, AttributeError):
        return None
    if port <= 0 or not token:
        return None
    return {'port': port, 'token': token}


def ipc_alive(live_dir: Path) -> bool:
    """ping 一下回环端口：文件里的 ts 只在启动时写一次，不能用它判断在线。"""
    info = ipc_info(live_dir)
    if not info:
        return False
    try:
        import urllib.request
        with urllib.request.urlopen(
                f'http://127.0.0.1:{info["port"]}/ping', timeout=0.6) as resp:
            data = json.loads(resp.read() or b'{}')
        return str(data.get('service') or '') == 'caos-terminal-ipc'
    except Exception:
        return False


def ipc_post(live_dir: Path, path: str, payload: Optional[Dict[str, Any]] = None,
             timeout: float = 5.0) -> Optional[Dict[str, Any]]:
    """向端侧 IPC 发一条命令；端侧没起 IPC 或执行失败都返回 None（不做离线降级）。"""
    info = ipc_info(live_dir)
    if not info:
        return None
    body = json.dumps(payload or {}).encode('utf-8')
    try:
        import urllib.error
        import urllib.request
        req = urllib.request.Request(
            f'http://127.0.0.1:{info["port"]}{path}', data=body,
            headers={'Content-Type': 'application/json', 'X-Caos-Ipc': info['token']})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read() or b'{}')
        return data if isinstance(data, dict) else None
    except urllib.error.HTTPError as exc:
        # 端侧自己回了 4xx/5xx（例如"终端忙"）：把它的说明原样带回去，比一句 None 有用
        try:
            data = json.loads(exc.read() or b'{}')
            return data if isinstance(data, dict) else None
        except Exception:
            return None
    except Exception:
        return None
