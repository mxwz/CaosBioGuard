"""X2000 模块事件与业务结果数据结构。

事件统一用 :class:`X2000Event` 承载，``kind`` 为点分字符串，``data`` 为可 JSON
序列化的字典；这样 UI、Web API、日志和第三方脚本都能用同一套监听接口消费。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from . import constants as C

# 设备事件
EVENT_CONNECTED = 'device.connected'
EVENT_DISCONNECTED = 'device.disconnected'
EVENT_CONNECT_FAILED = 'device.connect_failed'
EVENT_READY = 'device.ready'
EVENT_FACE_STATE = 'device.face_state'
EVENT_EYE_STATE = 'device.eye_state'
EVENT_OTA_DONE = 'device.ota_done'
EVENT_NOTE = 'device.note'
EVENT_IMAGE = 'device.image'
EVENT_REPLY = 'device.reply'
EVENT_FRAME_ERROR = 'device.frame_error'
EVENT_ERROR = 'device.error'

# 业务事件
EVENT_VERIFY_RESULT = 'verify.result'
EVENT_ENROLL_RESULT = 'enroll.result'
EVENT_ACCESS_GRANTED = 'access.granted'

UNLOCK_STATUS_NAMES = {
    C.UNLOCK_FACE_SUCCESS: '人脸验证成功',
    C.UNLOCK_FACE_SUCCESS_EYE_CLOSED: '人脸验证成功（闭眼）',
    C.UNLOCK_PALM_SUCCESS: '掌静脉验证成功',
}

FACE_DIRECTION_NAMES = {
    C.FACE_DIRECTION_MIDDLE: '正脸',
    C.FACE_DIRECTION_UP: '向上',
    C.FACE_DIRECTION_DOWN: '向下',
    C.FACE_DIRECTION_LEFT: '向左',
    C.FACE_DIRECTION_RIGHT: '向右',
    C.FACE_DIRECTION_HAND: '掌静脉',
    C.FACE_DIRECTION_PICTURE: '照片下发',
}


def unlock_status_name(code: int) -> str:
    return UNLOCK_STATUS_NAMES.get(int(code), '解锁状态 %d' % int(code))


def face_direction_name(code: int) -> str:
    return FACE_DIRECTION_NAMES.get(int(code), '方向 0x%02X' % int(code))


@dataclass(frozen=True)
class X2000Event:
    """一条模块事件（设备事件或业务事件）。"""

    kind: str
    data: Dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {'kind': self.kind, 'ts': round(self.ts, 3), 'data': self.data}


@dataclass
class VerifyOutcome:
    """一次鉴权解锁的结果。"""

    success: bool
    result: int
    user_id: int = 0
    user_name: str = ''
    admin: int = 0
    unlock_status: int = 0
    face_states: List[Dict[str, Any]] = field(default_factory=list)
    elapsed: float = 0.0
    error: str = ''

    @property
    def result_text(self) -> str:
        return C.result_name(self.result)

    @property
    def unlock_text(self) -> str:
        return unlock_status_name(self.unlock_status) if self.unlock_status else ''

    def to_dict(self) -> Dict[str, Any]:
        return {
            'success': self.success,
            'result': self.result,
            'result_text': self.result_text,
            'user_id': self.user_id,
            'user_name': self.user_name,
            'admin': self.admin,
            'unlock_status': self.unlock_status,
            'unlock_text': self.unlock_text,
            'face_states': list(self.face_states),
            'elapsed': round(self.elapsed, 3),
            'error': self.error,
        }


@dataclass
class EnrollOutcome:
    """一次录入的结果（交互式录入时为最后一步的结果）。"""

    success: bool
    result: int
    user_id: int = 0
    direction: int = 0
    elapsed: float = 0.0
    error: str = ''

    @property
    def result_text(self) -> str:
        return C.result_name(self.result)

    @property
    def direction_text(self) -> str:
        return face_direction_name(self.direction)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'success': self.success,
            'result': self.result,
            'result_text': self.result_text,
            'user_id': self.user_id,
            'direction': self.direction,
            'direction_text': self.direction_text,
            'elapsed': round(self.elapsed, 3),
            'error': self.error,
        }


@dataclass(frozen=True)
class UserRecord:
    """模组内的一条用户记录。"""

    user_id: int
    user_name: str = ''
    admin: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {'user_id': self.user_id, 'user_name': self.user_name, 'admin': self.admin}


def face_state_to_dict(state: Any) -> Dict[str, Any]:
    """把 ``client.FaceState`` 转成可序列化字典。"""
    return {
        'state': state.state,
        'state_name': state.state_name,
        'left': state.left,
        'top': state.top,
        'right': state.right,
        'bottom': state.bottom,
        'yaw': state.yaw,
        'pitch': state.pitch,
        'roll': state.roll,
    }


def describe_result(reply: Any) -> Optional[Dict[str, Any]]:
    """REPLY 的最小可读描述，供日志与调试事件使用。"""
    if reply is None:
        return None
    return {'mid': reply.mid, 'result': reply.result, 'result_text': C.result_name(reply.result)}
