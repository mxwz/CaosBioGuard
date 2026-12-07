"""X2000 设备会话层：后台收帧线程 + 命令串行化 + 自动重连。

与 :class:`x2000.client.X2000Client` 的区别：

- ``X2000Client`` 是「发一条、同步读到应答」的脚本式客户端，适合 CLI 调试；
- ``X2000Device`` 常驻一个收帧线程，把 NOTE（READY / 人脸状态 / 睁闭眼）、
  IMAGE（图片分片）与 REPLY（命令应答）分流，命令按 mid 匹配等待者。

这样做的好处是：鉴权 / 录入过程中模组持续上报的人脸位置、姿态可以实时抛给 UI，
而不会阻塞在串口读取上；串口掉线后自动重连，不需要上层反复 ``open``。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from . import constants as C
from .client import Reply, parse_face_state
from .config import X2000Settings
from .errors import (
    ChecksumError,
    FrameParseError,
    SerialConnectionError,
    X2000Error,
    X2000ResultError,
    X2000Timeout,
)
from .events import (
    EVENT_CONNECTED,
    EVENT_CONNECT_FAILED,
    EVENT_DISCONNECTED,
    EVENT_EYE_STATE,
    EVENT_FACE_STATE,
    EVENT_FRAME_ERROR,
    EVENT_IMAGE,
    EVENT_NOTE,
    EVENT_OTA_DONE,
    EVENT_READY,
    EVENT_REPLY,
    EVENT_ERROR,
    X2000Event,
    face_state_to_dict,
)
from .frame import Frame
from .transport import SerialTransport

logger = logging.getLogger(__name__)

# 单次串口读取切片：足够小以便及时响应 stop()，又不至于空转
READ_SLICE = 0.3


@dataclass
class _PendingRequest:
    """一次等待中的命令。"""

    msgid: int
    event: threading.Event = field(default_factory=threading.Event)
    reply: Optional[Reply] = None
    error: Optional[BaseException] = None
    notes: List[Tuple[int, bytes]] = field(default_factory=list)
    images: List[bytes] = field(default_factory=list)


class X2000Device:
    """X2000 模组常驻会话。

    典型用法::

        device = X2000Device(X2000Settings.from_config(config))
        device.start(wait_ready=True)
        device.add_listener(lambda ev: print(ev.kind, ev.data))
        status = device.get_status()
        device.stop()
    """

    def __init__(self, settings: Optional[X2000Settings] = None,
                 transport_factory: Optional[Callable[[], SerialTransport]] = None):
        self.settings = settings or X2000Settings()
        self._factory = transport_factory or self._default_transport
        self._transport: Optional[SerialTransport] = None
        self._state_lock = threading.RLock()
        self._command_lock = threading.Lock()
        self._connect_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: Dict[int, _PendingRequest] = {}
        self._listeners: List[Callable[[X2000Event], None]] = []
        self._listener_lock = threading.RLock()
        self._reader: Optional[threading.Thread] = None
        self._running = False
        self._connected = False
        self._ready = threading.Event()
        self._connected_event = threading.Event()
        self._stop_event = threading.Event()
        self._reconnect_requested = threading.Event()
        self._pause_connect = False
        self._last_error = ''

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def _default_transport(self) -> SerialTransport:
        return SerialTransport(self.settings.port, self.settings.baudrate,
                               timeout=self.settings.serial_timeout)

    def start(self, wait_ready: bool = True, timeout: Optional[float] = None) -> 'X2000Device':
        """启动收帧线程。

        :param wait_ready: 是否等待模块 READY（或状态查询成功）后再返回。
        :param timeout: 等待连接 + READY 的总超时，默认 ``ready_timeout + 2``。
        """
        with self._state_lock:
            if self._running:
                if wait_ready:
                    self.wait_ready(timeout or self.settings.ready_timeout)
                return self
            self._stop_event.clear()
            self._pause_connect = False
            self._running = True
            self._reader = threading.Thread(target=self._reader_loop, name='x2000-reader', daemon=True)
            self._reader.start()

        if not wait_ready:
            return self

        total = float(timeout or (self.settings.ready_timeout + 2.0))
        deadline = time.monotonic() + total
        if not self._connected_event.wait(min(total, 2.0)):
            # 连接失败是常见现场问题，交由调用方决定是否降级，不在这里抛异常
            pass
        if self._connected:
            remaining = max(0.2, deadline - time.monotonic())
            self.wait_ready(remaining)
        return self

    def stop(self) -> None:
        """停止收帧线程并关闭串口（幂等）。"""
        self._stop_event.set()
        self._running = False
        transport = self._transport
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass
        reader = self._reader
        if reader is not None and reader.is_alive():
            reader.join(timeout=2.0)
        self._reader = None
        with self._state_lock:
            self._connected = False
            self._transport = None
        self._connected_event.clear()
        self._ready.clear()
        self._fail_pending(SerialConnectionError('X2000 设备已停止'))

    close = stop

    def reconnect(self) -> None:
        """手动触发一次重连（``auto_reconnect=false`` 时使用）。"""
        self._pause_connect = False
        self._reconnect_requested.set()

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._running

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    @property
    def last_error(self) -> str:
        return self._last_error

    def wait_connected(self, timeout: float = 3.0) -> bool:
        return self._connected_event.wait(timeout)

    def wait_ready(self, timeout: float = 3.0) -> bool:
        """等待 READY 通知；若模组已初始化不再上报，用状态查询兜底。"""
        if self._ready.wait(timeout):
            return True
        try:
            status = self.get_status(timeout=min(1.5, max(0.3, timeout)))
            return status in (C.MS_STANDBY, C.MS_BUSY, C.MS_OTA)
        except X2000Error:
            return False

    # ------------------------------------------------------------------
    # 事件监听
    # ------------------------------------------------------------------
    def add_listener(self, callback: Callable[[X2000Event], None]) -> Callable[[X2000Event], None]:
        with self._listener_lock:
            if callback not in self._listeners:
                self._listeners.append(callback)
        return callback

    def remove_listener(self, callback: Callable[[X2000Event], None]) -> None:
        with self._listener_lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def _emit(self, kind: str, data: Optional[Dict] = None) -> None:
        event = X2000Event(kind=kind, data=dict(data or {}))
        if self.settings.log_events:
            logger.debug('x2000 event %s %s', kind, event.data)
        with self._listener_lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback(event)
            except Exception:
                logger.exception('X2000 事件监听器异常: %s', kind)

    # ------------------------------------------------------------------
    # 命令
    # ------------------------------------------------------------------
    def request(self, msgid: int, data: bytes = b'', timeout: float = 2.0) -> Reply:
        """发送一条命令并等待对应 mid 的 REPLY。

        X2000 串口是半双工，同一时刻只允许一条命令在途，这里用命令锁串行化；
        期间收到的 NOTE / IMAGE 会挂到本次请求上，同时照常抛给事件监听器。
        """
        if not self._running:
            raise SerialConnectionError('X2000 设备未启动，请先调用 start()')
        if not self._connected:
            raise SerialConnectionError('X2000 串口未连接: %s' % self.settings.port)

        with self._command_lock:
            transport = self._transport
            if transport is None or not self._connected:
                raise SerialConnectionError('X2000 串口未连接: %s' % self.settings.port)

            pending = _PendingRequest(msgid=msgid)
            with self._pending_lock:
                self._pending[msgid] = pending
            try:
                transport.write_frame(msgid, data)
            except Exception as exc:
                with self._pending_lock:
                    self._pending.pop(msgid, None)
                self._drop_connection(exc)
                raise SerialConnectionError('发送 X2000 命令失败: %s' % exc) from exc

            wait_seconds = max(0.1, float(timeout))
            if not pending.event.wait(wait_seconds):
                with self._pending_lock:
                    self._pending.pop(msgid, None)
                raise X2000Timeout(msgid, wait_seconds)

            if pending.error is not None:
                raise pending.error

            reply = pending.reply or Reply(mid=msgid, result=C.MR_FAILED4_UNKNOWNREASON)
            reply.notes = list(pending.notes)
            reply.images = list(pending.images)
            return reply

    def request_ok(self, msgid: int, data: bytes = b'', timeout: float = 2.0) -> Reply:
        """发送命令并在 result != MR_SUCCESS 时抛 :class:`X2000ResultError`。"""
        reply = self.request(msgid, data, timeout)
        if reply.result != C.MR_SUCCESS:
            raise X2000ResultError(msgid, reply.result)
        return reply

    # -- 常用短命令 -----------------------------------------------------
    def get_status(self, timeout: float = 1.0) -> int:
        reply = self.request_ok(C.MID_GETSTATUS, timeout=timeout)
        return reply.data[0] if reply.data else C.MS_INVALID

    def get_version(self, timeout: float = 1.0) -> str:
        reply = self.request_ok(C.MID_GET_VERSION, timeout=timeout)
        return _decode_fixed_string(reply.data)

    def get_library_version(self, timeout: float = 1.0) -> str:
        reply = self.request_ok(C.MID_GETLIBRARY_VERSION, timeout=timeout)
        return _decode_fixed_string(reply.data)

    def reset(self, timeout: float = 1.0) -> Reply:
        return self.request(C.MID_RESET, timeout=timeout)

    # ------------------------------------------------------------------
    # 收帧线程
    # ------------------------------------------------------------------
    def _reader_loop(self) -> None:  # noqa: C901 - 状态机集中在一处更易读
        while not self._stop_event.is_set():
            if not self._connected:
                if self._pause_connect and not self._reconnect_requested.is_set():
                    self._stop_event.wait(0.2)
                    continue
                self._reconnect_requested.clear()
                if not self._try_connect():
                    if not self.settings.auto_reconnect:
                        self._pause_connect = True
                    else:
                        self._stop_event.wait(self.settings.reconnect_interval)
                    continue

            transport = self._transport
            if transport is None:
                time.sleep(0.05)
                continue

            try:
                frame = transport.read_frame(timeout=READ_SLICE)
            except X2000Timeout:
                continue
            except (ChecksumError, FrameParseError) as exc:
                # 干扰 / 帧错位：协议层可以重新同步，不拆连接
                self._last_error = str(exc)
                self._emit(EVENT_FRAME_ERROR, {'error': str(exc)})
                continue
            except Exception as exc:  # 串口被拔、驱动异常、端口关闭
                self._drop_connection(exc)
                continue

            try:
                self._dispatch(frame)
            except Exception:
                logger.exception('X2000 帧分发异常: msgid=0x%02X data=%s',
                                 frame.msgid, frame.data.hex())

    def _try_connect(self) -> bool:
        with self._connect_lock:
            if self._connected:
                return True
            try:
                transport = self._factory()
                transport.open()
                transport.flush_input()
            except Exception as exc:
                self._last_error = str(exc)
                self._emit(EVENT_CONNECT_FAILED, {'port': self.settings.port, 'error': str(exc)})
                return False

            old = self._transport
            with self._state_lock:
                self._transport = transport
                self._connected = True
                self._last_error = ''
            self._connected_event.set()
            self._emit(EVENT_CONNECTED, {'port': self.settings.port, 'baudrate': self.settings.baudrate})
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
            return True

    def _drop_connection(self, exc: BaseException) -> None:
        with self._state_lock:
            transport = self._transport
            was_connected = self._connected
            self._transport = None
            self._connected = False
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass
        self._connected_event.clear()
        self._ready.clear()
        self._last_error = str(exc)
        self._fail_pending(SerialConnectionError('X2000 串口断开: %s' % exc))
        if was_connected:
            self._emit(EVENT_DISCONNECTED, {'port': self.settings.port, 'error': str(exc)})

    def _fail_pending(self, error: BaseException) -> None:
        with self._pending_lock:
            pending_items = list(self._pending.values())
            self._pending.clear()
        for pending in pending_items:
            pending.error = error
            pending.event.set()

    # ------------------------------------------------------------------
    # 帧分发
    # ------------------------------------------------------------------
    def _dispatch(self, frame: Frame) -> None:
        if frame.msgid == C.MID_REPLY:
            self._dispatch_reply(frame.data)
        elif frame.msgid == C.MID_NOTE:
            self._dispatch_note(frame.data)
        elif frame.msgid == C.MID_IMAGE:
            with self._pending_lock:
                pending = next(iter(self._pending.values()), None)
            if pending is not None:
                pending.images.append(frame.data)
            self._emit(EVENT_IMAGE, {'size': len(frame.data)})
        else:
            self._emit(EVENT_NOTE, {'msgid': frame.msgid, 'data': frame.data.hex()})

    def _dispatch_reply(self, data: bytes) -> None:
        if len(data) < 2:
            return
        mid, result = data[0], data[1]
        body = data[2:]
        with self._pending_lock:
            pending = self._pending.pop(mid, None)
        if pending is not None:
            pending.reply = Reply(mid=mid, result=result, data=body)
            pending.event.set()
            return
        # 超时后迟到的应答：保留事件，便于现场排查
        self._emit(EVENT_REPLY, {
            'mid': mid,
            'result': result,
            'result_text': C.result_name(result),
            'data': body.hex(),
        })

    def _dispatch_note(self, data: bytes) -> None:
        if not data:
            self._emit(EVENT_NOTE, {'data': ''})
            return
        nid = data[0]
        payload = data[1:]

        with self._pending_lock:
            pending = next(iter(self._pending.values()), None)
        if pending is not None:
            pending.notes.append((nid, payload))

        if nid == C.NID_READY:
            self._ready.set()
            self._emit(EVENT_READY, {'firmware': payload[0] if payload else None})
            return
        if nid == C.NID_FACE_STATE:
            state = parse_face_state(payload)
            if state is not None:
                self._emit(EVENT_FACE_STATE, face_state_to_dict(state))
            else:
                self._emit(EVENT_NOTE, {'nid': nid, 'data': payload.hex()})
            return
        if nid == C.NID_EYE_STATE:
            self._emit(EVENT_EYE_STATE, {'state': payload[0] if payload else None})
            return
        if nid == C.NID_OTA_DONE:
            self._emit(EVENT_OTA_DONE, {'result': payload[0] if payload else None})
            return
        self._emit(EVENT_NOTE, {'nid': nid, 'data': payload.hex()})

    def _record_error(self, message: str) -> None:
        self._last_error = message
        self._emit(EVENT_ERROR, {'error': message})

    # ------------------------------------------------------------------
    def health(self) -> Dict:
        """不主动访问串口的运行状态快照。"""
        return {
            'port': self.settings.port,
            'baudrate': self.settings.baudrate,
            'running': self._running,
            'connected': self._connected,
            'ready': self._ready.is_set(),
            'last_error': self._last_error,
            'pending_requests': len(self._pending),
        }


def _decode_fixed_string(raw: bytes) -> str:
    """解析模组返回的定长字符串（版本号等）。"""
    text = raw.split(b'\x00')[0].strip()
    for enc in ('utf-8', 'gbk', 'ascii'):
        try:
            return text.decode(enc).strip()
        except (UnicodeDecodeError, LookupError):
            continue
    return text.decode('utf-8', errors='replace').strip()
