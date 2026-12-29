"""可插拔 NFC 读卡器探测与读卡（不绑死某一款模组，缺库/无硬件时优雅降级）。

支持三类主流接入方式：
1. **免驱 USB HID 键盘模拟读卡器**（即插即用、无需任何驱动或 Python 库）：硬件在系统中表现为键盘，
   刷卡后向当前焦点输入框键入十六进制卡号并回车。本模块通过 ``hid_supported=True`` 声明该通用能力，
   由 Web/终端输入框直接捕获（服务端无需也无法枚举这类纯键盘设备对应的「读卡器句柄」）。
2. **USB PC/SC 读卡器**（如 ACR122U / ACR1252 / 常见 CCID 读写器）：通过 ``pyscard`` 发送标准
   PC/SC Get Data APDU ``FF CA 00 00 00`` 获取卡 UID，并读取 ATR 辅助识别卡型。``pyscard`` 为可选
   依赖，仅在函数内部惰性导入，未安装时返回结构化 ``error_code='no_pyscard'``，绝不抛异常。
3. **PN532 串口 / UART 模块**（接树莓派 GPIO ``/dev/ttyAMA0`` 或 USB 转 TTL）：标准 PN532 串口帧协议。
   Linux 下直接用标准库 ``os`` + ``termios`` + ``select`` 驱动（**零第三方 pip 依赖**）；非 Linux
   （如 Windows USB 转串口）在已安装 ``pyserial`` 时使用 ``serial.Serial``。为避免误打开树莓派上的
   GPS / 485 仪表等其它串口，``auto`` 模式只会在配置 ``[NFC] uart_port`` 显式指定串口时才尝试串口。
"""

from __future__ import annotations

import glob
import os
import platform
import re
import select
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

PCSC_UID_APDU = [0xFF, 0xCA, 0x00, 0x00, 0x00]
_PN532_WAKE = b'\x55\x55' + b'\x00' * 14
_PN532_ACK = b'\x00\x00\xff\x00\xff\x00'

_NFC_CACHE: Dict[str, Any] = {'ts': 0.0, 'value': None}
# 读卡互斥：PC/SC 会话与 PN532 串口帧不能被两个并发读卡请求拆开争抢
# （录入弹窗自动读卡、API /nfc/read、后台轮询可能同时触发）。
_READ_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 纯协议函数（无 IO，便于单测验证字节级正确性）
# ---------------------------------------------------------------------------

def pn532_build_frame(cmd_and_params: Sequence[int]) -> bytes:
    """构造主机发往 PN532 的标准帧：``00 00 FF LEN LCS D4 CMD... DCS 00``。"""
    data = bytes(int(x) & 0xFF for x in (cmd_and_params or ()))
    body = bytes([0xD4]) + data  # TFI=0xD4（主机->PN532）+ CMD + 参数
    ln = len(body)
    lcs = (0x100 - ln) & 0xFF
    dcs = (0x100 - (sum(body) & 0xFF)) & 0xFF
    return bytes([0x00, 0x00, 0xFF, ln, lcs]) + body + bytes([dcs, 0x00])


def pn532_parse_inlist_response(buf: bytes) -> Optional[Dict[str, Any]]:
    """从接收缓冲区解析 ``InListPassiveTarget``（``D5 4B``）响应帧。

    返回：
    - ``None``：缓冲区中尚无完整合法帧（调用方可继续读串口）；
    - ``{'card_found': False}``：收到完整合法响应但当前无卡（``NbTg == 0``）；
    - ``{'card_found': True, 'uid': ..., 'atqa': ..., 'sak': ..., 'uid_len': ...}``：读到卡片。
    严格校验帧长度、``LCS`` 与 ``DCS``（TFI..DCS 和模 256 为 0），防止串口干扰字节误判为卡号。
    """
    data = bytes(buf or b'')
    pos = 0
    n = len(data)
    while pos + 6 <= n:
        idx = data.find(b'\x00\x00\xff', pos)
        if idx < 0 or idx + 6 > n:
            return None
        ln = data[idx + 3]
        lcs = data[idx + 4]
        # ACK 帧固定为 00 00 FF 00 FF 00
        if ln == 0 and lcs == 0xFF:
            if data[idx + 5] != 0x00:
                return None
            pos = idx + 6
            continue
        if ((ln + lcs) & 0xFF) != 0 or ln < 3:
            pos = idx + 1
            continue
        end = idx + 7 + ln  # 帧总长 = 7 + LEN（含 00 后导字节）
        if end > n:
            return None
        body = data[idx + 5: idx + 5 + ln]  # TFI .. 最后一个数据字节（含 CMD）
        dcs = data[idx + 5 + ln]
        if data[idx + 6 + ln] != 0x00:
            pos = idx + 1
            continue
        if ((sum(body) + dcs) & 0xFF) != 0:
            pos = idx + 1
            continue
        tfi, cmd = body[0], body[1]
        if tfi != 0xD5 or cmd != 0x4B:
            pos = end
            continue
        payload = body[2:]  # NbTg 起始
        if not payload:
            pos = end
            continue
        nbtg = int(payload[0])
        if nbtg < 1:
            return {'card_found': False}
        # 单目标布局：NbTg(1) Tg(1) ATQA(2) SAK(1) NFCID1Len(1) UID(N)
        if len(payload) < 6:
            return None
        atqa = bytes(payload[2:4])
        sak = int(payload[4])
        uid_len = int(payload[5])
        if uid_len not in (4, 5, 6, 7, 8, 10) or len(payload) < 6 + uid_len:
            return None
        uid = bytes(payload[6: 6 + uid_len])
        if not any(uid):
            return None
        return {
            'card_found': True, 'uid': uid.hex().upper(), 'atqa': atqa.hex().upper(),
            'sak': sak, 'uid_len': uid_len, 'target': int(payload[1]),
        }
    return None


def card_kind_from_sak(sak: Optional[int]) -> str:
    if sak is None:
        return 'iso14443a'
    s = int(sak) & 0xFF
    if s & 0x08:
        return 'mifare_classic'
    if s in (0x00, 0x01):
        return 'ultralight_ntag'
    if s & 0x20:
        return 'desfire_iso_dep'
    return 'iso14443a'


def card_kind_from_atr(atr_hex: str) -> str:
    # PC/SC Part 3 接触式/非接触式卡 ATR 历史字节提示有限，保守返回通用标签
    s = str(atr_hex or '').upper()
    if not s:
        return 'iso14443'
    if 'A000000306' in s or '627376' in s:  # 部分 MIFARE / DESFire RID 特征
        return 'iso14443_card'
    return 'iso14443_card'


def mask_uid(uid_hex: str) -> str:
    u = str(uid_hex or '').strip().upper()
    return '****' + u[-4:] if len(u) >= 4 else '****'


# ---------------------------------------------------------------------------
# 配置读取与探测
# ---------------------------------------------------------------------------

def nfc_config(config_manager: Any = None) -> Dict[str, Any]:
    sec: Dict[str, Any] = {}
    if config_manager is not None:
        try:
            if hasattr(config_manager, 'get_section'):
                sec = dict(config_manager.get_section('NFC') or {})
            elif hasattr(config_manager, 'get'):
                for k in ('backend', 'uart_port', 'baudrate', 'reader_name'):
                    v = config_manager.get('NFC', k, '')
                    if v != '':
                        sec[k] = v
        except Exception:
            sec = {}
    low = {str(k).lower(): v for k, v in sec.items()}
    try:
        baud = int(low.get('baudrate') or os.environ.get('CAOS_NFC_BAUD', '115200'))
    except Exception:
        baud = 115200
    port = str(low.get('uart_port') or os.environ.get('CAOS_NFC_UART_PORT', '') or '').strip()
    backend = str(low.get('backend') or os.environ.get('CAOS_NFC_BACKEND', 'auto') or 'auto').strip().lower()
    if backend not in ('auto', 'pcsc', 'pn532_uart'):
        backend = 'auto'
    return {
        'backend': backend, 'uart_port': port, 'baudrate': baud,
        'reader_name': str(low.get('reader_name') or '').strip(),
    }


# ---------------------------------------------------------------------------
# PN532 串口冲突与外部进程占用防抢占预检（与 presence.py 对齐）
# ---------------------------------------------------------------------------

def _norm_serial_key(port: str) -> str:
    raw = str(port or '').strip()
    if not raw:
        return ''
    try:
        norm = os.path.normpath(os.path.realpath(raw))
    except Exception:
        norm = os.path.normpath(raw)
    return norm.upper() if os.name == 'nt' else norm


def _ini_section_dict(config_manager: Any, section: str, keys: Sequence[str] = ()) -> Dict[str, Any]:
    if config_manager is None:
        return {}
    try:
        if hasattr(config_manager, 'get_section'):
            return {str(k).lower(): v for k, v in dict(config_manager.get_section(section) or {}).items()}
    except Exception:
        return {}
    out: Dict[str, Any] = {}
    for k in keys:
        try:
            if hasattr(config_manager, 'get'):
                v = config_manager.get(section, k, '')
                if v not in (None, ''):
                    out[k.lower()] = v
        except Exception:
            continue
    return out


def nfc_other_serial_ports(config_manager: Any = None) -> List[Tuple[str, str, str]]:
    """收集 ini 中**其他子系统**配置的串口，返回 ``(来源标签, realpath归一, 原始normpath归一)`` 列表。"""
    out: List[Tuple[str, str, str]] = []
    specs = (
        ('Presence', ('port', 'serial_port')),
        ('Fingerprint', ('port', 'serial_port')),
        ('X2000', ('port', 'serial_port')),
        ('Hardware', ('presence_port', 'fingerprint_port', 'fingerprint_uart_port',
                      'x2000_port', 'door_uart_port', 'gps_port', 'rs485_port')),
    )
    for section, keys in specs:
        sec = _ini_section_dict(config_manager, section, keys)
        for k in keys:
            val = str(sec.get(k) or '').strip()
            if val:
                out.append((f'[{section}] {k}', _norm_serial_key(val), os.path.normpath(val)))
    # 兜底扫描 Hardware / Serial / Peripherals 下所有指向 /dev/tty* 的键，但跳过任何 NFC 自身的键
    for section in ('Hardware', 'Serial', 'Peripherals'):
        sec = _ini_section_dict(config_manager, section)
        for k, v in sec.items():
            kl = str(k).lower()
            sval = str(v or '').strip()
            if not sval or 'nfc' in kl:
                continue
            if (sval.startswith('/dev/') and ('tty' in sval or 'serial' in sval)) or re.fullmatch(r'(?i)COM\d{1,3}', sval):
                out.append((f'[{section}] {k}', _norm_serial_key(sval), os.path.normpath(sval)))
    return out


def other_process_serial_pids(port: str, proc_root: str = '/proc') -> List[int]:
    """Linux：列出当前**打开了目标串口 fd 的其他进程** PID（忽略本进程自身与不可读 proc 项）。"""
    pids: List[int] = []
    if not (sys.platform.startswith('linux') or proc_root != '/proc'):
        return pids
    if not os.path.isdir(proc_root):
        return pids
    target_real = os.path.realpath(port)
    self_pid = os.getpid()
    try:
        entries = os.listdir(proc_root)
    except Exception:
        return pids
    for name in entries:
        if not str(name).isdigit():
            continue
        pid = int(name)
        if pid == self_pid:
            continue
        fd_dir = os.path.join(proc_root, str(pid), 'fd')
        try:
            fds = os.listdir(fd_dir)
        except Exception:
            continue  # root 或其他用户进程 fd 目录权限不可读时跳过，不误判 fail-closed
        for fd in fds:
            try:
                link = os.readlink(os.path.join(fd_dir, fd))
            except Exception:
                continue
            try:
                if os.path.realpath(link) == target_real and pid not in pids:
                    pids.append(pid)
                    break
            except Exception:
                continue
    return sorted(pids)


def validate_nfc_serial_port(
    port: str,
    config_manager: Any = None,
    *,
    check_open_fds: bool = True,
    proc_root: str = '/proc',
) -> Dict[str, Any]:
    """PN532 串口打开前的统一安全预检（不打开串口设备本身）。

    依次检查：1) 路径合法性（禁止空格/控制字符/`..` 路径段）；
    2) 与 ini 中雷达/指纹等其他外设串口配置冲突；
    3) Linux `/proc/<pid>/fd` 外部进程占用（拦截抢占智行领航、第三方服务或其他终端打开的串口）。
    """
    raw_in = str(port or '')
    raw = raw_in.strip()
    base = {'ok': True, 'error_code': '', 'error': '', 'other_pids': [], 'conflict_with': ''}
    if not raw:
        return dict(base, ok=False, error_code='no_port',
                    error='未配置 PN532 串口（请在 [NFC] 段设置 uart_port，如 /dev/ttyUSB0 或 /dev/serial/by-id/...）')
    # 在 strip 之前检查控制字符与首尾空白，拒绝带换行/制表符的路径被静默清洗成合法串口名
    if (len(raw_in) > 128 or raw_in != raw
            or any(ch in raw_in for ch in ('\x00', '\n', '\r', ' ', '\t'))):
        return dict(base, ok=False, error_code='invalid_port_path',
                    error=f'串口路径格式非法（含空格、换行等控制字符、首尾空白或超长）：{raw_in[:40]!r}')
    is_posix_abs = raw.startswith('/') and ('\\' not in raw)
    is_win_com = bool(re.fullmatch(r'(?i)COM\d{1,3}', raw)) or (raw.startswith('\\\\.\\COM') and '\\' in raw and '..' not in raw)
    if '..' in raw or not (is_posix_abs or is_win_com):
        return dict(base, ok=False, error_code='invalid_port_path',
                    error=f'串口路径应形如 /dev/ttyUSB0、/dev/serial/by-id/... 或 COM3（禁止 .. 路径段）：{raw[:60]}')

    norm_self = _norm_serial_key(raw)
    raw_norm = os.path.normpath(raw)
    for label, other_real, other_raw_norm in nfc_other_serial_ports(config_manager):
        if (other_real and other_real == norm_self) or (other_raw_norm and other_raw_norm == raw_norm):
            return dict(
                base, ok=False, error_code='port_config_conflict', conflict_with=label,
                error=(f'NFC 串口 {raw} 与配置项 {label} 配置的串口冲突（同一物理串口不能同时分配给 NFC 和其他外设），'
                       '已拒绝打开；请为 PN532 换用独立的 USB 转 TTL 串口或修改 [NFC] uart_port'),
            )

    if check_open_fds:
        pids = other_process_serial_pids(raw, proc_root=proc_root)
        if pids:
            shown = ', '.join(str(p) for p in pids[:3]) + ('…' if len(pids) > 3 else '')
            return dict(
                base, ok=False, error_code='port_occupied', other_pids=pids[:8],
                error=(f'串口 {port} 正被其他进程占用（PID {shown}），已拒绝抢占打开以免双方抢帧或干扰通信；'
                       '请检查是否误配了其他外设/服务占用的串口，或退出占用该口的程序后再试'),
            )
    return base


def _probe_pcsc_names(reader_name: str = '') -> Dict[str, Any]:
    try:
        from smartcard.System import readers as sc_readers
    except Exception:
        return {'available_lib': False, 'ok': False, 'readers': [],
                'error': '未安装 pyscard（可选依赖；免驱 USB 键盘读卡器无需安装）'}
    try:
        names = [str(r) for r in (sc_readers() or [])]
    except Exception as exc:
        return {'available_lib': True, 'ok': False, 'readers': [],
                'error': f'PC/SC 服务未运行或无权限访问读卡器：{exc}'}
    matched = [n for n in names if reader_name and reader_name.lower() in n.lower()]
    use_names = matched or names
    return {'available_lib': True, 'ok': bool(names), 'readers': names[:8],
            'selected_reader': (use_names[0] if use_names else None), 'error': ''}


def probe_nfc(config_manager: Any = None) -> Dict[str, Any]:
    """探测当前机器 NFC 读卡条件（HID 免驱键盘读卡器恒支持，PC/SC / 串口按实际环境报告）。"""
    cfg = nfc_config(config_manager)
    pcsc = _probe_pcsc_names(cfg['reader_name'])
    serial_hints: List[str] = []
    try:
        serial_hints = sorted(set(glob.glob('/dev/ttyUSB*') + glob.glob('/dev/ttyACM*')))
    except Exception:
        serial_hints = []
    summary_parts = ['支持免驱 USB 键盘读卡器（光标定位输入框刷卡即可）']
    if pcsc['ok']:
        summary_parts.append('已检测到 PC/SC 读卡器：' + str(pcsc.get('selected_reader') or pcsc['readers'][0]))
    elif pcsc['available_lib']:
        summary_parts.append('当前未接入 PC/SC 读卡器')
    else:
        summary_parts.append('未安装 pyscard（使用 PC/SC 读卡器时可安装，非必需）')
    if cfg['uart_port']:
        summary_parts.append(f'已配置 PN532 串口 {cfg["uart_port"]}')
    return {
        'ok': bool(pcsc['ok'] or cfg['uart_port']), 'hid_supported': True,
        'pcsc': pcsc,
        'uart': {'port': cfg['uart_port'], 'baudrate': cfg['baudrate'],
                 'configured': bool(cfg['uart_port']), 'serial_candidates': serial_hints},
        'default_backend': cfg['backend'],
        'summary': '；'.join(summary_parts),
    }


def probe_nfc_cached(config_manager: Any = None, ttl: float = 5.0) -> Dict[str, Any]:
    with _CACHE_LOCK:
        now = time.monotonic()
        if _NFC_CACHE['value'] is not None and now - float(_NFC_CACHE['ts']) < ttl:
            return dict(_NFC_CACHE['value'])
        val = probe_nfc(config_manager)
        _NFC_CACHE['ts'] = now
        _NFC_CACHE['value'] = val
        return dict(val)


# ---------------------------------------------------------------------------
# PC/SC 读取（支持超时内持续轮询等用户刷卡）
# ---------------------------------------------------------------------------

def _read_pcsc_once(timeout_sec: float, reader_name: str = '') -> Dict[str, Any]:
    try:
        from smartcard.System import readers as sc_readers
    except Exception:
        return {'ok': False, 'error_code': 'no_pyscard',
                'error': '未安装 pyscard，无法使用 PC/SC 自动读卡；可改用免驱 USB 键盘读卡器在输入框刷卡',
                'backend': 'pcsc'}
    try:
        reader_objs = list(sc_readers() or [])
    except Exception as exc:
        return {'ok': False, 'error_code': 'pcsc_service_error',
                'error': f'无法访问 PC/SC 服务（请确认 pcscd/智能卡服务已启动）：{exc}', 'backend': 'pcsc'}
    if not reader_objs:
        return {'ok': False, 'error_code': 'no_reader',
                'error': '未检测到 PC/SC 读卡器；若使用免驱键盘读卡器请直接在输入框刷卡',
                'backend': 'pcsc'}
    pairs = [(str(obj), obj) for obj in reader_objs]
    pref = [(n, o) for n, o in pairs if reader_name and reader_name.lower() in n.lower()]
    ordered = pref + [(n, o) for n, o in pairs if (n, o) not in pref]

    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    conn = None
    active_reader = ordered[0][0]
    last_err = ''
    try:
        while True:
            if conn is None:
                connected = False
                for name, robj in ordered:
                    try:
                        cc = robj.createConnection()
                        cc.connect()
                        conn = cc
                        active_reader = name
                        connected = True
                        break
                    except Exception as exc:
                        last_err = str(exc)
                        conn = None
                if not connected:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.25)
                    continue
            try:
                data, sw1, sw2 = conn.transmit(list(PCSC_UID_APDU))
                if int(sw1) == 0x90 and int(sw2) == 0x00 and data and len(data) in (4, 5, 6, 7, 8, 10):
                    raw = bytes(int(x) & 0xFF for x in data)
                    if any(raw):
                        uid = raw.hex().upper()
                        atr = ''
                        try:
                            atr = bytes(conn.getATR() or []).hex().upper()
                        except Exception:
                            atr = ''
                        try:
                            conn.disconnect()
                        except Exception:
                            pass
                        conn = None
                        return {
                            'ok': True, 'uid': uid, 'masked_uid': mask_uid(uid),
                            'uid_len': len(raw), 'atr': atr,
                            'card_kind': card_kind_from_atr(atr), 'backend': 'pcsc',
                            'reader': active_reader, 'error': '',
                        }
            except Exception as exc:
                last_err = str(exc)
                try:
                    conn.disconnect()
                except Exception:
                    pass
                conn = None
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
    finally:
        if conn is not None:
            try:
                conn.disconnect()
            except Exception:
                pass
    return {'ok': False, 'error_code': 'timeout',
            'error': f'{int(timeout_sec)} 秒内未感应到有效卡片（UID 读取超时{("：" + last_err) if last_err else ""}），请把卡片贴近读卡器后重试',
            'backend': 'pcsc', 'reader': active_reader}


# ---------------------------------------------------------------------------
# PN532 UART 串口（Linux 标准库 termios 或可选 pyserial）
# ---------------------------------------------------------------------------

class _TermiosSerial:
    """仅依赖标准库的串口最小封装（Linux/macOS POSIX）。"""

    def __init__(self, port: str, baudrate: int = 115200):
        import termios
        self._termios = termios
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        baud_const = getattr(termios, f'B{int(baudrate)}', termios.B115200)
        attrs = termios.tcgetattr(self.fd)
        attrs[0] = 0  # iflag
        attrs[1] = 0  # oflag
        attrs[2] = baud_const | termios.CS8 | termios.CLOCAL | termios.CREAD  # cflag 8N1
        attrs[3] = 0  # lflag（关闭规范模式/回显/信号）
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            n = os.write(self.fd, view)
            view = view[n:]

    def read_available(self, timeout: float = 0.2, max_bytes: int = 512) -> bytes:
        out = bytearray()
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            r, _, _ = select.select([self.fd], [], [], min(0.05, remain))
            if r:
                chunk = os.read(self.fd, max(64, max_bytes - len(out)))
                if chunk:
                    out.extend(chunk)
                    if len(out) >= max_bytes:
                        break
            elif out:
                break
        return bytes(out)

    def close(self) -> None:
        try:
            os.close(self.fd)
        except Exception:
            pass


class _PySerialIO:
    def __init__(self, port: str, baudrate: int = 115200):
        import serial  # type: ignore
        self.ser = serial.Serial(port=port, baudrate=int(baudrate), bytesize=8,
                                 parity='N', stopbits=1, timeout=0, write_timeout=1.0)

    def write(self, data: bytes) -> None:
        self.ser.write(data)
        self.ser.flush()

    def read_available(self, timeout: float = 0.2, max_bytes: int = 512) -> bytes:
        out = bytearray()
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline and len(out) < max_bytes:
            n = self.ser.in_waiting
            if n:
                out.extend(self.ser.read(min(n, max_bytes - len(out))))
            else:
                time.sleep(0.02)
        return bytes(out)

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:
            pass


def _open_serial(port: str, baudrate: int):
    if platform.system().lower() in ('linux', 'darwin'):
        try:
            return _TermiosSerial(port, baudrate)
        except Exception:
            return _PySerialIO(port, baudrate)
    return _PySerialIO(port, baudrate)


def _drain_until_ack(io: Any, timeout: float = 0.35) -> bool:
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while time.monotonic() < deadline:
        buf.extend(io.read_available(min(0.08, max(0.01, deadline - time.monotonic())), 256))
        if _PN532_ACK in bytes(buf):
            return True
        if len(buf) > 1024:
            del buf[:512]
    return False


def _read_pn532_uart_once(port: str, baudrate: int, timeout_sec: float,
                          *, config_manager: Any = None) -> Dict[str, Any]:
    if not port:
        return {'ok': False, 'error_code': 'no_port',
                'error': '未配置 PN532 串口（请在 [NFC] 段设置 uart_port，如 /dev/ttyAMA0）',
                'backend': 'pn532_uart'}
    chk = validate_nfc_serial_port(port, config_manager, check_open_fds=True)
    if not chk.get('ok'):
        return {'ok': False, 'error_code': chk.get('error_code') or 'port_invalid',
                'error': str(chk.get('error') or '串口预检未通过'), 'backend': 'pn532_uart', 'reader': port}
    io = None
    try:
        io = _open_serial(port, baudrate)
        # 唤醒 + SAM 配置普通模式（失败不立即判死，部分免配置模块已处于正常模式）
        try:
            io.write(_PN532_WAKE)
            io.read_available(0.05, 128)
        except Exception:
            pass
        try:
            io.write(pn532_build_frame([0x14, 0x01]))
            _drain_until_ack(io, 0.35)
            io.read_available(0.08, 256)
        except Exception:
            pass

        req = pn532_build_frame([0x4A, 0x01, 0x00])  # InListPassiveTarget, MaxTg=1, BrTy=00(106k Type A)
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        rx = bytearray()
        first_round = True
        while first_round or time.monotonic() < deadline:
            first_round = False
            io.write(req)
            slice_deadline = min(deadline, time.monotonic() + 0.35)
            while True:
                remain = slice_deadline - time.monotonic()
                chunk = io.read_available(min(0.12, max(0.02, remain)), 512) if remain > 0 else b''
                if chunk:
                    rx.extend(chunk)
                    if len(rx) > 1024:
                        del rx[:512]
                    parsed = pn532_parse_inlist_response(bytes(rx))
                    if parsed is not None:
                        if parsed.get('card_found') and parsed.get('uid'):
                            uid = str(parsed['uid']).upper()
                            return {
                                'ok': True, 'uid': uid, 'masked_uid': mask_uid(uid),
                                'uid_len': int(parsed.get('uid_len') or len(uid) // 2),
                                'atr': '', 'atqa': parsed.get('atqa', ''),
                                'card_kind': card_kind_from_sak(parsed.get('sak')),
                                'backend': 'pn532_uart', 'reader': port, 'error': '',
                            }
                        # 收到明确 NbTg=0 无卡响应后 break 本轮、重发查询指令
                        rx.clear()
                        break
                if time.monotonic() >= slice_deadline:
                    break
        return {'ok': False, 'error_code': 'timeout',
                'error': f'{int(timeout_sec)} 秒内串口读卡器未感应到卡片（端口 {port}），请检查接线（VCC/GND/TX/RX）与卡片位置',
                'backend': 'pn532_uart', 'reader': port}
    except Exception as exc:
        return {'ok': False, 'error_code': 'uart_error',
                'error': f'串口打开或通信失败（{port}）：{exc}', 'backend': 'pn532_uart'}
    finally:
        if io is not None:
            io.close()


def read_card_once(timeout_sec: float = 8.0, config_manager: Any = None,
                   backend: Optional[str] = None, port: Optional[str] = None) -> Dict[str, Any]:
    """在 ``timeout_sec`` 秒内尝试读一张卡的卡号（永不向调用方抛未捕获异常）。

    ``timeout_sec=0`` 表示只做一次即时探测不等待（适合外部定时轮询循环）；
    若读卡器正被另一读卡请求占用，立即返回 ``error_code='reader_busy'`` 而不并发打开设备抢帧。
    """
    try:
        timeout = min(max(float(timeout_sec), 0.0), 30.0)
    except Exception:
        timeout = 8.0
    cfg = nfc_config(config_manager)
    mode = str(backend or cfg['backend'] or 'auto').strip().lower()

    if timeout <= 0:
        acquired = _READ_LOCK.acquire(blocking=False)
    else:
        acquired = _READ_LOCK.acquire(timeout=min(timeout + 2.0, 25.0))
    if not acquired:
        return {'ok': False, 'error_code': 'reader_busy',
                'error': '读卡器正被另一读卡操作占用，本次读卡已跳过，请稍候重试', 'backend': mode}
    try:
        use_port = str(port if port is not None else cfg['uart_port']).strip()
        baud = cfg['baudrate']
        try:
            if mode == 'pn532_uart':
                return _read_pn532_uart_once(use_port, baud, timeout, config_manager=config_manager)
            if mode == 'pcsc':
                return _read_pcsc_once(timeout, cfg['reader_name'])
            # auto：优先 PC/SC（无库/无读卡器时才回退到显式配置的串口，绝不占用无关串口）
            pc = _read_pcsc_once(timeout, cfg['reader_name'])
            if pc.get('ok'):
                return pc
            if pc.get('error_code') in ('no_pyscard', 'no_reader') and use_port:
                return _read_pn532_uart_once(use_port, baud, timeout, config_manager=config_manager)
            return pc
        except Exception as exc:
            return {'ok': False, 'error_code': 'exception', 'error': f'读卡异常：{exc}', 'backend': mode}
    finally:
        _READ_LOCK.release()


__all__ = [
    'PCSC_UID_APDU', 'pn532_build_frame', 'pn532_parse_inlist_response',
    'card_kind_from_sak', 'card_kind_from_atr', 'mask_uid',
    'nfc_config', 'probe_nfc', 'probe_nfc_cached', 'read_card_once',
    'validate_nfc_serial_port', 'nfc_other_serial_ports', 'other_process_serial_pids',
]
