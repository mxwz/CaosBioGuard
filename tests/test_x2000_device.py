"""X2000 设备模块离线测试：不需要真实串口 / 模组。

覆盖：配置解析、帧组包、设备请求应答、NOTE 分发、超时、掉线重连、
业务服务鉴权 / 录入 / 硬件联动、插件适配器边界。
"""

from __future__ import annotations

import queue
import struct
import time

import pytest

from x2000 import constants as C
from x2000.adapter import X2000DeviceAdapter
from x2000.client import Reply
from x2000.config import X2000Settings
from x2000.device import X2000Device
from x2000.errors import SerialConnectionError, X2000Timeout
from x2000.events import (
    EVENT_ACCESS_GRANTED,
    EVENT_FACE_STATE,
    EVENT_VERIFY_RESULT,
)
from x2000.frame import Frame, build_frame, parse_frame
from x2000.service import X2000Service


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
class FakeTransport:
    def __init__(self):
        self.frames: 'queue.Queue[Frame]' = queue.Queue()
        self.written = []
        self.opened = False
        self.closed = False
        self.fail_next_read = None
        self.on_write = None

    def open(self):
        self.opened = True
        self.closed = False

    def close(self):
        self.closed = True

    def flush_input(self):
        pass

    @property
    def is_open(self):
        return self.opened and not self.closed

    def write_frame(self, msgid, data=b''):
        self.written.append(build_frame(msgid, data))
        if self.on_write:
            self.on_write(msgid, data, self)

    def read_frame(self, timeout=None):
        if self.fail_next_read is not None:
            exc, self.fail_next_read = self.fail_next_read, None
            raise exc
        try:
            return self.frames.get(timeout=timeout if timeout is not None else 0.01)
        except queue.Empty:
            raise X2000Timeout(None, timeout or 0, 'fake read timeout')


def wait_for(predicate, timeout=2.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class StubDevice:
    """业务服务测试用：只实现 X2000Service 需要的最小接口。"""

    def __init__(self, replies=None):
        self.replies = dict(replies or {})
        self.listeners = []
        self.requests = []
        self.connected = True
        self.started = False
        self.stopped = False

    def add_listener(self, callback):
        self.listeners.append(callback)
        return callback

    def remove_listener(self, callback):
        if callback in self.listeners:
            self.listeners.remove(callback)

    def start(self, wait_ready=True, timeout=None):
        self.started = True
        return self

    def stop(self):
        self.stopped = True

    def request(self, msgid, data=b'', timeout=2.0):
        self.requests.append((msgid, data, timeout))
        if msgid in self.replies:
            return self.replies[msgid]
        raise X2000Timeout(msgid, timeout)

    def health(self):
        return {'connected': True, 'ready': True, 'port': 'STUB'}


class FakeHardware:
    def __init__(self):
        self.calls = []

    def unlock(self, seconds=None):
        self.calls.append(seconds)
        return True


# ---------------------------------------------------------------------------
# 配置 / 帧
# ---------------------------------------------------------------------------
def test_settings_aliases_and_defaults():
    settings = X2000Settings.from_section({
        'SerialPort': 'COM9',
        'Baud': '9600',
        'enabled': 'yes',
        'verify_timeout': '7',
        'reconnect_seconds': '1.5',
        'auto_unlock': 'on',
    })
    assert settings.port == 'COM9'
    assert settings.baudrate == 9600
    assert settings.enabled is True
    assert settings.verify_timeout == 7.0
    assert settings.reconnect_interval == 1.5
    assert settings.auto_unlock is True


def test_frame_roundtrip_and_checksum():
    frame = build_frame(C.MID_VERIFY, b'\x01\x02\x03')
    parsed = parse_frame(frame)
    assert parsed.msgid == C.MID_VERIFY
    assert parsed.data == b'\x01\x02\x03'


# ---------------------------------------------------------------------------
# 设备会话
# ---------------------------------------------------------------------------
def _fake_settings():
    return X2000Settings.from_section({
        'port': 'FAKE',
        'reconnect_interval': '0.05',
        'serial_timeout': '0.05',
        'ready_timeout': '0.5',
        'log_events': '0',
    })


def test_device_request_reply_and_face_state_event():
    transport = FakeTransport()

    def on_write(msgid, data, fake):
        if msgid == C.MID_GETSTATUS:
            fake.frames.put(Frame(C.MID_REPLY, bytes([msgid, C.MR_SUCCESS, C.MS_STANDBY])))

    transport.on_write = on_write
    device = X2000Device(_fake_settings(), transport_factory=lambda: transport)
    events = []
    device.add_listener(events.append)
    device.start(wait_ready=False)
    try:
        assert device.wait_connected(1.0)
        assert device.get_status(timeout=1.0) == C.MS_STANDBY
        assert transport.written and transport.written[0][2] == C.MID_GETSTATUS

        payload = struct.pack('<8h', C.FACE_STATE_NORMAL, 1, 2, 3, 4, 5, 6, 7)
        transport.frames.put(Frame(C.MID_NOTE, bytes([C.NID_FACE_STATE]) + payload))
        assert wait_for(lambda: any(ev.kind == EVENT_FACE_STATE for ev in events))
        state = next(ev.data for ev in events if ev.kind == EVENT_FACE_STATE)
        assert state['state_name'] == '人脸正常'
        assert state['left'] == 1 and state['roll'] == 7
    finally:
        device.stop()


def test_device_request_timeout():
    transport = FakeTransport()
    device = X2000Device(_fake_settings(), transport_factory=lambda: transport)
    device.start(wait_ready=False)
    try:
        assert device.wait_connected(1.0)
        with pytest.raises(X2000Timeout):
            device.request(C.MID_GET_VERSION, timeout=0.1)
    finally:
        device.stop()


def test_device_reconnects_after_serial_failure():
    first = FakeTransport()
    second = FakeTransport()

    def factory():
        return first if not first.opened else second

    device = X2000Device(_fake_settings(), transport_factory=factory)
    device.start(wait_ready=False)
    try:
        assert device.wait_connected(1.0)
        first.fail_next_read = SerialConnectionError('模拟掉线')
        assert wait_for(lambda: second.opened and device.connected, timeout=2.0)
    finally:
        device.stop()


# ---------------------------------------------------------------------------
# 业务服务
# ---------------------------------------------------------------------------
def _verify_reply(user_id=7, name='张三', admin=1, unlock=200):
    raw = name.encode('utf-8')
    raw = (raw + b'\x00' * 32)[:32]
    payload = struct.pack('>H', user_id) + raw + bytes([admin, unlock])
    return Reply(mid=C.MID_VERIFY, result=C.MR_SUCCESS, data=payload)


def test_service_authenticate_parses_user_and_unlocks():
    stub = StubDevice({C.MID_VERIFY: _verify_reply()})
    hardware = FakeHardware()
    settings = X2000Settings.from_section({
        'port': 'FAKE', 'auto_unlock': '1', 'unlock_seconds': '2.5', 'verify_timeout': '5',
    })
    service = X2000Service(settings, hardware=hardware, device=stub)
    events = []
    service.add_listener(events.append)

    outcome = service.authenticate()

    assert outcome.success is True
    assert outcome.user_id == 7
    assert outcome.user_name == '张三'
    assert outcome.admin == 1
    assert outcome.unlock_status == C.UNLOCK_FACE_SUCCESS
    assert hardware.calls == [2.5]
    assert any(ev.kind == EVENT_VERIFY_RESULT for ev in events)
    assert any(ev.kind == EVENT_ACCESS_GRANTED for ev in events)


def test_service_enroll_single_sends_expected_payload():
    stub = StubDevice({C.MID_ENROLL_SINGLE: Reply(mid=C.MID_ENROLL_SINGLE, result=C.MR_SUCCESS,
                                                   data=struct.pack('>H', 9) + bytes([C.FACE_DIRECTION_MIDDLE]))})
    settings = X2000Settings.from_section({'port': 'FAKE', 'enroll_timeout': '10'})
    service = X2000Service(settings, device=stub)

    outcome = service.enroll_face_single('李四', admin=True)

    assert outcome.success is True
    assert outcome.user_id == 9
    msgid, payload, _timeout = stub.requests[-1]
    assert msgid == C.MID_ENROLL_SINGLE
    assert payload[0] == 1
    assert payload[1:1 + len('李四'.encode('utf-8'))] == '李四'.encode('utf-8')
    assert payload[33] == C.FACE_DIRECTION_MIDDLE


def test_service_authenticate_timeout_returns_failure():
    stub = StubDevice()
    service = X2000Service(X2000Settings.from_section({'port': 'FAKE'}), device=stub)
    outcome = service.authenticate(timeout=1)
    assert outcome.success is False
    assert outcome.result == C.MR_FAILED4_TIMEOUT
    assert outcome.error


# ---------------------------------------------------------------------------
# 插件适配器
# ---------------------------------------------------------------------------
def test_adapter_rejects_template_extraction_and_reports_unavailable_port():
    adapter = X2000DeviceAdapter(config={'x2000': {'port': 'NOT_A_REAL_PORT', 'serial_timeout': '0.05'}})
    assert set(adapter.modalities) == {'face', 'palmprint'}
    ok, reason = adapter.check_available()
    assert ok is False and reason

    with pytest.raises(NotImplementedError):
        adapter.extract(None)

    info = adapter.describe()
    assert info['template_export'] is False
    assert 'identify' in info['capabilities']
