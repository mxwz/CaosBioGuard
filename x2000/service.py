"""X2000 业务服务层：把设备会话包装成门禁 / 考勤可直接调用的能力。

职责边界：

- 只做「模组交互 + 结果解析 + 事件广播」，不碰项目数据库、UI 和签到规则；
- 识别成功后可按配置联动 :class:`hardware.manager.HardwareManager` 开门；
- 上层通过 ``on_granted`` / ``add_listener`` 接收结果，自行写考勤、日志、语音。

这样 X2000 就是一个独立可插拔模块：不启用时项目其它链路完全不受影响。
"""

from __future__ import annotations

import struct
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import constants as C
from .client import UserInfo
from .config import X2000Settings
from .device import X2000Device
from .errors import X2000Error, X2000Timeout
from .events import (
    EVENT_ACCESS_GRANTED,
    EVENT_ENROLL_RESULT,
    EVENT_ERROR,
    EVENT_FACE_STATE,
    EVENT_VERIFY_RESULT,
    EnrollOutcome,
    UserRecord,
    VerifyOutcome,
    X2000Event,
)
from .frame import read_uint16_be, read_uint32_be, truncate_pad

USER_NAME_SIZE = 32
DEFAULT_IMAGE_CHUNK = 4000
DEFAULT_FACE_DIRECTIONS = (
    C.FACE_DIRECTION_MIDDLE,
    C.FACE_DIRECTION_UP,
    C.FACE_DIRECTION_DOWN,
    C.FACE_DIRECTION_LEFT,
    C.FACE_DIRECTION_RIGHT,
)


def _encode_name(name: str, encoding: str) -> bytes:
    return truncate_pad(name.encode(encoding, errors='ignore'), USER_NAME_SIZE)


def _decode_name(raw: bytes, encoding: str) -> str:
    text = raw.split(b'\x00')[0].strip()
    if not text:
        return ''
    for enc in (encoding, 'utf-8', 'gbk'):
        try:
            return text.decode(enc).strip()
        except (UnicodeDecodeError, LookupError):
            continue
    return text.decode('utf-8', errors='replace').strip()


class X2000Service:
    """X2000 门禁服务。

    典型用法::

        service = X2000Service(settings, hardware=hardware,
                               on_granted=lambda outcome: ...)
        service.add_listener(lambda ev: print(ev.kind, ev.data))
        service.start(wait_ready=True)
        outcome = service.authenticate()
        service.stop()
    """

    def __init__(self, settings: Optional[X2000Settings] = None,
                 hardware: Any = None,
                 device: Optional[X2000Device] = None,
                 on_granted: Optional[Callable[[VerifyOutcome], None]] = None,
                 on_event: Optional[Callable[[X2000Event], None]] = None):
        self.settings = settings or X2000Settings()
        self.hardware = hardware
        self.device = device or X2000Device(self.settings)
        self.on_granted = on_granted
        self.on_event = on_event
        self._listeners: List[Callable[[X2000Event], None]] = []
        self._listener_lock = threading.RLock()
        self._state_sink: Optional[List[Dict[str, Any]]] = None
        self._state_lock = threading.Lock()
        self.device.add_listener(self._on_device_event)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    @classmethod
    def from_config(cls, config_manager: Any, hardware: Any = None, **kwargs: Any) -> 'X2000Service':
        return cls(X2000Settings.from_config(config_manager), hardware=hardware, **kwargs)

    def start(self, wait_ready: bool = True, timeout: Optional[float] = None) -> 'X2000Service':
        self.device.start(wait_ready=wait_ready, timeout=timeout)
        return self

    def stop(self) -> None:
        try:
            self.device.remove_listener(self._on_device_event)
        except Exception:
            pass
        self.device.stop()

    close = stop

    @property
    def connected(self) -> bool:
        return bool(getattr(self.device, 'connected', False))

    # ------------------------------------------------------------------
    # 事件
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

    def _emit(self, kind: str, data: Optional[Dict[str, Any]] = None) -> None:
        event = X2000Event(kind=kind, data=dict(data or {}))
        with self._listener_lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback(event)
            except Exception:
                pass
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception:
                pass

    def _on_device_event(self, event: X2000Event) -> None:
        if event.kind == EVENT_FACE_STATE:
            with self._state_lock:
                sink = self._state_sink
            if sink is not None:
                sink.append(event.data)
        # 设备事件继续向上广播（包括 ready / face_state / disconnected）
        self._emit(event.kind, event.data)

    # ------------------------------------------------------------------
    # 鉴权解锁
    # ------------------------------------------------------------------
    def authenticate(self, timeout: Optional[float] = None,
                     mode: Optional[int] = None) -> VerifyOutcome:
        """请求模组进入解锁流程，返回识别结果；期间实时上报人脸状态。"""
        wait = float(timeout if timeout is not None else self.settings.verify_timeout)
        wait = max(1.0, min(255.0, wait))
        verify_mode = int(self.settings.verify_mode if mode is None else mode) & 0xFF

        states: List[Dict[str, Any]] = []
        with self._state_lock:
            self._state_sink = states
        started = time.monotonic()
        payload = struct.pack('>BBB', 0, int(round(wait)) & 0xFF, verify_mode)
        try:
            reply = self.device.request(C.MID_VERIFY, payload, timeout=wait + 2.0)
        except X2000Timeout as exc:
            outcome = VerifyOutcome(False, C.MR_FAILED4_TIMEOUT, elapsed=time.monotonic() - started,
                                    error=str(exc), face_states=list(states))
            self._emit(EVENT_VERIFY_RESULT, outcome.to_dict())
            return outcome
        except X2000Error as exc:
            outcome = VerifyOutcome(False, getattr(exc, 'result', C.MR_FAILED4_UNKNOWNREASON),
                                    elapsed=time.monotonic() - started, error=str(exc),
                                    face_states=list(states))
            self._emit(EVENT_VERIFY_RESULT, outcome.to_dict())
            return outcome
        finally:
            with self._state_lock:
                self._state_sink = None

        outcome = VerifyOutcome(
            success=reply.result == C.MR_SUCCESS,
            result=reply.result,
            face_states=list(states),
            elapsed=time.monotonic() - started,
        )
        if outcome.success and len(reply.data) >= 36:
            outcome.user_id = read_uint16_be(reply.data, 0)
            outcome.user_name = _decode_name(reply.data[2:34], self.settings.encoding)
            outcome.admin = reply.data[34]
            outcome.unlock_status = reply.data[35]

        self._emit(EVENT_VERIFY_RESULT, outcome.to_dict())
        if outcome.success:
            self._grant_access(outcome)
        return outcome

    def _grant_access(self, outcome: VerifyOutcome) -> None:
        self._emit(EVENT_ACCESS_GRANTED, {
            'user_id': outcome.user_id,
            'user_name': outcome.user_name,
            'admin': outcome.admin,
            'unlock_status': outcome.unlock_status,
            'unlock_text': outcome.unlock_text,
        })
        if self.settings.auto_unlock and self.hardware is not None:
            try:
                self.hardware.unlock(self.settings.unlock_seconds)
            except Exception as exc:
                self._emit(EVENT_ERROR, {'stage': 'unlock', 'error': str(exc)})
        if self.on_granted is not None:
            try:
                self.on_granted(outcome)
            except Exception as exc:
                self._emit(EVENT_ERROR, {'stage': 'on_granted', 'error': str(exc)})

    # ------------------------------------------------------------------
    # 录入
    # ------------------------------------------------------------------
    def enroll_face(self, user_name: str, admin: bool = False,
                    directions: Optional[Iterable[int]] = None,
                    timeout: Optional[float] = None) -> EnrollOutcome:
        """交互式五方向录入（正 / 上 / 下 / 左 / 右）。

        协议允许任意方向顺序；中途失败立即返回失败原因，已录方向由模组保留，
        下一次录入会接着累计，调用 :meth:`face_reset` 可清空进度。
        """
        wait = float(timeout if timeout is not None else self.settings.enroll_timeout)
        wait = max(3.0, min(255.0, wait))
        last = EnrollOutcome(False, C.MR_FAILED4_UNKNOWNREASON)
        for direction in (directions or DEFAULT_FACE_DIRECTIONS):
            last = self._enroll_once(C.MID_ENROLL, user_name, admin, int(direction), wait)
            if not last.success:
                return last
        return last

    def enroll_face_single(self, user_name: str, admin: bool = False,
                           timeout: Optional[float] = None) -> EnrollOutcome:
        """单帧正脸录入，只需一张正脸。"""
        wait = float(timeout if timeout is not None else self.settings.enroll_timeout)
        wait = max(3.0, min(255.0, wait))
        return self._enroll_once(C.MID_ENROLL_SINGLE, user_name, admin,
                                 C.FACE_DIRECTION_MIDDLE, wait)

    def enroll_palm(self, user_name: str, admin: bool = False,
                    timeout: Optional[float] = None) -> EnrollOutcome:
        """掌静脉录入（单帧 + ``FACE_DIRECTION_HAND``）。"""
        wait = float(timeout if timeout is not None else self.settings.enroll_timeout)
        wait = max(3.0, min(255.0, wait))
        return self._enroll_once(C.MID_ENROLL_SINGLE, user_name, admin,
                                 C.FACE_DIRECTION_HAND, wait)

    def _enroll_once(self, msgid: int, user_name: str, admin: bool,
                     direction: int, timeout: float) -> EnrollOutcome:
        payload = bytes([1 if admin else 0]) + _encode_name(user_name, self.settings.encoding) \
            + bytes([direction & 0xFF, int(round(timeout)) & 0xFF])
        started = time.monotonic()
        try:
            reply = self.device.request(msgid, payload, timeout=timeout + 3.0)
        except X2000Timeout as exc:
            outcome = EnrollOutcome(False, C.MR_FAILED4_TIMEOUT, direction=direction,
                                    elapsed=time.monotonic() - started, error=str(exc))
            self._emit(EVENT_ENROLL_RESULT, outcome.to_dict())
            return outcome
        except X2000Error as exc:
            outcome = EnrollOutcome(False, getattr(exc, 'result', C.MR_FAILED4_UNKNOWNREASON),
                                    direction=direction,
                                    elapsed=time.monotonic() - started, error=str(exc))
            self._emit(EVENT_ENROLL_RESULT, outcome.to_dict())
            return outcome

        outcome = EnrollOutcome(
            success=reply.result == C.MR_SUCCESS,
            result=reply.result,
            direction=direction,
            elapsed=time.monotonic() - started,
        )
        if len(reply.data) >= 2:
            outcome.user_id = read_uint16_be(reply.data, 0)
        self._emit(EVENT_ENROLL_RESULT, outcome.to_dict())
        return outcome

    def face_reset(self, timeout: float = 1.0) -> None:
        """终止当前录入 / 解锁算法并清空录入进度。"""
        self.device.request(C.MID_FACERESET, timeout=timeout)

    # ------------------------------------------------------------------
    # 用户管理
    # ------------------------------------------------------------------
    def users(self, timeout: float = 2.0) -> List[UserRecord]:
        reply = self.device.request(C.MID_GET_ALL_USERID, bytes([0]), timeout=timeout)
        if reply.result != C.MR_SUCCESS:
            return []
        ids = _parse_user_ids(reply.data)
        records: List[UserRecord] = []
        for user_id in ids:
            info = self.get_user_info(user_id, timeout=timeout)
            records.append(UserRecord(user_id=info.user_id, user_name=info.user_name, admin=info.admin))
        return records

    def get_user_info(self, user_id: int, timeout: float = 2.0) -> UserInfo:
        reply = self.device.request(C.MID_GETUSERINFO, struct.pack('>H', int(user_id)), timeout=timeout)
        if reply.result != C.MR_SUCCESS or len(reply.data) < 35:
            return UserInfo(user_id=user_id)
        return UserInfo(
            user_id=read_uint16_be(reply.data, 0),
            user_name=_decode_name(reply.data[2:34], self.settings.encoding),
            admin=reply.data[34],
        )

    def delete_user(self, user_id: int, user_type: int = C.USER_TYPE_FACE,
                    timeout: float = 2.0) -> bool:
        payload = struct.pack('>H', int(user_id)) + bytes([int(user_type) & 0xFF])
        reply = self.device.request(C.MID_DELUSER, payload, timeout=timeout)
        return reply.result == C.MR_SUCCESS

    def clear_users(self, delete_type: int = C.DELALL_TYPE_ALL,
                    timeout: float = 5.0) -> bool:
        reply = self.device.request(C.MID_DELALL, bytes([int(delete_type) & 0xFF]), timeout=timeout)
        return reply.result == C.MR_SUCCESS

    # ------------------------------------------------------------------
    # 抓拍 / 状态
    # ------------------------------------------------------------------
    def capture(self, image_number: int = 0, width: int = 0, height: int = 0,
                chunk_size: int = DEFAULT_IMAGE_CHUNK, timeout: float = 10.0) -> bytes:
        """抓取模组本地图片并分片下载（单帧 ≤4000 字节）。"""
        header = bytes([int(image_number) & 0xFF])
        if int(image_number) == 0:
            header += struct.pack('<H', int(width)) + struct.pack('<H', int(height))
        reply = self.device.request(C.MID_GETSAVEDIMAGE, header, timeout=timeout)
        if reply.result != C.MR_SUCCESS or len(reply.data) < 4:
            return b''
        size = read_uint32_be(reply.data, 0)
        if size <= 0:
            return b''
        buffer = bytearray()
        offset = 0
        while offset < size:
            length = min(int(chunk_size), size - offset)
            payload = struct.pack('>I', offset) + struct.pack('>I', length)
            chunk = self.device.request(C.MID_UPLOADIMAGE, payload, timeout=timeout)
            if chunk.result != C.MR_SUCCESS:
                break
            buffer.extend(b''.join(chunk.images))
            offset += length
        return bytes(buffer)

    def snapshot(self, image_counts: int = 1, start_number: int = 1,
                 timeout: float = 2.0) -> bool:
        payload = bytes([int(image_counts) & 0xFF, int(start_number) & 0xFF])
        reply = self.device.request(C.MID_SNAPIMAGE, payload, timeout=timeout)
        return reply.result == C.MR_SUCCESS

    def status(self, timeout: float = 1.0) -> int:
        return self.device.get_status(timeout=timeout)

    def version(self, timeout: float = 1.0) -> str:
        return self.device.get_version(timeout=timeout)

    def health(self, probe: bool = False) -> Dict[str, Any]:
        """运行状态快照；``probe=True`` 时顺带查询模块状态 / 版本 / 用户数。"""
        data: Dict[str, Any] = dict(self.device.health())
        data.update({
            'enabled': self.settings.enabled,
            'verify_mode': self.settings.verify_mode,
            'auto_unlock': self.settings.auto_unlock,
        })
        if probe and self.connected:
            try:
                status = self.status()
                data['status'] = status
                data['status_text'] = C.MODULE_STATUS_NAMES.get(status, '未知')
            except X2000Error as exc:
                data['status_error'] = str(exc)
            try:
                data['version'] = self.version()
            except X2000Error as exc:
                data['version_error'] = str(exc)
            try:
                data['users'] = len(self.users())
            except X2000Error as exc:
                data['users_error'] = str(exc)
        return data


def _parse_user_ids(data: bytes) -> List[int]:
    """解析 ``MID_GET_ALL_USERID`` 的长格式应答（1 字节数量 + N×2 字节 ID）。"""
    if len(data) < 1:
        return []
    count = data[0]
    ids: List[int] = []
    for index in range(count):
        offset = 1 + index * 2
        if offset + 2 > len(data):
            break
        ids.append(read_uint16_be(data, offset))
    return ids


def open_service(config_manager: Any, hardware: Any = None,
                 start: bool = True, wait_ready: bool = True, **kwargs: Any) -> X2000Service:
    """从项目配置创建并启动服务，供 sideUI / 脚本一行接入。"""
    service = X2000Service.from_config(config_manager, hardware=hardware, **kwargs)
    if start:
        service.start(wait_ready=wait_ready)
    return service
