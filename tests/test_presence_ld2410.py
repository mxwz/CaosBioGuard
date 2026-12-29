# -*- coding: utf-8 -*-
"""HLK-LD2410B 毫米波传感器协议、握手、并发互斥、掉线降级与快照共享测试（无真实硬件，模拟串口注入）。"""
from __future__ import annotations

import collections
import json
import struct
import threading
import time
from pathlib import Path

import pytest

from biometrics import presence as pr


def _make_ack(cmd: int, status: int = 0, data: bytes = b'', marker: int = 0x01) -> bytes:
    body = bytes([cmd & 0xFF, marker & 0xFF]) + struct.pack('<H', status) + bytes(data)
    return pr.CMD_HEADER + struct.pack('<H', len(body)) + body + pr.CMD_TAIL


VER_DATA = b'\x01\x00' + bytes.fromhex('02010E00FF01')  # 2 字节 fw_type + 6 字节版本


class FakeLD2410Serial:
    """模拟 LD2410B：收到命令帧后生成对应 ACK 放入 RX 缓冲；可控制是否周期吐主动上报帧。"""

    def __init__(self, baudrate: int = pr.BAUD_RATE, respond_conf: bool = True, respond_ver: bool = True, conf_status: int = 0):
        self.baudrate = baudrate
        self.respond_conf = respond_conf
        self.respond_ver = respond_ver
        self.conf_status = conf_status
        self._rx = bytearray()
        self._tx = bytearray()
        self._lock = threading.Lock()
        self.written_frames: list = []
        self.closed = False
        self.closed_count = 0
        self.read_calls = 0
        # 周期上报（即使握手过程中模块也可能已在上报）
        self.periodic_frame: bytes = b''
        self.periodic_interval_sec: float = 0.0
        self._last_periodic = 0.0

    def push_bytes(self, data: bytes) -> None:
        with self._lock:
            self._rx.extend(data)

    def write(self, data: bytes) -> None:
        with self._lock:
            self._tx.extend(data)
            buf = bytes(self._tx)
            while len(buf) >= 10 and buf.startswith(pr.CMD_HEADER):
                ln = int.from_bytes(buf[4:6], 'little')
                total = 10 + ln
                if len(buf) < total:
                    break
                frame = buf[:total]
                buf = buf[total:]
                cmd_word = int.from_bytes(frame[6:8], 'little')
                value = frame[8:6 + ln]
                self.written_frames.append((cmd_word, value))
                if cmd_word == pr.CMD_ENABLE_CONF:
                    if self.respond_conf:
                        self._rx.extend(_make_ack(cmd_word, self.conf_status, b'\x00\x00'))
                elif cmd_word == pr.CMD_QUERY_VERSION:
                    if self.respond_ver:
                        self._rx.extend(_make_ack(cmd_word, 0, VER_DATA))
                elif cmd_word == pr.CMD_DISABLE_CONF:
                    self._rx.extend(_make_ack(cmd_word, 0, b''))
            self._tx = bytearray(buf)

    def read_available(self, timeout: float = 0.2, max_bytes: int = 1024) -> bytes:
        self.read_calls += 1
        deadline = time.monotonic() + max(0.0, min(float(timeout), 0.2))
        while True:
            with self._lock:
                if self.closed:
                    raise OSError('port closed')
                if self.periodic_frame and self.periodic_interval_sec > 0:
                    now = time.monotonic()
                    if now - self._last_periodic >= self.periodic_interval_sec:
                        self._last_periodic = now
                        self._rx.extend(self.periodic_frame)
                if self._rx:
                    out = bytes(self._rx[:max_bytes])
                    del self._rx[:max_bytes]
                    return out
            if time.monotonic() >= deadline:
                return b''
            time.sleep(min(0.005, max(0.001, deadline - time.monotonic())))

    def reset_input_buffer(self) -> None:
        with self._lock:
            self._rx.clear()
            self._tx.clear()

    def close(self) -> None:
        with self._lock:
            self.closed = True
            self.closed_count += 1


# ---------------------------------------------------------------------------------------------
# 1. 协议精确字节与流解析
# ---------------------------------------------------------------------------------------------

def test_command_frame_bytes_match_official_protocol():
    assert pr.ld2410_build_cmd(pr.CMD_ENABLE_CONF, b'\x01\x00').hex() == 'fdfcfbfa0400ff00010004030201'
    assert pr.ld2410_build_cmd(pr.CMD_DISABLE_CONF).hex() == 'fdfcfbfa0200fe0004030201'
    assert pr.ld2410_build_cmd(pr.CMD_QUERY_VERSION).hex() == 'fdfcfbfa0200a00004030201'


def test_report_parser_normal_moving_still_empty_and_gates():
    p = pr.LD2410StreamParser()
    # 静止不动的人：state=0x02, 静止距离 135cm, 静止能量 80
    evs = p.feed(pr.ld2410_encode_report(0x02, still_dist=135, still_energy=80, detect_dist=135))
    assert len(evs) == 1
    r = evs[0]
    assert r['kind'] == 'report' and r['present_raw'] is True and r['stationary'] is True and r['moving'] is False
    assert r['target_state'] == 2 and r['distance_cm'] == 135 and r['valid_target'] is True
    assert r['distance_gate'] >= 1

    # 运动：state=0x01, 运动距离 80cm
    r2 = p.feed(pr.ld2410_encode_report(0x01, move_dist=80, move_energy=55, detect_dist=90))[0]
    assert r2['moving'] is True and r2['stationary'] is False and r2['distance_cm'] == 80

    # 运动+静止：state=0x03
    r3 = p.feed(pr.ld2410_encode_report(0x03, move_dist=120, still_dist=115, detect_dist=120))[0]
    assert r3['moving'] is True and r3['stationary'] is True and r3['present_raw'] is True

    # 无人：state=0x00
    r0 = p.feed(pr.ld2410_encode_report(0x00, detect_dist=50))[0]
    assert r0['present_raw'] is False and r0['target_state'] == 0 and r0['valid_target'] is True

    # 校准状态 state>=4：不能当成人体目标也不能触发「人离开」跳变，valid_target=False 由上层忽略
    rc = p.feed(pr.ld2410_encode_report(0x05, detect_dist=90))[0]
    assert rc['valid_target'] is False


def test_report_parser_engineering_mode_sticky_bytes_and_resync():
    p = pr.LD2410StreamParser()
    eng = pr.ld2410_encode_report(0x02, still_dist=210, still_energy=33, detect_dist=210, engineering=True)
    normal = pr.ld2410_encode_report(0x01, move_dist=66, move_energy=10, detect_dist=70)
    # 前导垃圾 + 粘包（工程帧 + 正常帧）→ 全部解析出来
    evs = p.feed(b'\x99\x88\x00\xff' + eng + normal)
    assert [e['target_state'] for e in evs] == [2, 1]
    assert evs[0]['still_dist_cm'] == 210

    # 逐 1 字节喂入半包 → 只在集齐一帧时输出
    p2 = pr.LD2410StreamParser()
    out = []
    raw = normal + eng[:15]
    for b in raw:
        out.extend(p2.feed(bytes([b])))
    assert len(out) == 1 and out[0]['distance_cm'] == 66

    # 破坏帧内校验字节（seg[1] 不是 0xAA）与错误帧尾 → 拒绝解析并能重新同步到下一帧
    bad = bytearray(normal)
    bad[7] = 0xAB  # seg[1] = frame[7] 破坏 0xAA
    bad_tail = bytearray(normal)
    bad_tail[-1] = 0x99  # 破坏 DATA_TAIL
    p3 = pr.LD2410StreamParser()
    evs3 = p3.feed(bytes(bad) + bytes(bad_tail) + normal)
    assert len(evs3) == 1 and evs3[0]['distance_cm'] == 66
    assert p3.stats['report_frames'] == 1


def test_stream_parser_does_not_lose_half_frame_after_ack():
    """ACK 帧和紧随其后的半帧上报在同一 chunk 到达时，解析器必须保留半帧并在补齐后完整输出。"""
    p = pr.LD2410StreamParser()
    ack = _make_ack(0xFF, 0, b'\x00\x00')
    rep = pr.ld2410_encode_report(0x02, still_dist=150, still_energy=40, detect_dist=150)
    evs1 = p.feed(ack + rep[:11])
    assert [e['kind'] for e in evs1] == ['ack']
    evs2 = p.feed(rep[11:])
    assert len(evs2) == 1 and evs2[0]['kind'] == 'report' and evs2[0]['distance_cm'] == 150


# ---------------------------------------------------------------------------------------------
# 2. 协议握手与只读安全保证
# ---------------------------------------------------------------------------------------------

def test_handshake_success_sends_only_read_commands_and_always_ends_conf():
    io = FakeLD2410Serial()
    # 在 ACK 之间混入周期上报帧，测试跳过主动帧找 ACK 的能力
    orig_read = io.read_available
    injected = {'done': False}

    def noisy_read(timeout, max_bytes):
        with io._lock:
            if not injected['done'] and io._rx:
                injected['done'] = True
                io._rx = bytearray(pr.ld2410_encode_report(1, move_dist=50)) + io._rx
        return orig_read(timeout, max_bytes)

    io.read_available = noisy_read
    res = pr.perform_ld2410_handshake(io, timeout_sec=1.0)
    assert res['ok'] is True and res['supported'] is True
    cmds = [c for c, _ in io.written_frames]
    assert cmds == [pr.CMD_ENABLE_CONF, pr.CMD_QUERY_VERSION, pr.CMD_DISABLE_CONF]
    # 绝不写最大距离门/灵敏度/无人延时等掉电配置命令
    assert 0x00AE not in cmds and 0x00A8 not in cmds and 0x0062 not in cmds


def test_handshake_wrong_device_timeout_still_sends_disable_conf():
    # 普通 USB 转串口或错误波特率（收不到 ACK）→ 失败并置 supported=False
    io = FakeLD2410Serial(respond_conf=False)
    t0 = time.monotonic()
    res = pr.perform_ld2410_handshake(io, timeout_sec=0.35)
    assert res['ok'] is False and res['supported'] is False
    assert res['reason'] == 'enable_conf_timeout'
    assert time.monotonic() - t0 < 2.0
    assert io.written_frames[-1][0] == pr.CMD_DISABLE_CONF  # finally 兜底发结束配置


def test_handshake_nonzero_status_and_version_failure():
    io_bad_st = FakeLD2410Serial(conf_status=1)
    res1 = pr.perform_ld2410_handshake(io_bad_st, timeout_sec=0.4)
    assert res1['ok'] is False and res1['reason'] == 'enable_conf_status'
    assert io_bad_st.written_frames[-1][0] == pr.CMD_DISABLE_CONF

    io_no_ver = FakeLD2410Serial(respond_ver=False)
    res2 = pr.perform_ld2410_handshake(io_no_ver, timeout_sec=0.4)
    assert res2['ok'] is False and res2['reason'] == 'version_ack_invalid'
    assert io_no_ver.written_frames[-1][0] == pr.CMD_DISABLE_CONF


def test_handshake_ignores_fake_ack_without_marker_or_bad_tail():
    # 只伪造头部而不符合 ACK marker=0x01 或尾包的数据不能让握手误判通过
    io = FakeLD2410Serial(respond_conf=False, respond_ver=False)
    fake_bad_marker = _make_ack(0xFF, 0, b'\x00\x00', marker=0x02)
    io.push_bytes(fake_bad_marker)
    res = pr.perform_ld2410_handshake(io, timeout_sec=0.35)
    assert res['ok'] is False


# ---------------------------------------------------------------------------------------------
# 3. 配置、端口冲突与跨进程锁互斥
# ---------------------------------------------------------------------------------------------

class _FakeCfg:
    def __init__(self, mapping):
        self.m = {str(k).lower(): v for k, v in mapping.items()}

    def get_section(self, section):
        prefix = str(section).strip().lower() + '.'
        return {k[len(prefix):]: v for k, v in self.m.items() if k.startswith(prefix)}

    def get(self, section, key=None, default=None):
        # 与 config_manager.ConfigManager.get(section, option, default) 契约一致：section + option 两段
        if key is None:
            return self.m.get(str(section).lower(), default)
        return self.m.get(f'{section}.{key}'.lower(), default)


def test_validate_port_rejects_conflicts_and_traversal(tmp_path):
    cfg = _FakeCfg({
        'nfc.uart_port': 'COM21',
        'x2000.port': 'COM22',
        'hardware.fingerprint_port': 'COM23',
    })
    assert pr.validate_presence_port('', cfg)['valid'] is False
    assert pr.validate_presence_port('/dev/../etc/passwd', cfg)['reason'] == 'invalid_path'
    assert pr.validate_presence_port('COM 21', cfg)['reason'] == 'invalid_path'
    r_nfc = pr.validate_presence_port('COM21', cfg)
    assert r_nfc['valid'] is False and r_nfc['reason'] == 'conflict_config'
    assert pr.validate_presence_port('COM22', cfg)['reason'] == 'conflict_config'
    assert pr.validate_presence_port('COM23', cfg)['reason'] == 'conflict_config'
    assert pr.validate_presence_port('COM99', cfg)['valid'] is True


def test_serial_file_lock_blocks_second_owner(tmp_path):
    p1 = pr.SerialFileLock('COM77', lock_dir=str(tmp_path))
    assert p1.acquire() is True
    p2 = pr.SerialFileLock('COM77', lock_dir=str(tmp_path))
    # 同进程两个不同 fd（在 Linux flock 按 open file description 互斥，在 Windows msvcrt 按字节范围互斥）都不能重入抢锁
    try:
        assert p2.acquire() is False
        p2.release()
        # 不同串口锁互不影响
        p3 = pr.SerialFileLock('COM78', lock_dir=str(tmp_path))
        assert p3.acquire() is True
        p3.release()
    finally:
        p1.release()
    # 释放后可以再获取
    assert p2.acquire() is True
    p2.release()


def test_probe_presence_never_opens_serial_when_snapshot_fresh_or_lock_held(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, 'sys_is_linux', lambda: False)
    monkeypatch.setenv('CAOS_LD2410_LOCK_DIR', str(tmp_path))
    cfg = _FakeCfg({
        'presence.port': 'COM55',
        'presence.snapshot_file': str(tmp_path / 'snap.json'),
    })
    pr.clear_presence_cache()

    # 1) 未配置端口 → 不碰串口
    empty_cfg = _FakeCfg({})
    called = []
    r0 = pr.probe_presence(empty_cfg, probe_handshake=True, serial_factory=lambda p, b: called.append(1))
    assert r0['configured'] is False and called == []

    # 2) 常驻快照新鲜（Qt 监测在跑）→ Web 默认查询只读快照，不碰串口
    pr.write_presence_snapshot(str(tmp_path / 'snap.json'), {
        'updated_at': time.time(), 'online': True, 'supported': True, 'present': True,
        'raw_present': True, 'target_state': 2, 'distance_cm': 140, 'distance_gate': 2,
        'firmware': 'V1.0', 'detail': 'LD2410B 在线',
    })
    r1 = pr.probe_presence(cfg, probe_handshake=False, serial_factory=lambda p, b: called.append('open1'))
    assert r1['ok'] is True and r1['supported'] is True and r1['present'] is True
    assert r1['distance_cm'] == 140 and r1['distance_m'] == 1.4 and called == []
    # 即使 probe_handshake=True，快照新鲜时也不抢锁开串口
    r1b = pr.probe_presence(cfg, probe_handshake=True, serial_factory=lambda p, b: called.append('open2'))
    assert r1b['ok'] is True and called == []

    # 3) 快照过期 + 他人持锁（模拟已有监测或其它进程占用）→ 绝不打开串口
    pr.write_presence_snapshot(str(tmp_path / 'snap.json'), {
        'updated_at': time.time() - 100, 'online': True, 'supported': True, 'present': True,
    })
    holder = pr.SerialFileLock('COM55', lock_dir=str(tmp_path))
    assert holder.acquire() is True
    try:
        r2 = pr.probe_presence(cfg, probe_handshake=True, serial_factory=lambda p, b: called.append('open3'))
        assert r2['ok'] is False and r2.get('busy') is True
        assert called == []  # 关键安全断言：锁被占用时一次都没调用 serial_factory 打开串口！
    finally:
        holder.release()

    # 4) 锁已释放 → 现在可以正常握手探测
    io_ok = FakeLD2410Serial()
    r3 = pr.probe_presence(cfg, probe_handshake=True, serial_factory=lambda p, b: io_ok)
    assert r3['ok'] is True and r3['supported'] is True
    assert io_ok.closed is True  # 探测完必须关闭串口，不长期占用


def test_probe_presence_node_missing_and_wrong_device():
    # 非配置状态返回 configured=False
    r = pr.probe_presence(_FakeCfg({}), probe_handshake=False)
    assert r['configured'] is False and r['ok'] is False
    # 串口节点不存在 → 明确 node_missing
    if __import__('os').name != 'nt':
        r2 = pr.probe_presence(_FakeCfg({'presence.port': '/dev/nonexistent_ld2410_999'}), probe_handshake=False)
        assert r2['ok'] is False
        assert r2['node_exists'] is False or '不存在' in r2['detail']


# ---------------------------------------------------------------------------------------------
# 4. PresenceMonitor 常驻线程：协议上线、有人/无人平滑、掉线降级与快照落盘
# ---------------------------------------------------------------------------------------------

def test_monitor_online_presence_offline_and_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, 'sys_is_linux', lambda: False)
    monkeypatch.setenv('CAOS_LD2410_LOCK_DIR', str(tmp_path))

    snap_file = tmp_path / 'mon_snap.json'
    cfg_dict = {
        'presence.port': 'COM66',
        'presence.offline_sec': '1.2',   # 测试用 1.2s 心跳超时（最小允许 1.0）
        'presence.hold_sec': '0.5',
        'presence.reconnect_sec': '2.0',
        'presence.snapshot_file': str(snap_file),
    }

    cfg = _FakeCfg(cfg_dict)
    io = FakeLD2410Serial()
    factory_calls = []

    def factory(port, baud):
        factory_calls.append((port, baud))
        return io

    offline_reasons = []
    mon = pr.PresenceMonitor(cfg, serial_factory=factory, on_offline=lambda msg: offline_reasons.append(msg), snapshot_interval_sec=0.2)
    mon.start()
    try:
        # 等待握手完成上线（模拟器收到命令立即回 ACK，通常在 50ms 内完成）
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and not mon.hardware_ready():
            time.sleep(0.03)
        assert mon.hardware_ready() is True, mon.snapshot()
        # 实际发出的握手命令序列干净
        sent_cmds = [c for c, _ in io.written_frames]
        assert sent_cmds[:3] == [pr.CMD_ENABLE_CONF, pr.CMD_QUERY_VERSION, pr.CMD_DISABLE_CONF]

        # 推送静止人体帧 → present=True
        io.push_bytes(pr.ld2410_encode_report(0x02, still_dist=125, still_energy=60, detect_dist=125))
        time.sleep(0.1)
        assert mon.is_present() is True
        snap = mon.snapshot()
        assert snap['online'] is True and snap['present'] is True and snap['distance_cm'] == 125
        assert snap['stationary'] is True and snap['target_state'] == 2

        # 快照文件已原子写入（供 Web 进程读取而不碰串口）
        time.sleep(0.3)
        data = json.loads(snap_file.read_text(encoding='utf-8'))
        assert data['owner_pid'] and data['port'] == 'COM66'
        # Web 侧 probe_presence(probe_handshake=False) 直接读到在线快照而不打开新串口
        read_back = pr.read_presence_snapshot(cfg)
        assert read_back is not None and read_back['stale'] is False and read_back['online'] is True

        # 推送无人帧 → 经过 hold_sec（0.5s）保持期后 present=False，且不会误触发离线
        io.push_bytes(pr.ld2410_encode_report(0x00, detect_dist=30))
        time.sleep(0.8)
        assert mon.is_present() is False
        assert offline_reasons == [] and mon.hardware_ready() is True

        # 模拟传感器断电/拔线：不再收到任何帧 → 超过 offline_sec（1.2s）后离线、present 立即 False、触发回调
        deadline2 = time.monotonic() + 4.0
        while time.monotonic() < deadline2 and (mon.hardware_ready() or not offline_reasons):
            time.sleep(0.05)
        assert mon.hardware_ready() is False
        assert mon.is_present() is False
        assert offline_reasons and ('未收到 LD2410' in offline_reasons[0] or '离线' in offline_reasons[0] or '掉线' in offline_reasons[0])
        assert io.closed is True  # 离线后及时关闭旧串口句柄

        # stop() 后无残留线程、串口关闭
        mon.stop(timeout=2.0)
        assert not (mon._thread and mon._thread.is_alive())
    finally:
        mon.stop(timeout=2.0)


def test_monitor_refuses_port_already_held_by_other_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, 'sys_is_linux', lambda: False)
    monkeypatch.setenv('CAOS_LD2410_LOCK_DIR', str(tmp_path))
    monkeypatch.setattr(pr, '_other_process_port_pids', lambda port: [])

    # 另一个进程/线程已持有 COM88 的监测锁
    holder = pr.SerialFileLock('COM88', lock_dir=str(tmp_path))
    assert holder.acquire() is True
    opened = []
    try:
        cfg = _FakeCfg({
            'presence.port': 'COM88',
            'presence.snapshot_file': str(tmp_path / 'snap88.json'),
            'presence.reconnect_sec': '2',
        })
        mon = pr.PresenceMonitor(cfg, serial_factory=lambda p, b: opened.append(p) or FakeLD2410Serial())
        mon.start()
        time.sleep(0.4)
        assert mon.hardware_ready() is False
        assert mon.snapshot()['reason'] == 'lock_held'
        assert opened == []  # 绝不打开被别人锁住的串口
        mon.stop(timeout=1.0)
    finally:
        holder.release()
