"""边缘端云端同步客户端。

只做两件事：
1. 生成/解析 ``[Sync] endpoint``（协议 / 地址 / 端口三段在管理台里编辑）；
2. 把 AdminConsole 录入的人脸推送到云端 ``/api/face/sync/push``。

云端地址只有一个：改地址就是切换归属，旧云端自然断开；这里不处理解绑。
不依赖 PySide6，便于单测。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

import cv2
import numpy as np
import requests


DEFAULT_SCHEME = 'http'
DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 6100
DEFAULT_PATH = '/api/sync/events'


@dataclass(frozen=True)
class EndpointParts:
    scheme: str = DEFAULT_SCHEME
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    path: str = DEFAULT_PATH

    @property
    def base(self) -> str:
        return f'{self.scheme}://{self.host}:{self.port}'

    @property
    def endpoint(self) -> str:
        return f'{self.base}{self.path}'


def parse_endpoint(value: str) -> EndpointParts:
    raw = (value or '').strip() or f'{DEFAULT_SCHEME}://{DEFAULT_HOST}:{DEFAULT_PORT}{DEFAULT_PATH}'
    if '://' not in raw:
        raw = f'{DEFAULT_SCHEME}://{raw}'
    parsed = urlparse(raw)
    scheme = (parsed.scheme or DEFAULT_SCHEME).lower()
    if scheme not in ('http', 'https'):
        scheme = DEFAULT_SCHEME
    host = parsed.hostname or DEFAULT_HOST
    try:
        port = parsed.port or (443 if scheme == 'https' else DEFAULT_PORT)
    except ValueError:
        port = 443 if scheme == 'https' else DEFAULT_PORT
    path = parsed.path or DEFAULT_PATH
    if path.rstrip('/') == '':
        path = DEFAULT_PATH
    return EndpointParts(scheme=scheme, host=host, port=int(port), path=path)


def build_endpoint(scheme: str, host: str, port: int,
                   path: str = DEFAULT_PATH) -> str:
    scheme = (scheme or DEFAULT_SCHEME).strip().lower()
    if scheme not in ('http', 'https'):
        scheme = DEFAULT_SCHEME
    host = (host or DEFAULT_HOST).strip().rstrip('/')
    if '://' in host:
        host = urlparse(host).hostname or DEFAULT_HOST
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 443 if scheme == 'https' else DEFAULT_PORT
    if not 1 <= port <= 65535:
        raise ValueError('端口必须在 1–65535 之间')
    if not host:
        host = DEFAULT_HOST
    path = (path or DEFAULT_PATH).strip()
    if not path.startswith('/'):
        path = '/' + path
    return f'{scheme}://{host}:{port}{path}'


class CloudSyncClient:
    """基于 config.ini 的轻量同步客户端。"""

    def __init__(self, config) -> None:
        self.config = config

    # -- 配置读取 -------------------------------------------------
    def _value(self, section: str, key: str, fallback: str = '') -> str:
        return str(self.config.get(section, key, fallback=fallback) or '').strip()

    def _bool(self, section: str, key: str, fallback: bool = False) -> bool:
        value = self._value(section, key, '1' if fallback else '0').lower()
        return value in ('1', 'true', 'yes', 'on')

    def enabled(self) -> bool:
        # 边缘默认开启：首次开机会主动请求云端；云端未审批时只到“未绑定”黄灯。
        return self._bool('Cloud', 'enabled', True)

    def endpoint(self) -> str:
        return self._value('Sync', 'endpoint',
                           f'{DEFAULT_SCHEME}://{DEFAULT_HOST}:{DEFAULT_PORT}{DEFAULT_PATH}')

    def parts(self) -> EndpointParts:
        return parse_endpoint(self.endpoint())

    def device_id(self) -> str:
        return self._value('Sync', 'device_id') or self._value('Kiosk', 'device_id', 'EDGE-KIOSK-01')

    def uid(self) -> str:
        """稳定设备身份；只在首次生成，重置 device_id 不会改变它。"""
        value = self._value('Identity', 'uid')
        if not value:
            value = uuid.uuid4().hex
            self.config.set('Identity', 'uid', value)
            self.config.set('Identity', 'created_at', str(int(time.time())))
        return value

    def identity(self):
        if not hasattr(self, '_identity'):
            from sideUI.device_identity import DeviceIdentity
            self._identity = DeviceIdentity(self.config)
        return self._identity

    def bound(self) -> bool:
        return self._bool('Sync', 'bound', False)

    def set_bound(self, bound: bool) -> None:
        """记录云端审批结果；只有云端返回 approved 才允许写 true。"""
        self.config.set('Sync', 'bound', 'true' if bound else 'false')

    def token(self) -> str:
        return (os.environ.get('CAOS_SYNC_TOKEN', '').strip()
                or self._value('Sync', 'token')
                or self._value('Security', 'sync_token')
                or self._value('WebAdmin', 'token'))

    def secret(self) -> str:
        return (os.environ.get('CAOS_SYNC_HMAC_SECRET', '').strip()
                or os.environ.get('CAOS_HMAC_SECRET', '').strip()
                or self._value('Sync', 'hmac_secret')
                or self._value('Security', 'sync_hmac_secret')
                or self._value('Sync', 'secret'))

    # -- 保存 -----------------------------------------------------
    def save(self, enabled: bool, scheme: str, host: str, port: int,
             device_id: str, secret: str = '') -> str:
        endpoint = build_endpoint(scheme, host, port)
        old = self.endpoint()
        # 地址变了就是切换云端归属：旧云端自然断开，边界状态重新置为未绑定。
        if old and old != endpoint:
            self.config.set('Sync', 'bound', 'false')
        self.config.set('Cloud', 'enabled', 'true' if enabled else 'false')
        self.config.set('Sync', 'endpoint', endpoint)
        self.config.set('Sync', 'device_id', device_id.strip() or self.device_id())
        if secret.strip():
            self.config.set('Sync', 'secret', secret.strip())
        return endpoint

    # -- 请求 -----------------------------------------------------
    def _get_http_session(self) -> requests.Session:
        """进程内复用 keep-alive 连接池；切网后首次连接异常会自动丢弃旧池重建。"""
        sess = getattr(self, '_http_session', None)
        if sess is None:
            sess = requests.Session()
            try:
                from requests.adapters import HTTPAdapter
                adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=0)
                sess.mount('http://', adapter)
                sess.mount('https://', adapter)
            except Exception:
                pass
            self._http_session = sess
        return sess

    def _reset_http_session(self) -> None:
        old = getattr(self, '_http_session', None)
        self._http_session = None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

    def _build_prepared_request(self, method: str, url: str, *, data=None, files=None,
                                params=None, secret_override: Optional[str] = None):
        headers = {}
        token = self.token()
        if token:
            headers['Authorization'] = f'Bearer {token}'
        request = requests.Request(method, url, headers=headers,
                                   data=data, files=files, params=params)
        prepared = self._get_http_session().prepare_request(request)
        body = prepared.body
        if body is None:
            body = b''
        elif isinstance(body, str):
            body = body.encode('utf-8')
        elif not isinstance(body, bytes):
            body = bytes(body)
        secret = self.secret() if secret_override is None else secret_override
        if secret:
            from biometrics.sync import sync_auth_headers
            for k, v in sync_auth_headers(secret, method, prepared.url, body,
                                          style='sync').items():
                prepared.headers[k] = v

        # 设备身份签名：UID + 公钥 + 机器指纹 + 私钥签名，四者一起证明“同一台设备”。
        for k, v in self.device_auth_headers().items():
            prepared.headers[k] = v
        return prepared

    def _signed_request(self, method: str, url: str, *, data=None, files=None,
                        params=None, timeout: int = 6,
                        secret_override: Optional[str] = None) -> requests.Response:
        # 连接超时收紧到 <=4s（网络切换后旧路由尽快失败重试），读取超时保留原配置给大数据包
        eff_timeout: Any = timeout
        if isinstance(timeout, (int, float)) and float(timeout) > 4.05:
            eff_timeout = (4.05, float(timeout))
        last_exc: Optional[BaseException] = None
        for attempt in (0, 1):
            try:
                # _build_prepared_request 每次新建 prepared request 并重算 HMAC nonce 与 Ed25519 时间戳/签名，
                # 因此重试天然携带全新签名，不会撞防重放 nonce。
                prepared = self._build_prepared_request(
                    method, url, data=data, files=files, params=params,
                    secret_override=secret_override)
                return self._get_http_session().send(prepared, timeout=eff_timeout)
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_exc = exc
                # 网络切换（WiFi <-> 有线）后旧 keep-alive 连接可能假死：丢弃整个旧连接池立即重连一次
                self._reset_http_session()
        assert last_exc is not None
        raise last_exc

    def device_auth_headers(self) -> dict:
        """生成当前设备的 Ed25519 身份签名头 v2（签名绑定硬件指纹、主板哈希与旧指纹候选）。

        静态部分每次客户端实例只算一次，避免轮询时重复读取 sysfs。
        """
        static = getattr(self, '_dev_static_headers', None)
        if static is None:
            from sideUI.device_identity import legacy_hardware_fingerprints
            identity = self.identity()
            hw = identity.hardware_fingerprint()
            static = {
                'X-Device-UID': self.uid(),
                'X-Device-PubKey': identity.public_key_b64(),
                'X-Device-Hardware': hw,
                'X-Device-SigVer': '2',
            }
            board_hash = identity.board_serial_hash()
            static['X-Device-Board'] = board_hash or ''
            hw_alt_list = [h for h in legacy_hardware_fingerprints() if h and h != hw]
            static['X-Device-Hardware-Alt'] = ','.join(hw_alt_list[:10])
            self._dev_static_headers = static
        headers = dict(static)
        device_timestamp = str(time.time())
        headers['X-Device-Timestamp'] = device_timestamp
        sign_msg = (
            f"v2.{headers['X-Device-UID']}.{device_timestamp}."
            f"{headers.get('X-Device-Hardware', '')}."
            f"{headers.get('X-Device-Board', '')}."
            f"{headers.get('X-Device-Hardware-Alt', '')}."
        ).encode('utf-8')
        headers['X-Device-Signature'] = self.identity().sign_b64(sign_msg)
        return headers

    def probe(self, parts: Optional[EndpointParts] = None,
              timeout: int = 6, enabled: Optional[bool] = None,
              secret: Optional[str] = None) -> Tuple[str, str]:
        """返回 (状态, 说明)。状态：ok / warn / danger / idle。"""
        if enabled is None:
            enabled = self.enabled()
        if not enabled:
            return 'idle', '云端同步未启用'
        target = parts or self.parts()
        try:
            resp = self._signed_request(
                'GET', f'{target.base}/api/face/sync/meta',
                params={'device_id': self.device_id(), 'uid': self.uid()},
                timeout=timeout,
                secret_override=secret,
            )
        except Exception as exc:  # noqa: BLE001
            return 'danger', f'{target.base} 不可达（{exc}）'
        if resp.status_code in (401, 403):
            try:
                reason = str((resp.json() or {}).get('message') or '').strip()
            except Exception:
                reason = ''
            detail = f'：{reason}' if reason else ''
            return 'warn', f'{target.base} 可达，但认证失败{detail}'
        if not 200 <= resp.status_code < 300:
            return 'warn', f'{target.base} 响应异常 HTTP {resp.status_code}'
        access = (resp.headers.get('X-Device-Status') or 'pending').strip().lower()
        bound_header = (resp.headers.get('X-Device-Bound') or '').strip()
        if bound_header in ('0', '1'):
            approved = bound_header == '1'
            if self.bound() != approved:
                self.set_bound(approved)
        if not self.bound():
            if access == 'blocked':
                return 'warn', f'{target.base} 可达 · 已拉黑'
            if access == 'silent':
                return 'warn', f'{target.base} 可达 · 已拒绝（静默 24h）'
            return 'warn', f'{target.base} 可达 · 未绑定（待审批）'
        return 'ok', f'{target.base} 已连接'

    def push_face(self, name: str, embedding: np.ndarray,
                  image: Optional[np.ndarray] = None,
                  groups: str = 'all', list_type: str = 'white',
                  metadata: Optional[Dict[str, Any]] = None,
                  timeout: int = 15) -> Tuple[bool, str]:
        """把人脸推到云端；失败返回原因，本机数据不回滚。"""
        if not self.enabled():
            return False, '云端同步未启用'
        if not self.bound():
            return False, '云端未绑定（待审批），本机模板已保存'
        target = self.parts()
        vec = np.asarray(embedding, dtype=np.float32).reshape(-1)
        if vec.size == 0 or not np.isfinite(vec).all():
            return False, '人脸特征无效'
        data = {
            'name': name,
            'groups': groups or 'all',
            'list_type': list_type or 'white',
            'metadata': json.dumps(metadata or {}, ensure_ascii=False),
            'device_id': self.device_id(),
            'uid': self.uid(),
            'embedding': base64.b64encode(vec.tobytes()).decode('ascii'),
        }
        files = None
        if image is not None:
            try:
                img = np.asarray(image)
                if img.size and img.ndim in (2, 3):
                    ok, buffer = cv2.imencode(
                        '.jpg', img, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
                    if ok:
                        files = {'file': ('face.jpg', buffer.tobytes(), 'image/jpeg')}
            except Exception:
                files = None
        try:
            resp = self._signed_request(
                'POST', f'{target.base}/api/face/sync/push',
                data=data, files=files, timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            return False, f'云端不可达（{exc}）'
        if 200 <= resp.status_code < 300:
            return True, '已同步到云端'
        try:
            message = resp.json().get('message') or resp.text
        except Exception:
            message = resp.text
        return False, f'云端拒绝 HTTP {resp.status_code}：{message}'
