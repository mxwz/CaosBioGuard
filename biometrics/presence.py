"""HLK-LD2410B 毫米波人体存在传感器（UART）驱动、协议探测与待机占用状态监视。

参考协议：Hi-Link《HLK-LD2410B 串口通信协议 v1.02》及 ESPHome `ld2410` 成熟实现逐字节核对。
默认串口参数：**256000 8N1**（TTL 3.3V 电平，模块供电 5V / 电流 >200mA）。

安全与稳定性设计（对应三档待机准入）：
1. **协议级硬件握手，而非「端口存在即认硬件」**：只有完成「开启配置(0xFF) → 读版本(0xA0) ACK 状态成功 →
   结束配置(0xFE)」且收到周期合法目标帧，才把 ``supported=True`` 报给 UI/配置层；插错 USB 转串口或只插了普通
   TTL 模块时 ``supported=False``，``standby`` 不可用、UI 选项置灰。
2. **只读握手，不改雷达参数**：不在初始化时写最大距离门/灵敏度/无人延时等掉电保存参数；每次结束配置命令
   都在 ``finally`` 中兜底发送，确保雷达回到正常上报模式。
3. **跨进程绝不同时开同一串口**：Qt 终端 ``PresenceMonitor`` 常驻持有非阻塞跨进程文件锁（Linux ``flock``，
   Windows ``msvcrt``）并在 Linux 上给串口 fd 设置 ``TIOCEXCL`` 独占；Web 进程默认只读共享内存快照
   （``/dev/shm``，不磨损 SD 卡）或尝试非阻塞锁。手改 ini 或误点「重测」都不会把正在使用的串口数据帧瓜分乱。
4. **冲突隔离与运行进程检查**：拒绝使用被 NFC UART / 指纹 / X2000 等其他配置占用的串口路径；若检测到
   其他进程已打开该串口（如 ADAS `car-edge` 串口或控制台），返回 ``busy`` 并拒绝抢占。
5. **运行中掉线立即识别**：LD2410B 在无人状态下也会持续周期上报目标帧，因此超过 ``offline_sec``（默认 3 秒）
   收不到合法周期帧即判定离线，立即 ``present=False`` 并通知上层恢复摄像头/降级 ``light``。

接线安全提醒（写文档与界面）：LD2410B 的 VCC 接 5V，TX/RX 为 3.3V TTL，**禁止用 RS232 电平直连**。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import select
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

# ---- 协议常量（官方 v1.02 + ESPHome ld2410.cpp 双重核对） -------------------------------------
BAUD_RATE = 256000
CMD_HEADER = b'\xFD\xFC\xFB\xFA'
CMD_TAIL = b'\x04\x03\x02\x01'
DATA_HEADER = b'\xF4\xF3\xF2\xF1'
DATA_TAIL = b'\xF8\xF7\xF6\xF5'

CMD_ENABLE_CONF = 0x00FF
CMD_DISABLE_CONF = 0x00FE
CMD_QUERY_VERSION = 0x00A0
CMD_QUERY_PARAMS = 0x0061

NORMAL_FRAME_DATA_LEN = 13        # 正常模式数据段长度 L=13，整帧 10+L=23 字节
MAX_FRAME_DATA_LEN = 256
TARGET_VALID_MAX = 4              # state 0..3 为人体目标状态；>=4 为背景校准过程状态（ESPHome 不更新占用状态）

# Linux ioctl 常量（asm-generic/termbits.h / ioctl.h）
_TCGETS2 = 0x5401
_TCSETS2 = 0x5403
_TIOCEXCL = 0x540C
_TERMIOS2_FMT = '4IB19sII'        # 精确 44 字节（已在树莓派 3.13 / Linux PTY 实测通过）
_BOTHER = 0o10000
_CBAUD = 0o10017


# =============================================================================================
# 1. 纯协议编解码（无 IO，可 100% 单测）
# =============================================================================================

def ld2410_build_cmd(cmd_word: int, value: bytes = b'') -> bytes:
    """构造雷达命令帧：FD FC FB FA | len(2,LE)=len(value)+2 | cmd(2,LE) | value | 04 03 02 01。"""
    body = struct.pack('<H', int(cmd_word) & 0xFFFF) + bytes(value or b'')
    return CMD_HEADER + struct.pack('<H', len(body)) + body + CMD_TAIL


def ld2410_encode_report(
    state: int,
    move_dist: int = 0,
    move_energy: int = 0,
    still_dist: int = 0,
    still_energy: int = 0,
    detect_dist: int = 0,
    engineering: bool = False,
) -> bytes:
    """构造雷达主动上报数据帧（测试/模拟器与协议回环验证用；严格遵循 23 字节正常帧偏移）。"""
    seg = bytearray(13)
    seg[0] = 0x01 if engineering else 0x02
    seg[1] = 0xAA
    seg[2] = int(state) & 0xFF
    seg[3:5] = struct.pack('<H', max(0, min(65535, int(move_dist))))
    seg[5] = int(move_energy) & 0xFF
    seg[6:8] = struct.pack('<H', max(0, min(65535, int(still_dist))))
    seg[8] = int(still_energy) & 0xFF
    seg[9:11] = struct.pack('<H', max(0, min(65535, int(detect_dist))))
    seg[11] = 0x55
    seg[12] = 0x00
    if engineering:
        # 工程模式固定 11 字节目标数据在前，中间为各距离门能量明细，0x55 0x00 仍在整段末尾
        seg = seg[:11] + (b'\x00' * 22) + b'\x55\x00'
    return DATA_HEADER + struct.pack('<H', len(seg)) + bytes(seg) + DATA_TAIL


def _pick_distance_cm(state: int, move_dist: int, still_dist: int, detect_dist: int) -> int:
    """按目标状态挑选代表性距离（厘米）：静止优先用静止距离，运动用运动距离，二者都有取较近者，兜底检测距离。"""
    if state == 1 and move_dist > 0:
        return int(move_dist)
    if state == 2 and still_dist > 0:
        return int(still_dist)
    cand = [d for d in (move_dist, still_dist) if d > 0]
    if cand:
        return int(min(cand))
    return int(detect_dist) if detect_dist > 0 else 0


class LD2410StreamParser:
    """流式帧解析器：同时处理命令 ACK 帧与周期主动上报帧，允许两者粘包、半包和夹杂噪声字节。"""

    def __init__(self, max_buffer: int = 16384) -> None:
        self.buf = bytearray()
        self.max_buffer = int(max_buffer)
        self.stats = {'report_frames': 0, 'ack_frames': 0, 'dropped_bytes': 0}

    def reset(self) -> None:
        self.buf.clear()

    def feed(self, chunk: bytes) -> List[Dict[str, Any]]:
        if chunk:
            self.buf.extend(chunk)
        if len(self.buf) > self.max_buffer:
            # 长时间收不到帧头时保留末尾一段足够容纳一帧的尾部，防内存膨胀
            drop = len(self.buf) - self.max_buffer // 2
            del self.buf[:drop]
            self.stats['dropped_bytes'] += drop
        out: List[Dict[str, Any]] = []
        while True:
            pos_cmd = self.buf.find(CMD_HEADER)
            pos_dat = self.buf.find(DATA_HEADER)
            positions = [p for p in (pos_cmd, pos_dat) if p >= 0]
            if not positions:
                # 无帧头：只保留末尾可能的半帧头前缀（最多 3 字节）
                keep = 0
                for k in (1, 2, 3):
                    tail = bytes(self.buf[-k:])
                    if CMD_HEADER.startswith(tail) or DATA_HEADER.startswith(tail):
                        keep = k
                drop = len(self.buf) - keep
                if drop > 0:
                    del self.buf[:drop]
                    self.stats['dropped_bytes'] += drop
                break
            pos = min(positions)
            if pos > 0:
                del self.buf[:pos]
                self.stats['dropped_bytes'] += pos
            # 现在 buf[0:4] 是某一类帧头
            is_cmd = self.buf[:4] == CMD_HEADER
            header_len = 6
            if len(self.buf) < header_len:
                break
            ln = int.from_bytes(self.buf[4:6], 'little')
            if is_cmd:
                valid_len = 6 <= ln <= 512
            else:
                valid_len = 11 <= ln <= MAX_FRAME_DATA_LEN
            if not valid_len:
                del self.buf[0]
                self.stats['dropped_bytes'] += 1
                continue
            total = 10 + ln
            if len(self.buf) < total:
                break  # 等后续半包数据
            frame = bytes(self.buf[:total])
            if is_cmd:
                if frame[6 + ln:10 + ln] != CMD_TAIL:
                    del self.buf[0]
                    self.stats['dropped_bytes'] += 1
                    continue
                del self.buf[:total]
                body = frame[6:6 + ln]
                # body = cmd_low(1), ack_marker(1)==0x01, status(2,LE), payload...
                if body[1] != 0x01:
                    self.stats['dropped_bytes'] += total
                    continue
                status = int.from_bytes(body[2:4], 'little')
                ack_data = body[4:]
                ack: Dict[str, Any] = {
                    'kind': 'ack',
                    'cmd': body[0],
                    'status': status,
                    'data': ack_data,
                    'data_hex': ack_data.hex().upper(),
                }
                if body[0] == (CMD_QUERY_VERSION & 0xFF) and status == 0 and len(ack_data) >= 8:
                    ver = ack_data[2:8]
                    ack['version_hex'] = ver.hex().upper()
                    ack['version_label'] = f'固件字节 {ver.hex().upper()}（原始 {ack_data.hex().upper()}）'
                self.stats['ack_frames'] += 1
                out.append(ack)
            else:
                if frame[6 + ln:10 + ln] != DATA_TAIL:
                    del self.buf[0]
                    self.stats['dropped_bytes'] += 1
                    continue
                seg = frame[6:6 + ln]
                del self.buf[:total]
                # 校验帧内固定字节：seg[1]=AA、seg[-2]=55、seg[-1]=00
                if seg[1] != 0xAA or seg[-2] != 0x55 or seg[-1] != 0x00:
                    self.stats['dropped_bytes'] += total
                    continue
                state = int(seg[2])
                move_dist = int.from_bytes(seg[3:5], 'little')
                move_energy = int(seg[5])
                still_dist = int.from_bytes(seg[6:8], 'little')
                still_energy = int(seg[8])
                detect_dist = int.from_bytes(seg[9:11], 'little')
                valid_target = state < TARGET_VALID_MAX
                # gate 按 0.75m 一门粗算（1 号门中心 ~0.375m；这里给近似门号用于展示与距离上限判断）
                dist_cm = _pick_distance_cm(state, move_dist, still_dist, detect_dist)
                gate = max(0, min(8, int((dist_cm + 37.5) // 75))) if dist_cm > 0 else 0
                self.stats['report_frames'] += 1
                out.append({
                    'kind': 'report',
                    'frame_type': int(seg[0]),
                    'target_state': state,
                    'valid_target': valid_target,
                    'present_raw': bool(valid_target and (state & 0x03)),
                    'moving': bool(valid_target and (state & 0x01)),
                    'stationary': bool(valid_target and (state & 0x02)),
                    'move_dist_cm': move_dist,
                    'move_energy': move_energy,
                    'still_dist_cm': still_dist,
                    'still_energy': still_energy,
                    'detect_dist_cm': detect_dist,
                    'distance_cm': dist_cm,
                    'distance_gate': gate,
                })
        return out


# =============================================================================================
# 2. 配置读取与端口冲突检查
# =============================================================================================

def _section_dict(config: Any, section: str) -> Dict[str, Any]:
    if config is None:
        return {}
    try:
        sec: Dict[str, Any] = {}
        if hasattr(config, 'get_section'):
            raw = config.get_section(section) or {}
            for k, v in dict(raw).items():
                sec[str(k).strip().lower()] = v
            return sec
        # 兼容 configparser.ConfigParser 及测试 FakeConfig（优先逐项常用 key 读取）
        common_keys = (
            'type', 'port', 'baudrate', 'offline_sec', 'hold_sec', 'reconnect_sec',
            'wake_max_gate', 'standby_idle_gate', 'snapshot_file',
        )
        for k in common_keys:
            try:
                v = config.get(section, k, None)
            except TypeError:
                v = config.get(f'{section}.{k}', None)
            except Exception:
                v = None
            if v is not None:
                sec[k] = v
        return sec
    except Exception:
        return {}


def _cfg_get_any(config: Any, section: str, keys: Tuple[str, ...], default: Any = None) -> Any:
    sec = _section_dict(config, section)
    for k in keys:
        if k in sec and str(sec[k]).strip() != '':
            return sec[k]
    return default


def _as_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        f = float(val)
    except Exception:
        return float(default)
    if f < lo:
        return float(lo)
    if f > hi:
        return float(hi)
    return f


def _as_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        v = int(float(val))
    except Exception:
        return int(default)
    return max(lo, min(hi, v))


def _normalize_port(p: Any) -> str:
    s = str(p or '').strip()
    if not s:
        return ''
    try:
        if os.path.isabs(s) or '/' in s:
            return os.path.realpath(s)
    except Exception:
        pass
    return s.upper() if re.fullmatch(r'(?i)COM\d+', s) else s


def presence_config(config_manager: Any = None) -> Dict[str, Any]:
    """读取 ``[Presence]`` 配置（全部只读，不写入 ini）。"""
    port = str(_cfg_get_any(config_manager, 'Presence', ('port',), '') or '').strip()
    sensor_type = str(_cfg_get_any(config_manager, 'Presence', ('type',), 'ld2410') or 'ld2410').strip().lower()
    return {
        'port': port,
        'type': sensor_type if sensor_type in ('ld2410', 'ld2410b', 'mmwave') else 'ld2410',
        'baudrate': _as_int(_cfg_get_any(config_manager, 'Presence', ('baudrate',), BAUD_RATE), BAUD_RATE, 9600, 921600),
        'offline_sec': _as_float(_cfg_get_any(config_manager, 'Presence', ('offline_sec',), 3.0), 3.0, 1.0, 15.0),
        'hold_sec': _as_float(_cfg_get_any(config_manager, 'Presence', ('hold_sec',), 1.0), 1.0, 0.0, 10.0),
        'reconnect_sec': _as_float(_cfg_get_any(config_manager, 'Presence', ('reconnect_sec',), 5.0), 5.0, 2.0, 60.0),
        'wake_max_gate': _as_int(_cfg_get_any(config_manager, 'Presence', ('wake_max_gate',), 8), 8, 1, 8),
        'snapshot_file': str(_cfg_get_any(config_manager, 'Presence', ('snapshot_file',), '') or '').strip(),
    }


def _configured_other_serial_ports(config_manager: Any) -> List[Tuple[str, str]]:
    """从 ini 中收集其他外设已占用的串口（用于冲突拦截）。"""
    out: List[Tuple[str, str]] = []
    specs = (
        ('NFC', ('uart_port',)),
        ('Fingerprint', ('port', 'serial_port')),
        ('X2000', ('port', 'serial_port')),
        ('Hardware', ('nfc_uart_port', 'fingerprint_port', 'fingerprint_uart_port', 'x2000_port', 'door_uart_port')),
    )
    for section, keys in specs:
        for k in keys:
            val = str(_cfg_get_any(config_manager, section, (k,), '') or '').strip()
            if val:
                out.append((f'[{section}] {k}', _normalize_port(val)))
    # 同时检查 [Hardware] / 其他 section 中任何指向 /dev/tty* 的非 presence_port 键
    for section in ('Hardware', 'Serial', 'Peripherals'):
        sec = _section_dict(config_manager, section)
        for k, v in sec.items():
            sval = str(v or '').strip()
            if not sval or 'presence' in k:
                continue
            if sval.startswith('/dev/') and ('tty' in sval or 'serial' in sval):
                out.append((f'[{section}] {k}', _normalize_port(sval)))
    return out


def _other_process_port_pids(port: str) -> List[int]:
    """Linux：检查是否有**其他进程**打开了该串口节点（避免抢占 ADAS/控制台等外部进程）。"""
    pids: List[int] = []
    if not sys_is_linux() or not os.path.isdir('/proc'):
        return pids
    target_real = os.path.realpath(port)
    self_pid = os.getpid()
    try:
        entries = os.listdir('/proc')
    except Exception:
        return pids
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == self_pid:
            continue
        fd_dir = f'/proc/{pid}/fd'
        try:
            fds = os.listdir(fd_dir)
        except Exception:
            continue
        for fd in fds:
            try:
                link = os.readlink(f'{fd_dir}/{fd}')
            except Exception:
                continue
            try:
                if os.path.realpath(link) == target_real:
                    if pid not in pids:
                        pids.append(pid)
                    break
            except Exception:
                continue
    return sorted(pids)


def sys_is_linux() -> bool:
    return sys.platform.startswith('linux')


def validate_presence_port(
    port: str,
    config_manager: Any = None,
    check_open_fds: bool = True,
) -> Dict[str, Any]:
    """串口路径合法性、冲突与占用检查（不打开串口设备）。"""
    raw = str(port or '').strip()
    if not raw:
        return {'valid': False, 'reason': 'not_configured', 'detail': '未配置人体传感器串口（请在 edge.ini 的 [Presence] port 指定，如 /dev/ttyUSB0）'}
    if len(raw) > 128 or any(ch in raw for ch in ('\x00', '\n', '\r', ' ', '\t')):
        return {'valid': False, 'reason': 'invalid_path', 'detail': f'串口路径格式非法：{raw[:40]!r}（不能包含空格或控制字符）'}
    is_posix_abs = raw.startswith('/') and ('..' not in raw) and ('\\' not in raw)
    is_win_com = bool(re.fullmatch(r'(?i)COM\d{1,3}', raw)) or bool(raw.startswith('\\\\.\\COM') and '..' not in raw)
    if '..' in raw or not (is_posix_abs or is_win_com):
        return {'valid': False, 'reason': 'invalid_path', 'detail': f'串口路径应形如 /dev/ttyUSB0、/dev/serial/by-id/... 或 COM3（禁止 .. 路径段）：{raw[:60]}'}
    norm = _normalize_port(raw)
    for label, other_norm in _configured_other_serial_ports(config_manager):
        if other_norm and other_norm == norm:
            return {
                'valid': False, 'reason': 'conflict_config',
                'detail': f'串口 {raw} 与配置项 {label} 冲突（同一串口不能同时给人体传感器和其他外设使用），已拒绝打开',
            }
    node_exists: Optional[bool]
    if os.name != 'nt':
        node_exists = os.path.exists(raw)
    else:
        node_exists = None  # Windows COM 口是否存在交由串口打开结果反馈
    if node_exists is False:
        return {
            'valid': False, 'reason': 'node_missing', 'node_exists': False,
            'detail': f'串口节点 {raw} 当前不存在（USB 转串口未插入或设备号变化，可用 /dev/serial/by-id/ 下稳定路径）',
        }
    pids: List[int] = []
    if check_open_fds:
        pids = _other_process_port_pids(raw)
    return {'valid': True, 'node_exists': node_exists, 'other_pids': pids, 'detail': ''}


# =============================================================================================
# 3. 跨进程串口文件锁（flock / msvcrt）与原子快照
# =============================================================================================

def _hash_port(port: str) -> str:
    return hashlib.sha1(_normalize_port(port).encode('utf-8', errors='replace')).hexdigest()[:14]


class SerialFileLock:
    """跨进程非阻塞独占文件锁（进程崩溃退出时操作系统自动释放）。"""

    def __init__(self, port: str, lock_dir: Optional[str] = None) -> None:
        base = lock_dir or os.environ.get('CAOS_LD2410_LOCK_DIR') or tempfile.gettempdir()
        self.path = os.path.join(base, f'caos_ld2410_{_hash_port(port)}.lock')
        self._fh: Any = None
        self.acquired = False

    def acquire(self) -> bool:
        if self.acquired:
            return True
        try:
            fh = open(self.path, 'a+b')
            if fh.tell() == 0:
                try:
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() == 0:
                        fh.write(b'0')
                        fh.flush()
                except Exception:
                    pass
            os.lseek(fh.fileno(), 0, os.SEEK_SET)
            if os.name == 'posix':
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif os.name == 'nt':
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            self._fh = fh
            self.acquired = True
            return True
        except Exception:
            try:
                fh.close()
            except Exception:
                pass
            self._fh = None
            self.acquired = False
            return False

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        self.acquired = False
        if fh is None:
            return
        try:
            os.lseek(fh.fileno(), 0, os.SEEK_SET)
            if os.name == 'posix':
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            elif os.name == 'nt':
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception:
            pass
        try:
            fh.close()
        except Exception:
            pass

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def default_snapshot_path(port: str, snapshot_file: str = '') -> str:
    if snapshot_file:
        return snapshot_file
    base = '/dev/shm' if (sys_is_linux() and os.path.isdir('/dev/shm') and os.access('/dev/shm', os.W_OK)) else tempfile.gettempdir()
    return os.path.join(base, f'caos_presence_{_hash_port(port)}.json')


def write_presence_snapshot(path: str, data: Dict[str, Any]) -> bool:
    try:
        tmp = f'{path}.tmp.{os.getpid()}'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def read_presence_snapshot(
    config_manager: Any = None,
    max_age_sec: float = 3.5,
    snapshot_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    cfg = presence_config(config_manager)
    path = snapshot_path or default_snapshot_path(cfg['port'], cfg['snapshot_file'])
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
    except Exception:
        return None
    ts = float(data.get('updated_at') or 0.0)
    age = max(0.0, time.time() - ts) if ts > 0 else 999999.0
    data['age_sec'] = round(age, 3)
    data['stale'] = age > float(max_age_sec)
    return data


# =============================================================================================
# 4. 串口打开封装（256000 波特率精确支持，绝不错误回退 115200）
# =============================================================================================

class _PosixTermiosSerial:
    """Linux 原生 termios 兜底封装：有 B256000 用 B256000，否则用 termios2 BOTHER（树莓派 Linux 原生支持）。"""

    def __init__(self, port: str, baudrate: int = BAUD_RATE):
        import termios
        self._termios = termios
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = 0
            attrs[1] = 0
            attrs[3] = 0
            baud_const = getattr(termios, f'B{int(baudrate)}', None)
            if baud_const is not None:
                attrs[2] = baud_const | termios.CS8 | termios.CLOCAL | termios.CREAD
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            if baud_const is None:
                if os.name != 'posix':
                    raise RuntimeError(f'系统不支持 {int(baudrate)} 波特率')
                buf = bytearray(struct.calcsize(_TERMIOS2_FMT))
                import fcntl
                fcntl.ioctl(self.fd, _TCGETS2, buf, True)
                vals = list(struct.unpack(_TERMIOS2_FMT, bytes(buf)))
                vals[0] = 0
                vals[1] = 0
                vals[2] = (vals[2] & ~_CBAUD & ~0x30 & ~0x100) | _BOTHER | termios.CS8 | termios.CLOCAL | termios.CREAD
                vals[3] = 0
                vals[-2] = int(baudrate)
                vals[-1] = int(baudrate)
                fcntl.ioctl(self.fd, _TCSETS2, struct.pack(_TERMIOS2_FMT, *vals))
            # Linux 独占串口：其他进程随后 open 将得到 EBUSY，防止数据帧被瓜分
            try:
                import fcntl
                fcntl.ioctl(self.fd, _TIOCEXCL)
            except Exception:
                pass
            termios.tcflush(self.fd, termios.TCIOFLUSH)
        except Exception:
            try:
                os.close(self.fd)
            except Exception:
                pass
            raise

    def write(self, data: bytes) -> None:
        view = memoryview(bytes(data))
        deadline = time.monotonic() + 1.0
        while view:
            try:
                n = os.write(self.fd, view)
                view = view[n:]
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError('串口写入超时')
                time.sleep(0.01)

    def read_available(self, timeout: float = 0.2, max_bytes: int = 1024) -> bytes:
        out = bytearray()
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0 and out:
                break
            rlist, _, _ = select.select([self.fd], [], [], max(0.0, remain) if remain > 0 else 0.0)
            if not rlist:
                break
            try:
                chunk = os.read(self.fd, max(64, min(int(max_bytes) - len(out), 4096)))
            except BlockingIOError:
                chunk = b''
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    chunk = b''
                else:
                    raise
            if not chunk:
                break
            out.extend(chunk)
            if len(out) >= max_bytes:
                break
        return bytes(out)

    def reset_input_buffer(self) -> None:
        try:
            self._termios.tcflush(self.fd, self._termios.TCIFLUSH)
        except Exception:
            pass

    def close(self) -> None:
        try:
            os.close(self.fd)
        except Exception:
            pass


class _PySerialWrap:
    """统一 pyserial 接口到 write / read_available(timeout, max_bytes) / reset_input_buffer / close。"""

    def __init__(self, port: str, baudrate: int = BAUD_RATE):
        import serial
        self._ser = serial.Serial(
            port=port, baudrate=int(baudrate), bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE,
            timeout=0, write_timeout=1.0,
        )
        # 非标准波特率时 pyserial 可能静默改值？检查并校验
        if abs(float(self._ser.baudrate) - float(baudrate)) > 1:
            self._ser.close()
            raise RuntimeError(f'pyserial 实际波特率 {self._ser.baudrate} 与期望 {baudrate} 不一致')
        try:
            import fcntl
            fcntl.ioctl(self._ser.fileno(), _TIOCEXCL)
        except Exception:
            pass
        self._ser.reset_input_buffer()

    def write(self, data: bytes) -> None:
        self._ser.write(bytes(data))

    def read_available(self, timeout: float = 0.2, max_bytes: int = 1024) -> bytes:
        out = bytearray()
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                waiting = int(self._ser.in_waiting or 0)
            except Exception:
                waiting = 0
            if waiting > 0:
                out.extend(self._ser.read(min(waiting, max(1, int(max_bytes) - len(out)))))
                if len(out) >= int(max_bytes):
                    break
                continue
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            time.sleep(min(0.02, remain))
        return bytes(out)

    def reset_input_buffer(self) -> None:
        try:
            self._ser.reset_input_buffer()
        except Exception:
            pass

    def close(self) -> None:
        try:
            self._ser.close()
        except Exception:
            pass


def open_ld2410_serial(port: str, baudrate: int = BAUD_RATE, serial_factory: Optional[Callable[[str, int], Any]] = None) -> Any:
    """默认串口工厂：优先 pyserial（已在树莓派实测支持 256000 非标准波特率），其次原生 termios2。"""
    if serial_factory is not None:
        return serial_factory(port, int(baudrate))
    try:
        return _PySerialWrap(port, int(baudrate))
    except ImportError:
        return _PosixTermiosSerial(port, int(baudrate))


# =============================================================================================
# 5. 协议级握手（只读版本，不写任何雷达参数）
# =============================================================================================

def perform_ld2410_handshake(
    io: Any,
    timeout_sec: float = 1.6,
    parser: Optional[LD2410StreamParser] = None,
) -> Dict[str, Any]:
    """在已打开的串口连接上执行「开启配置 → 读固件版本 → 结束配置」，返回纯握手结果字典。

    可传入外部共享 ``parser``（如 ``PresenceMonitor`` 常驻解析器），握手期间收到的周期上报帧和
    半包字节会完整保留在 ``parser`` 中，绝不会因进入/退出配置态而丢失流同步。
    """
    if parser is None:
        parser = LD2410StreamParser()
    deadline = time.monotonic() + max(0.3, float(timeout_sec))

    def _collect_until(pred: Callable[[Dict[str, Any]], bool], end_ts: float) -> Optional[Dict[str, Any]]:
        while time.monotonic() < end_ts:
            remain = max(0.01, min(0.1, end_ts - time.monotonic()))
            try:
                chunk = io.read_available(remain, 1024)
            except Exception as exc:
                raise RuntimeError(f'串口读取异常：{exc}')
            events = parser.feed(chunk)
            matched: Optional[Dict[str, Any]] = None
            for ev in events:
                # 处理该批次全部事件（保留报告帧解析，不在命中 ACK 时丢弃同批次后续事件）
                if pred(ev) and matched is None:
                    matched = ev
            if matched is not None:
                return matched
            if not chunk and time.monotonic() >= end_ts:
                break
        return None

    try:
        try:
            io.reset_input_buffer()
        except Exception:
            pass
        # 清掉串口输入缓冲区里残留的旧上报字节（parser 同步清空，避免历史半截包干扰本次握手）
        try:
            parser.feed(io.read_available(0.05, 2048))
            parser.reset()
        except Exception:
            pass

        io.write(ld2410_build_cmd(CMD_ENABLE_CONF, b'\x01\x00'))
        ack_open = _collect_until(
            lambda e: e.get('kind') == 'ack' and e.get('cmd') == (CMD_ENABLE_CONF & 0xFF),
            min(deadline, time.monotonic() + max(0.4, timeout_sec * 0.5)),
        )
        if not ack_open:
            return {'ok': False, 'supported': False, 'reason': 'enable_conf_timeout',
                    'detail': '未收到 LD2410「开启配置」应答（请确认接线 TX/RX 交叉、5V 供电正常且波特率为 256000）'}
        if int(ack_open.get('status', -1)) != 0:
            return {'ok': False, 'supported': False, 'reason': 'enable_conf_status',
                    'detail': f'LD2410 开启配置返回非零状态（0x{int(ack_open.get("status", 0)):04X}）'}

        io.write(ld2410_build_cmd(CMD_QUERY_VERSION))
        ack_ver = _collect_until(
            lambda e: e.get('kind') == 'ack' and e.get('cmd') == (CMD_QUERY_VERSION & 0xFF),
            deadline,
        )
        if not ack_ver or int(ack_ver.get('status', -1)) != 0:
            return {'ok': False, 'supported': False, 'reason': 'version_ack_invalid',
                    'detail': 'LD2410 开启配置有应答，但读固件版本失败（可能不是 LD2410B 或固件协议不兼容）'}
        ver_hex = ack_ver.get('version_hex') or ''
        ver_label = ack_ver.get('version_label') or ver_hex
        return {
            'ok': True, 'supported': True, 'reason': '',
            'version_hex': ver_hex, 'firmware': ver_label,
            'detail': f'HLK-LD2410B 协议握手成功（{ver_label}，256000 8N1）',
        }
    except Exception as exc:
        return {'ok': False, 'supported': False, 'reason': 'io_error', 'detail': f'串口握手异常：{exc}'}
    finally:
        # 无论成功失败都必须回到正常上报模式（避免模块停在配置态停止上报）
        try:
            io.write(ld2410_build_cmd(CMD_DISABLE_CONF))
        except Exception:
            pass


# =============================================================================================
# 6. 探测入口（供 Web 硬件面板、UI「重新检测」、启动门禁用；缓存 2~5 秒）
# =============================================================================================

_PROBE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_PROBE_CACHE_LOCK = threading.Lock()


def clear_presence_cache() -> None:
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()


def _presence_status_from_snapshot(snap: Dict[str, Any], port: str, source: str) -> Dict[str, Any]:
    online = bool(snap.get('online')) and not bool(snap.get('stale'))
    supported = bool(snap.get('supported')) and online
    present = bool(snap.get('present')) and online
    state = int(snap.get('target_state', 0)) if online else 0
    detail = str(snap.get('detail') or '')
    if snap.get('stale'):
        detail = '监测线程状态快照已过期（监测进程未运行或已退出，按离线处理）'
    elif not online and not detail:
        detail = '传感器离线（未收到周期数据帧或串口未连接）'
    return {
        'ok': supported, 'supported': supported, 'configured': True,
        'port': port, 'online': online, 'present': present,
        'raw_present': bool(snap.get('raw_present')) and online,
        'target_state': state,
        'distance_cm': int(snap.get('distance_cm') or 0) if online else 0,
        'distance_m': round((int(snap.get('distance_cm') or 0) / 100.0), 2) if (online and snap.get('distance_cm')) else None,
        'distance_gate': int(snap.get('distance_gate') or 0) if online else 0,
        'firmware': snap.get('firmware') or '',
        'last_frame_age_sec': snap.get('last_frame_age_sec'),
        'updated_at': snap.get('updated_at') or 0,
        'stale': bool(snap.get('stale')),
        'source': source,
        'detail': detail,
    }


def probe_presence(
    config_manager: Any = None,
    probe_handshake: bool = False,
    allow_busy_snapshot: bool = True,
    serial_factory: Optional[Callable[[str, int], Any]] = None,
) -> Dict[str, Any]:
    """人体存在传感器综合状态查询。

    - ``probe_handshake=False``（Web 面板默认）：只读 ``/dev/shm`` 快照与文件状态，**绝不打开串口**；
    - ``probe_handshake=True``（UI「重新检测」显式触发）：尝试非阻塞锁，拿到锁才做 ~1.6s 协议握手，
      拿不到锁说明 Qt 常驻监测已占用串口，直接采用监测快照（绝不双开抢帧）。
    """
    cfg = presence_config(config_manager)
    port = cfg['port']
    if not port:
        return {
            'ok': False, 'supported': False, 'configured': False, 'port': '',
            'online': False, 'present': False, 'raw_present': False, 'target_state': 0,
            'distance_cm': 0, 'distance_m': None, 'distance_gate': 0, 'firmware': '',
            'source': 'unconfigured',
            'detail': '未配置 LD2410B 串口（edge.ini [Presence] port=/dev/ttyUSB0，插上传感器并配置后生效）',
        }
    cache_key = f'{port}|{cfg["baudrate"]}|{probe_handshake}'
    ttl = 2.0 if not probe_handshake else 1.0
    with _PROBE_CACHE_LOCK:
        hit = _PROBE_CACHE.get(cache_key)
        if hit and (time.time() - hit[0]) < ttl and serial_factory is None:
            return dict(hit[1])

    vport = validate_presence_port(port, config_manager=config_manager, check_open_fds=False)
    snap = read_presence_snapshot(config_manager, max_age_sec=max(3.5, cfg['offline_sec'] + 0.5))
    snap_fresh = bool(snap and not snap.get('stale'))
    if snap_fresh and allow_busy_snapshot:
        result = _presence_status_from_snapshot(snap, port, 'resident_snapshot')
        result['node_exists'] = vport.get('node_exists')
        if not snap.get('online') and snap.get('detail'):
            result['detail'] = str(snap['detail'])
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE[cache_key] = (time.time(), result)
        return result

    if not probe_handshake:
        node_exists = vport.get('node_exists')
        if not vport['valid']:
            detail = vport['detail']
            if vport['reason'] == 'node_missing':
                detail += '（默认浅待机不受影响）'
        else:
            detail = f'串口节点 {port} 存在，但常驻监测线程未运行或未上报（尚未握手确认硬件型号，不将端口存在视为支持）'
        result = {
            'ok': False, 'supported': False, 'configured': True, 'port': port,
            'node_exists': node_exists, 'online': False, 'present': False, 'raw_present': False,
            'target_state': 0, 'distance_cm': 0, 'distance_m': None, 'distance_gate': 0,
            'firmware': '', 'source': 'node_only',
            'detail': detail,
        }
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE[cache_key] = (time.time(), result)
        return result

    # probe_handshake=True：先拿跨进程锁，拿不到绝不碰串口
    lock = SerialFileLock(port)
    if not lock.acquire():
        if snap_fresh:
            result = _presence_status_from_snapshot(snap, port, 'locked_by_monitor')
            result['detail'] = '串口正由终端常驻监测线程独占使用（以下为其实时监测结果）：' + str(result['detail'])
        else:
            pids = _other_process_port_pids(port)
            result = {
                'ok': False, 'supported': False, 'configured': True, 'port': port,
                'node_exists': vport.get('node_exists'), 'online': False, 'present': False,
                'busy': True, 'other_pids': pids, 'target_state': 0, 'distance_cm': 0,
                'distance_m': None, 'distance_gate': 0, 'firmware': '',
                'source': 'port_locked',
                'detail': '串口正被其他进程占用（可能已有常驻监测或第三方程序打开），已拒绝抢占以免破坏双方通信',
            }
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE[cache_key] = (time.time(), result)
        return result

    io: Any = None
    try:
        pids = _other_process_port_pids(port)
        if pids:
            return {
                'ok': False, 'supported': False, 'configured': True, 'port': port,
                'busy': True, 'other_pids': pids, 'online': False, 'present': False,
                'target_state': 0, 'distance_cm': 0, 'distance_m': None, 'distance_gate': 0,
                'firmware': '', 'source': 'external_process_open',
                'detail': f'检测到其他进程（PID {pids[:3]}）已打开串口 {port}，为防止抢占业务外设已拒绝连接',
            }
        try:
            io = open_ld2410_serial(port, cfg['baudrate'], serial_factory=serial_factory)
        except OSError as exc:
            code = exc.errno
            reason = 'port_busy' if code == errno.EBUSY else ('permission_denied' if code in (errno.EACCES, errno.EPERM) else 'open_failed')
            hint = '串口被其他进程独占打开' if reason == 'port_busy' else (
                '串口无读写权限（请确认用户已加入 dialout 组并重新登录）' if reason == 'permission_denied' else f'打开串口失败：{exc}'
            )
            return {
                'ok': False, 'supported': False, 'configured': True, 'port': port,
                'busy': reason == 'port_busy', 'online': False, 'present': False,
                'target_state': 0, 'distance_cm': 0, 'distance_m': None, 'distance_gate': 0,
                'firmware': '', 'source': reason, 'detail': hint,
            }
        except Exception as exc:
            return {
                'ok': False, 'supported': False, 'configured': True, 'port': port,
                'online': False, 'present': False, 'target_state': 0, 'distance_cm': 0,
                'distance_m': None, 'distance_gate': 0, 'firmware': '',
                'source': 'open_failed', 'detail': f'打开串口失败：{exc}',
            }

        p2 = LD2410StreamParser()
        hs = perform_ld2410_handshake(io, timeout_sec=1.6, parser=p2)
        # 握手成功后顺手再看 0.5s 是否有周期帧，确认处于上报态
        extra_reports: List[Dict[str, Any]] = []
        if hs['ok']:
            sub_end = time.monotonic() + 0.5
            while time.monotonic() < sub_end and not extra_reports:
                try:
                    chunk = io.read_available(min(0.1, max(0.01, sub_end - time.monotonic())), 1024)
                except Exception:
                    break
                extra_reports.extend(e for e in p2.feed(chunk) if e.get('kind') == 'report')
        res: Dict[str, Any] = {
            'ok': bool(hs['ok']), 'supported': bool(hs['supported']),
            'configured': True, 'port': port, 'node_exists': vport.get('node_exists'),
            'online': bool(hs['ok']), 'present': False, 'raw_present': False,
            'target_state': 0, 'distance_cm': 0, 'distance_m': None, 'distance_gate': 0,
            'firmware': hs.get('firmware') or '', 'version_hex': hs.get('version_hex') or '',
            'source': 'handshake', 'reason': hs.get('reason') or '', 'detail': hs.get('detail') or '',
        }
        if extra_reports and extra_reports[-1].get('valid_target'):
            last = extra_reports[-1]
            res['present'] = bool(last['present_raw'])
            res['raw_present'] = bool(last['present_raw'])
            res['target_state'] = int(last['target_state'])
            res['distance_cm'] = int(last['distance_cm'])
            res['distance_m'] = round(last['distance_cm'] / 100.0, 2) if last['distance_cm'] else None
            res['distance_gate'] = int(last['distance_gate'])
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE[cache_key] = (time.time(), res)
        return res
    finally:
        if io is not None:
            try:
                io.close()
            except Exception:
                pass
        lock.release()


# =============================================================================================
# 7. 常驻监测线程（仅 Qt 终端主进程启动；独占串口 + 心跳断线判定 + 状态快照共享）
# =============================================================================================

class PresenceMonitor:
    """后台线程持续读取 LD2410B 数据帧，输出平滑后的 ``present`` 供待机唤醒/占用判断。

    使用方式（Qt 主进程）：
        mon = PresenceMonitor(config_manager=self.config, on_offline=self._on_presence_offline)
        mon.start()   # 即使未配置 port 也只空转低频轮询配置，不开串口；配置后动态生效
        ...
        mon.stop()    # closeEvent / aboutToQuit 中调用，幂等

    也可每轮检测 ``port`` 是否修改：若运行中修改了 ``[Presence] port``，自动关闭旧串口并重连新串口。
    """

    def __init__(
        self,
        config_manager: Any = None,
        serial_factory: Optional[Callable[[str, int], Any]] = None,
        on_offline: Optional[Callable[[str], None]] = None,
        snapshot_interval_sec: float = 0.5,
    ) -> None:
        self.config = config_manager
        self.serial_factory = serial_factory
        self.on_offline = on_offline
        self.snapshot_interval_sec = max(0.2, float(snapshot_interval_sec))

        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started = False

        # 对外状态（snapshot() 读）
        self._state: Dict[str, Any] = {
            'configured': False, 'supported': False, 'online': False, 'present': False,
            'raw_present': False, 'target_state': 0, 'distance_cm': 0, 'distance_gate': 0,
            'moving': False, 'stationary': False, 'firmware': '', 'port': '',
            'detail': '尚未启动', 'last_frame_age_sec': None, 'reason': '',
        }

        self._io: Any = None
        self._file_lock: Optional[SerialFileLock] = None
        self._active_port = ''
        self._last_frame_mono = 0.0
        self._last_present_mono = 0.0
        self._last_snap_write = 0.0
        self._was_offline_signalled = False

    # ---- 生命周期 ---------------------------------------------------------------------------

    def start(self) -> bool:
        with self._lock:
            if self._started:
                return True
            self._stop_evt.clear()
            t = threading.Thread(target=self._run_loop, name='caos-ld2410-monitor', daemon=True)
            self._thread = t
            self._started = True
            t.start()
            return True

    def stop(self, timeout: float = 3.0) -> None:
        with self._lock:
            self._stop_evt.set()
            t = self._thread
        self._close_serial()
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=max(0.1, float(timeout)))
        with self._lock:
            self._started = False
            self._thread = None

    def _close_serial(self) -> None:
        io = self._io
        self._io = None
        if io is not None:
            # 退出前尽力回结束配置（避免若正在配置态）
            try:
                io.write(ld2410_build_cmd(CMD_DISABLE_CONF))
            except Exception:
                pass
            try:
                io.close()
            except Exception:
                pass
        fl = self._file_lock
        self._file_lock = None
        if fl is not None:
            try:
                fl.release()
            except Exception:
                pass

    # ---- 查询接口（线程安全，毫秒级内存读取） --------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            st = dict(self._state)
        age = None
        if self._last_frame_mono > 0:
            age = round(max(0.0, time.monotonic() - self._last_frame_mono), 3)
        st['last_frame_age_sec'] = age
        st['last_frame_age_ms'] = int(round(age * 1000)) if age is not None else None
        return st

    def hardware_ready(self) -> bool:
        """是否已通过协议握手且当前在线（决定深待机 ``standby`` 能否启用）。"""
        with self._lock:
            return bool(self._state.get('supported')) and bool(self._state.get('online')) and bool(self._state.get('configured'))

    def is_present(self) -> bool:
        with self._lock:
            if not self._state.get('online') or not self._state.get('supported'):
                return False
            return bool(self._state.get('present'))

    # ---- 后台主循环 ---------------------------------------------------------------------------

    def _set_state(self, **kw) -> bool:
        """更新内部状态；返回 online 或 present 或 supported 是否发生跳变。"""
        with self._lock:
            changed = False
            for k in ('online', 'present', 'supported'):
                if k in kw and bool(self._state.get(k)) != bool(kw[k]):
                    changed = True
            self._state.update(kw)
            return changed

    def _publish_snapshot(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_snap_write) < self.snapshot_interval_sec:
            return
        self._last_snap_write = now
        cfg = presence_config(self.config)
        if not cfg['port']:
            return
        st = self.snapshot()
        st['updated_at'] = time.time()
        st['owner_pid'] = os.getpid()
        path = default_snapshot_path(cfg['port'], cfg['snapshot_file'])
        write_presence_snapshot(path, st)

    def _handle_offline_transition(self, reason: str) -> None:
        # 先发一次掉线回调，再发布 online=False：保证任何观察到 hardware_ready()==False 的调用方
        # 都能看到回调已发出，杜绝「状态先翻 False、回调后执行」导致的跨线程可见性竞态。
        if not self._was_offline_signalled:
            self._was_offline_signalled = True
            cb = self.on_offline
            if cb is not None:
                try:
                    cb(reason)
                except Exception:
                    pass
        self._set_state(online=False, present=False, raw_present=False, reason=reason, detail=reason)
        self._last_present_mono = 0.0
        self._publish_snapshot(force=True)

    def _try_connect_once(self) -> bool:
        cfg = presence_config(self.config)
        port = cfg['port']
        vport = validate_presence_port(port, config_manager=self.config, check_open_fds=True)
        if not vport['valid']:
            self._set_state(configured=True, port=port, supported=False, online=False, present=False,
                            detail=vport['detail'], reason=vport['reason'])
            self._publish_snapshot(force=True)
            return False
        if vport.get('other_pids'):
            self._set_state(configured=True, port=port, supported=False, online=False, present=False,
                            detail=f'串口 {port} 正被其他进程 PID {vport["other_pids"][:3]} 占用，已拒绝抢占（请修改 [Presence] port）',
                            reason='other_process_open')
            self._publish_snapshot(force=True)
            return False

        fl = SerialFileLock(port)
        if not fl.acquire():
            self._set_state(configured=True, port=port, supported=False, online=False, present=False,
                            detail=f'串口 {port} 的监测锁已被占用，本监测线程不重复打开串口', reason='lock_held')
            self._publish_snapshot(force=True)
            return False
        self._file_lock = fl

        try:
            io = open_ld2410_serial(port, cfg['baudrate'], serial_factory=self.serial_factory)
        except Exception as exc:
            self._close_serial()
            self._set_state(configured=True, port=port, supported=False, online=False, present=False,
                            detail=f'打开串口 {port} 失败：{exc}', reason='open_failed')
            self._publish_snapshot(force=True)
            return False

        self._io = io
        self._active_port = port
        self._set_state(configured=True, port=port, detail=f'正在 {port}（{cfg["baudrate"]}）执行 LD2410B 协议握手…', reason='handshaking')
        self._publish_snapshot(force=True)

        # perform_ld2410_handshake 内部会读写 io；结束后立即读取一波后续上报确认周期帧在流
        parser = getattr(self, '_parser', None) or LD2410StreamParser()
        self._parser = parser
        hs = perform_ld2410_handshake(io, timeout_sec=1.8, parser=parser)
        if not hs['ok']:
            self._close_serial()
            self._set_state(configured=True, port=port, supported=False, online=False, present=False,
                            firmware='', detail=hs['detail'], reason=hs.get('reason') or 'handshake_failed')
            self._publish_snapshot(force=True)
            return False

        now = time.monotonic()
        # 握手期间若收到过上报帧会存在 handshake_parser 之外，因此给一个 1.5s 的初始宽限期等首帧到达
        self._last_frame_mono = now
        self._was_offline_signalled = False
        changed = self._set_state(
            configured=True, supported=True, online=True, port=port,
            firmware=hs.get('firmware') or '', detail=f'LD2410B 在线（{port}，{hs.get("firmware") or ""}）',
            reason='',
        )
        self._publish_snapshot(force=changed)
        return True

    def _run_loop(self) -> None:
        parser = getattr(self, '_parser', None) or LD2410StreamParser()
        self._parser = parser
        next_attempt = 0.0
        while not self._stop_evt.is_set():
            cfg = presence_config(self.config)
            port = cfg['port']
            if not port:
                if self._io is not None:
                    self._close_serial()
                self._set_state(configured=False, port='', supported=False, online=False,
                                present=False, raw_present=False, target_state=0, distance_cm=0,
                                detail='未配置人体传感器串口（深待机选项保持关闭）', reason='not_configured')
                self._stop_evt.wait(1.0)
                continue

            # 运行中配置端口变更 → 关闭旧连接重连
            if self._io is not None and self._active_port and _normalize_port(self._active_port) != _normalize_port(port):
                self._close_serial()
                self._set_state(configured=True, port=port, online=False, supported=False, present=False,
                                detail=f'串口配置变更为 {port}，正在重新连接…', reason='port_changed')

            now = time.monotonic()
            if self._io is None:
                if now >= next_attempt:
                    parser.reset()
                    ok = self._try_connect_once()
                    next_attempt = time.monotonic() + (cfg['reconnect_sec'] if not ok else cfg['offline_sec'])
                    parser = self._parser
                else:
                    self._stop_evt.wait(min(0.5, max(0.05, next_attempt - now)))
                    continue

            io = self._io
            if io is None:
                continue
            try:
                chunk = io.read_available(0.2, 1024)
            except Exception as exc:
                self._close_serial()
                self._set_state(supported=False)
                self._handle_offline_transition(f'串口读取异常，已断开连接：{exc}')
                next_attempt = time.monotonic() + cfg['reconnect_sec']
                self._stop_evt.wait(min(0.2, cfg['reconnect_sec']))
                continue

            now = time.monotonic()
            events = parser.feed(chunk)
            got_valid_report = False
            last_rep: Optional[Dict[str, Any]] = None
            for ev in events:
                if ev.get('kind') == 'report' and ev.get('valid_target'):
                    got_valid_report = True
                    last_rep = ev

            if got_valid_report and last_rep is not None:
                self._last_frame_mono = now
                self._was_offline_signalled = False
                state = int(last_rep['target_state'])
                raw_p = bool(last_rep['present_raw'])
                dist_cm = int(last_rep['distance_cm'])
                # 距离门过滤：若配置了 wake_max_gate 且距离超出门限则不算本区域人体
                within_gate = True
                if cfg['wake_max_gate'] < 8 and dist_cm > 0:
                    within_gate = dist_cm <= cfg['wake_max_gate'] * 75
                effective_raw = bool(raw_p and within_gate)
                if effective_raw:
                    self._last_present_mono = now
                smooth_present = bool(effective_raw or (now - self._last_present_mono) < cfg['hold_sec'])
                online_now = (now - self._last_frame_mono) <= cfg['offline_sec']
                changed = self._set_state(
                    online=True, supported=True, present=smooth_present, raw_present=raw_p,
                    target_state=state, distance_cm=dist_cm, distance_gate=int(last_rep['distance_gate']),
                    moving=bool(last_rep['moving']), stationary=bool(last_rep['stationary']),
                    detail=f'LD2410B 在线（{"有人" if smooth_present else "无人"}）', reason='',
                )
                self._publish_snapshot(force=changed or smooth_present)
            else:
                # 无新上报帧：心跳超时判离线；未离线时也要按时钟时间让 presence hold 窗口到期自动回落
                age = now - self._last_frame_mono if self._last_frame_mono > 0 else 999.0
                if age > cfg['offline_sec'] and self._state.get('online'):
                    self._close_serial()
                    self._handle_offline_transition(f'超过 {cfg["offline_sec"]:.1f} 秒未收到 LD2410 合法数据帧，判定传感器掉线/断电')
                    next_attempt = time.monotonic() + cfg['reconnect_sec']
                else:
                    with self._lock:
                        hold_expired = bool(self._state.get('present')) and (now - self._last_present_mono) >= cfg['hold_sec']
                    if hold_expired:
                        self._set_state(present=False, detail='LD2410B 在线（无人）')
                        self._publish_snapshot(force=True)
                    else:
                        self._publish_snapshot(force=False)


__all__ = [
    'BAUD_RATE', 'CMD_ENABLE_CONF', 'CMD_DISABLE_CONF', 'CMD_QUERY_VERSION', 'CMD_QUERY_PARAMS',
    'CMD_HEADER', 'CMD_TAIL', 'DATA_HEADER', 'DATA_TAIL',
    'ld2410_build_cmd', 'ld2410_encode_report', 'LD2410StreamParser',
    'presence_config', 'validate_presence_port',
    'SerialFileLock', 'default_snapshot_path', 'write_presence_snapshot', 'read_presence_snapshot',
    'open_ld2410_serial', 'perform_ld2410_handshake',
    'probe_presence', 'clear_presence_cache', 'PresenceMonitor',
]
