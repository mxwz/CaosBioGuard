"""边缘设备身份：稳定 UID、Ed25519 密钥和机器指纹。

UID 只是索引，真正证明“我是这台设备”的是：
1. 私钥留在设备本机（权限 0600），请求签名；
2. 云端记住首次审批时的公钥和机器指纹，换机器/换密钥都过不了。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import subprocess
import uuid
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding='utf-8', errors='ignore').strip()
    except Exception:
        return ''


_INVALID_SERIALS = {
    '', 'none', 'unknown', 'default string', 'to be filled by o.e.m.',
    'to be filled by oem', 'not specified', 'not applicable',
    'system serial number', 'base board serial number', '0',
}


def _clean_serial(value: str) -> str:
    text = ' '.join(str(value or '').split())
    if text.lower() in _INVALID_SERIALS:
        return ''
    return text


def _linux_board_serial() -> str:
    for path in ('/sys/class/dmi/id/board_serial',
                 '/sys/class/dmi/id/product_serial'):
        value = _clean_serial(_read_text(path))
        if value:
            return value
    try:
        out = subprocess.check_output(
            ['dmidecode', '-s', 'baseboard-serial-number'],
            text=True, timeout=3, stderr=subprocess.DEVNULL)
        value = _clean_serial(out)
        if value:
            return value
    except Exception:
        pass
    # 树莓派没有 DMI 主板序列号，用 CPU 序列号作为板级序列
    for line in _read_text('/proc/cpuinfo').splitlines():
        if line.lower().startswith('serial'):
            return _clean_serial(line.split(':', 1)[-1])
    return ''


def _windows_board_serial() -> str:
    commands = [
        ['wmic', 'baseboard', 'get', 'serialnumber'],
        ['powershell', '-NoProfile', '-Command',
         '(Get-CimInstance Win32_BaseBoard).SerialNumber'],
    ]
    for command in commands:
        try:
            out = subprocess.check_output(
                command, text=True, timeout=5, stderr=subprocess.DEVNULL)
        except Exception:
            continue
        for line in reversed(out.splitlines()):
            value = _clean_serial(line)
            if value and value.lower() != 'serialnumber':
                return value
    return ''


def _macos_board_serial() -> str:
    try:
        out = subprocess.check_output(
            ['ioreg', '-rd1', '-c', 'IOPlatformExpertDevice'],
            text=True, timeout=5, stderr=subprocess.DEVNULL)
    except Exception:
        return ''
    for line in out.splitlines():
        if 'IOPlatformUUID' in line and '=' in line:
            return _clean_serial(line.split('=', 1)[-1].strip().strip('"'))
    return ''


def board_serial() -> str:
    """读取主板序列号；取不到时返回空串，不阻断启动。

    Linux 优先 sysfs，权限不足再试 dmidecode；Windows 走 WMI/CIM；
    macOS 没有通用“主板序列号”，退化为 IOPlatformUUID。
    """
    system = platform.system()
    if system == 'Linux':
        return _linux_board_serial()
    if system == 'Windows':
        return _windows_board_serial()
    if system == 'Darwin':
        return _macos_board_serial()
    return ''


def board_serial_hash() -> str:
    """云端只收哈希，不保存主板序列号原文。"""
    serial = board_serial()
    if not serial:
        return ''
    return hashlib.sha256(serial.encode('utf-8')).hexdigest()


_BOARD_HASH_CACHE: list = []


def board_serial_hash_cached() -> str:
    """带进程内缓存的主板序列哈希（避免每次签名重复读 sysfs/子进程；物理主板序列不变）。"""
    if not _BOARD_HASH_CACHE:
        _BOARD_HASH_CACHE.append(board_serial_hash())
    return _BOARD_HASH_CACHE[0]


def _windows_machine_guid() -> str:
    try:
        import winreg  # type: ignore
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography') as key:
            val, _ = winreg.QueryValueEx(key, 'MachineGuid')
            return str(val or '').strip()
    except Exception:
        return ''


def _windows_product_uuid() -> str:
    try:
        out = subprocess.check_output(
            ['wmic', 'csproduct', 'get', 'UUID'], text=True, timeout=3, stderr=subprocess.DEVNULL)
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        if len(lines) >= 2:
            return _clean_serial(lines[-1])
    except Exception:
        pass
    return ''


_INVALID_UUIDS = {
    '', '00000000-0000-0000-0000-000000000000',
    'ffffffff-ffff-ffff-ffff-ffffffffffff',
    '03000200-0400-0500-0006-000700080009',
}


def _cpu_serial_value() -> str:
    for line in _read_text('/proc/cpuinfo').splitlines():
        if line.lower().startswith('serial'):
            return _clean_serial(line.split(':', 1)[-1].strip())
    return ''


def _machine_id_value() -> str:
    sysname = platform.system()
    if sysname == 'Linux':
        return _read_text('/etc/machine-id') or _read_text('/var/lib/dbus/machine-id')
    if sysname == 'Windows':
        return _windows_machine_guid()
    return ''


def _product_uuid_value() -> str:
    val = _clean_serial(_read_text('/sys/class/dmi/id/product_uuid'))
    if val.lower() in _INVALID_UUIDS:
        return ''
    if platform.system() == 'Windows':
        wu = _windows_product_uuid()
        if wu and wu.lower() not in _INVALID_UUIDS:
            return wu
    return val


def _norm_mac_text(raw: str) -> str:
    text = str(raw or '').strip().lower().replace('-', ':')
    if len(text) == 12 and all(c in '0123456789abcdef' for c in text):
        text = ':'.join(text[i:i + 2] for i in range(0, 12, 2))
    parts = text.split(':')
    if len(parts) != 6 or any(len(p) != 2 for p in parts):
        return ''
    try:
        first = int(parts[0], 16)
    except ValueError:
        return ''
    if text == '00:00:00:00:00:00' or (first & 0x01):
        # 全零或组播 MAC 不是单播硬件地址
        return ''
    return text


def _physical_macs(*, include_nonperm: bool = False) -> list:
    """读取物理网卡永久 MAC 排序集合：绝不检查网卡 UP/DOWN/连接状态，也不含主机名。

    - 排除 lo / docker / bridge / veth / tun / tap / WireGuard 等虚拟接口；
    - Linux 下要求存在 ``/sys/class/net/<if>/device``（真实总线设备）且 realpath 不含 ``/usb``
      （热插拔 USB 网卡/U盘网卡插拔绝不改变指纹）；
    - 默认只收 ``addr_assign_type == 0``（NET_ADDR_PERM 永久硬件地址）且非本地管理位 MAC，
      避免 NetworkManager 扫描随机化 MAC 漂移。
    """
    sysname = platform.system()
    virtual_prefixes = ('lo', 'docker', 'br-', 'br0', 'veth', 'virbr', 'tun', 'tap',
                        'tailscale', 'zt', 'wg', 'bond', 'cni', 'flannel', 'cali')
    found = set()
    if sysname == 'Linux':
        sys_net = Path('/sys/class/net')
        try:
            names = sorted(p.name for p in sys_net.iterdir())
        except Exception:
            names = []
        for name in names:
            lname = name.lower()
            if lname.startswith(virtual_prefixes) or lname == 'lo':
                continue
            base = sys_net / name
            try:
                dev_link = base / 'device'
                if not dev_link.exists():
                    continue  # 无物理总线后端的是纯软件虚拟接口
                real_dev = os.path.realpath(str(dev_link))
                if '/usb' in real_dev.lower():
                    continue  # USB 外接网卡插拔会改变指纹集合，排除
                if not include_nonperm:
                    assign_type = _read_text(str(base / 'addr_assign_type'))
                    if assign_type and assign_type != '0':
                        continue
                    mac = _norm_mac_text(_read_text(str(base / 'address')))
                    if mac and (int(mac[:2], 16) & 0x02):
                        continue
                else:
                    mac = _norm_mac_text(_read_text(str(base / 'address')))
                if mac:
                    found.add(mac)
            except Exception:
                continue
        return sorted(found)
    # Windows / macOS：优先 psutil（纯系统调用，无子进程）
    try:
        import psutil  # type: ignore
        virtual_kw = ('loopback', 'vethernet', 'vmware', 'virtualbox', 'hyper-v', 'tailscale',
                      'docker', 'tap', 'tun', 'vpn', 'bluetooth', 'wan miniport')
        for name, addrs in (psutil.net_if_addrs() or {}).items():
            lname = str(name).lower()
            if any(k in lname for k in virtual_kw):
                continue
            for a in addrs:
                if a.family == psutil.AF_LINK:
                    mac = _norm_mac_text(a.address)
                    if mac and not (include_nonperm is False and (int(mac[:2], 16) & 0x02)):
                        found.add(mac)
    except Exception:
        pass
    return sorted(found)


def hardware_fingerprint() -> str:
    """硬件指纹 v2：只由固定物理/系统身份量构成，网络切换、WiFi 断开、插拔网线、改主机名均不变。

    组成：machine-id（Windows 为 MachineGuid）+ 有效 product_uuid + CPU 序列（树莓派）+
    物理非 USB 网卡永久 MAC 排序集合。JSON 排序序列化后 SHA-256。
    """
    sysname = platform.system()
    payload = {
        'v': 2,
        'arch': platform.machine(),
        'machine_id': _machine_id_value(),
        'product_uuid': _product_uuid_value(),
        'cpu_serial': _cpu_serial_value(),
        'macs': _physical_macs(include_nonperm=False),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def legacy_hardware_fingerprints() -> list:
    """复现旧版 ``uuid.getnode()`` 公式的候选指纹集合（供已审批设备首次无感迁移校验）。

    覆盖当前 ``uuid.getnode()`` 以及各物理网卡（含当前 DOWN 的 WiFi / 有线网卡）对应的旧公式值，
    使设备无论当初是在 WiFi 连着还是断开时登记的，都能被云端安全识别并完成一次性迁移。
    """
    sysname = platform.system()
    node_cands = []
    try:
        node_cands.append(str(uuid.getnode()))
    except Exception:
        pass
    for mac in _physical_macs(include_nonperm=True):
        try:
            dec = str(int(mac.replace(':', ''), 16))
            if dec not in node_cands:
                node_cands.append(dec)
        except Exception:
            continue
    wmic_tail = None
    if sysname == 'Windows':
        wmic_tail = _windows_product_uuid()

    out = []
    for node_val in node_cands[:12]:
        parts = [
            platform.node(),
            platform.machine(),
            str(node_val),
            _read_text('/etc/machine-id'),
            _read_text('/sys/class/dmi/id/product_uuid'),
        ]
        cs = _cpu_serial_value()
        if cs:
            parts.append(cs)
        if sysname == 'Windows' and wmic_tail:
            parts.append(wmic_tail)
        raw = '|'.join(part for part in parts if part)
        h = hashlib.sha256(raw.encode('utf-8')).hexdigest()
        if h not in out:
            out.append(h)
    return out


class DeviceIdentity:
    """按 config.ini 所在目录保存设备私钥，避免写进可同步的配置文件。"""

    def __init__(self, config, key_path: Optional[Path] = None) -> None:
        root = Path(getattr(config, 'path', '.')).resolve().parent
        self.key_path = Path(key_path or (root / 'sideUI' / 'dd' / 'identity' / 'edge_key.pem'))
        self._private = self._load_or_create()
        self._board_hash: Optional[str] = None

    def _load_or_create(self) -> Ed25519PrivateKey:
        if self.key_path.exists():
            try:
                return serialization.load_pem_private_key(
                    self.key_path.read_bytes(), password=None)
            except Exception:
                # 损坏的密钥不能静默替换，否则身份会漂移；保留旧文件并报错
                raise RuntimeError(f'设备私钥损坏：{self.key_path}')
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        private = Ed25519PrivateKey.generate()
        pem = private.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        self.key_path.write_bytes(pem)
        try:
            os.chmod(self.key_path, 0o600)
        except Exception:
            pass
        return private

    def public_key_b64(self) -> str:
        public = self._private.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return base64.b64encode(public).decode('ascii')

    def sign_b64(self, message: bytes) -> str:
        return base64.b64encode(self._private.sign(message)).decode('ascii')

    def fingerprint(self) -> str:
        raw = base64.b64decode(self.public_key_b64())
        return hashlib.sha256(raw).hexdigest()[:16]

    def hardware_fingerprint(self) -> str:
        return hardware_fingerprint()

    def board_serial_hash(self) -> str:
        if self._board_hash is None:
            self._board_hash = board_serial_hash_cached()
        return self._board_hash

    def key_id(self) -> str:
        return hashlib.sha256(self.public_key_b64().encode('ascii')).hexdigest()[:16]
