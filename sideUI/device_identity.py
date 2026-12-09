"""边缘设备身份：稳定 UID、Ed25519 密钥和机器指纹。

UID 只是索引，真正证明“我是这台设备”的是：
1. 私钥留在设备本机（权限 0600），请求签名；
2. 云端记住首次审批时的公钥和机器指纹，换机器/换密钥都过不了。
"""

from __future__ import annotations

import base64
import hashlib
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


def hardware_fingerprint() -> str:
    """尽量稳定的机器指纹；不追求绝对不可伪造，目标是阻止配置整体拷机。"""
    parts = [
        platform.node(),
        platform.machine(),
        str(uuid.getnode()),
        _read_text('/etc/machine-id'),
        _read_text('/sys/class/dmi/id/product_uuid'),
    ]
    # 树莓派序列号
    cpuinfo = _read_text('/proc/cpuinfo')
    for line in cpuinfo.splitlines():
        if line.lower().startswith('serial'):
            parts.append(line.split(':', 1)[-1].strip())
            break
    if platform.system() == 'Windows':
        try:
            out = subprocess.check_output(
                ['wmic', 'csproduct', 'get', 'UUID'], text=True, timeout=3)
            parts.append(out.strip().splitlines()[-1].strip())
        except Exception:
            pass
    raw = '|'.join(part for part in parts if part)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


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
            self._board_hash = board_serial_hash()
        return self._board_hash

    def key_id(self) -> str:
        return hashlib.sha256(self.public_key_b64().encode('ascii')).hexdigest()[:16]
