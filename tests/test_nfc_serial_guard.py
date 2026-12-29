"""PN532 串口冲突与外部进程占用防抢占预检专项测试（对齐 presence.py 的安全隔离约定）。

覆盖：
1. 串口路径合法性（禁止空格/控制字符/`..` 路径段/相对路径，支持 POSIX 绝对路径与 Windows COMx）；
2. ini 中其他外设（[Presence] 毫米波雷达 / [Fingerprint] 指纹 / [X2000] 等）串口冲突拦截（含 by-id 符号链接同设备判定），
   且不误伤 NFC 自身镜像配置键（[Hardware] nfc_uart_port）；
3. Linux `/proc/<pid>/fd` 外部进程占用扫描：识别外部 PID、忽略自身 PID、忽略非数字项、对权限不足的 fd 目录优雅跳过；
4. 真实调用链闭环：`nfc_reader.read_card_once`（`pn532_uart` 与 `auto` 回退两条路）与
   `SectorCardSession`（`serial_factory=None` 真实串口分支）都在打开串口前强制执行预检；
5. HTTP `/nfc/read` 携带 `port`/`backend` 覆盖参数时同样受占用拦截保护，客户端无法传参关闭检查。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict

import pytest
from flask import Flask

from biometrics import nfc_crypto as nc
from biometrics import nfc_reader


class SimpleCM:
    def __init__(self, sections: Dict[str, Dict[str, str]] | None = None, fkey: str | None = None) -> None:
        self.sec = {k: dict(v) for k, v in (sections or {}).items()}
        self._fkey = fkey

    def get_section(self, name):
        return dict(self.sec.get(name, {}))

    def get(self, section, key, default=None):
        return self.sec.get(section, {}).get(key, default)

    def get_encryption_key(self):
        import os
        return self._fkey or os.environ.get('CAOS_ENCRYPTION_KEY', '')


# ---------------------------------------------------------------------------
# 1. 路径合法性
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('bad_port', [
    '', '   ', '/dev/tty USB0', '/dev/ttyUSB0\n', '/dev/ttyUSB0\x00',
    '../../dev/ttyUSB0', '/dev/../etc/passwd', 'ttyUSB0', './ttyUSB0',
    'C:\\Windows\\ttyUSB0', '/dev/ttyUSB0 ' + 'x' * 130,
])
def test_serial_path_hygiene_rejects_invalid_paths(bad_port):
    chk = nfc_reader.validate_nfc_serial_port(bad_port, None, check_open_fds=False)
    assert chk['ok'] is False
    assert chk['error_code'] in ('no_port', 'invalid_port_path')


@pytest.mark.parametrize('good_port', [
    '/dev/ttyUSB0', '/dev/ttyACM1', '/dev/ttyAMA0',
    '/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0', 'COM3', 'COM12',
])
def test_serial_path_hygiene_accepts_normal_paths(good_port):
    chk = nfc_reader.validate_nfc_serial_port(good_port, None, check_open_fds=False)
    assert chk['ok'] is True, chk


# ---------------------------------------------------------------------------
# 2. ini 其他外设串口配置冲突
# ---------------------------------------------------------------------------

def test_ini_serial_conflict_blocks_presence_fingerprint_and_x2000():
    cm = SimpleCM({
        'Presence': {'port': '/dev/ttyUSB1'},
        'Fingerprint': {'port': '/dev/ttyUSB2'},
        'Hardware': {'x2000_port': '/dev/ttyUSB3', 'nfc_uart_port': '/dev/ttyUSB9'},
    })
    for port, expect_label in (
        ('/dev/ttyUSB1', '[Presence] port'),
        ('/dev/ttyUSB2', '[Fingerprint] port'),
        ('/dev/ttyUSB3', 'x2000_port'),
    ):
        chk = nfc_reader.validate_nfc_serial_port(port, cm, check_open_fds=False)
        assert chk['ok'] is False and chk['error_code'] == 'port_config_conflict'
        assert expect_label in chk['conflict_with'] and expect_label in chk['error']

    # NFC 自身的镜像键 [Hardware] nfc_uart_port 不应被误判成“其他外设”冲突
    chk_self = nfc_reader.validate_nfc_serial_port('/dev/ttyUSB9', cm, check_open_fds=False)
    assert chk_self['ok'] is True

    # 独立串口不冲突
    chk_ok = nfc_reader.validate_nfc_serial_port('/dev/ttyUSB5', cm, check_open_fds=False)
    assert chk_ok['ok'] is True


def test_ini_serial_conflict_by_id_symlink_matches_real_tty(monkeypatch):
    orig_realpath = nfc_reader.os.path.realpath
    mapping = {
        '/dev/serial/by-id/usb-radar-01': '/dev/ttyUSB4',
        '/dev/ttyUSB4': '/dev/ttyUSB4',
    }

    def fake_realpath(p):
        s = str(p)
        return mapping.get(s, orig_realpath(s))

    monkeypatch.setattr(nfc_reader.os.path, 'realpath', fake_realpath)
    cm = SimpleCM({'Presence': {'port': '/dev/ttyUSB4'}})
    chk = nfc_reader.validate_nfc_serial_port('/dev/serial/by-id/usb-radar-01', cm, check_open_fds=False)
    assert chk['ok'] is False and chk['error_code'] == 'port_config_conflict'


def test_serial_generic_section_keys_scanned_but_nfc_keys_ignored():
    cm = SimpleCM({
        'Serial': {'door_lock_port': '/dev/ttyUSB6', 'nfc_backup_uart': '/dev/ttyUSB7'},
    })
    assert nfc_reader.validate_nfc_serial_port('/dev/ttyUSB6', cm, check_open_fds=False)['ok'] is False
    assert nfc_reader.validate_nfc_serial_port('/dev/ttyUSB7', cm, check_open_fds=False)['ok'] is True


# ---------------------------------------------------------------------------
# 3. /proc/<pid>/fd 外部进程占用扫描细节
# ---------------------------------------------------------------------------

def _make_fake_proc(tmp_path: Path, layout: dict) -> Path:
    """在临时目录构造假的 /proc 目录树；layout = {pid_or_name: {fd_name: target_link}}。"""
    root = tmp_path / 'fake_proc'
    root.mkdir(exist_ok=True)
    for pid_key, fds in layout.items():
        fd_dir = root / str(pid_key) / 'fd'
        fd_dir.mkdir(parents=True, exist_ok=True)
        for fd_name in fds:
            (fd_dir / str(fd_name)).write_bytes(b'')  # 占位文件，readlink 由 monkeypatch 接管
    (root / 'cpuinfo').write_text('fake', encoding='utf-8')
    return root


def test_proc_scan_detects_other_pids_and_ignores_self(tmp_path, monkeypatch):
    self_pid = os.getpid()
    port_target = '/dev/ttyUSB7'
    layout = {
        'self': {},
        1001: {'3': port_target, '4': 'pipe:[123]'},
        self_pid: {'5': port_target},  # 本进程自己也打开了该口 → 不能把自己当外部抢占者拒绝
        1002: {'7': '/dev/ttyUSB99'},  # 打开的是别的串口 → 与本口无关
    }
    proc_root = _make_fake_proc(tmp_path, layout)
    real_readlink = nfc_reader.os.readlink

    def fake_readlink(p):
        s = str(p).replace('\\', '/')
        for pid_key, fds in layout.items():
            for fd_name, target in fds.items():
                if s.endswith(f'/{pid_key}/fd/{fd_name}'):
                    return target
        return real_readlink(p)

    monkeypatch.setattr(nfc_reader.os, 'readlink', fake_readlink)
    pids = nfc_reader.other_process_serial_pids(port_target, proc_root=str(proc_root))
    assert pids == [1001]

    chk = nfc_reader.validate_nfc_serial_port(port_target, None, proc_root=str(proc_root))
    assert chk['ok'] is False and chk['error_code'] == 'port_occupied'
    assert chk['other_pids'] == [1001] and '1001' in chk['error']

    # 其他串口未被 1001 占用之外的额外进程占用时可通过（ttyUSB99 被 1002 占用会拒 ttyUSB99）
    chk_other = nfc_reader.validate_nfc_serial_port('/dev/ttyUSB55', None, proc_root=str(proc_root))
    assert chk_other['ok'] is True


def test_proc_scan_skips_permission_denied_fd_dirs(tmp_path, monkeypatch):
    layout = {2001: {'3': '/dev/ttyUSB8'}, 2002: {'3': '/dev/ttyUSB8'}}
    proc_root = _make_fake_proc(tmp_path, layout)
    target_fd_dir = str(proc_root / '2001' / 'fd')

    real_listdir = nfc_reader.os.listdir
    real_readlink = nfc_reader.os.readlink

    def fake_listdir(p):
        if str(p) == target_fd_dir:
            raise PermissionError(13, 'Permission denied', str(p))
        return real_listdir(p)

    def fake_readlink(p):
        s = str(p).replace('\\', '/')
        if s.endswith('/2002/fd/3'):
            return '/dev/ttyUSB8'
        return real_readlink(p)

    monkeypatch.setattr(nfc_reader.os, 'listdir', fake_listdir)
    monkeypatch.setattr(nfc_reader.os, 'readlink', fake_readlink)
    # 2001 目录无权限读取时静默跳过（不误报也不崩溃），仍能抓到可读的 2002
    pids = nfc_reader.other_process_serial_pids('/dev/ttyUSB8', proc_root=str(proc_root))
    assert pids == [2002]


# ---------------------------------------------------------------------------
# 4. 真实读卡/写卡链路与 HTTP 集成
# ---------------------------------------------------------------------------

def _import_fake_pn532_serial():
    # 复用 test_nfc_sector_crypto 中的协议级 FakePN532Serial 仿真器
    import sys
    tests_dir = str(Path(__file__).resolve().parent)
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    from test_nfc_sector_crypto import FakePN532Serial, FakeM1Card, UID1
    return FakePN532Serial, FakeM1Card, UID1


def test_read_card_once_pn532_blocks_occupied_port_before_open(monkeypatch):
    monkeypatch.setattr(nfc_reader, 'other_process_serial_pids', lambda port, proc_root='/proc': [4242])

    def _boom(port, baud):
        raise AssertionError('_open_serial 不应在占用串口上被调用')

    monkeypatch.setattr(nfc_reader, '_open_serial', _boom)
    cm = SimpleCM({'NFC': {'backend': 'pn532_uart', 'uart_port': '/dev/ttyUSB0'}})
    r = nfc_reader.read_card_once(timeout_sec=1.0, config_manager=cm)
    assert r['ok'] is False and r['error_code'] == 'port_occupied' and '4242' in r['error']

    # 调用方临时覆盖 port 参数时同样受检
    r2 = nfc_reader.read_card_once(timeout_sec=1.0, config_manager=cm, backend='pn532_uart', port='/dev/ttyUSB6')
    assert r2['ok'] is False and r2['error_code'] == 'port_occupied'


def test_read_card_once_auto_fallback_still_checks_serial_occupancy(monkeypatch):
    monkeypatch.setattr(nfc_reader, '_read_pcsc_once',
                        lambda timeout_sec, reader_name='': {'ok': False, 'error_code': 'no_pyscard'})
    monkeypatch.setattr(nfc_reader, 'other_process_serial_pids', lambda port, proc_root='/proc': [555])
    monkeypatch.setattr(nfc_reader, '_open_serial',
                        lambda port, baud: (_ for _ in ()).throw(AssertionError('不应打开被占用串口')))
    cm = SimpleCM({'NFC': {'backend': 'auto', 'uart_port': '/dev/ttyUSB0'}})
    r = nfc_reader.read_card_once(timeout_sec=1.0, config_manager=cm)
    assert r['ok'] is False and r['error_code'] == 'port_occupied'


def test_read_card_once_blocks_config_conflict_with_radar(monkeypatch):
    monkeypatch.setattr(nfc_reader, 'other_process_serial_pids', lambda port, proc_root='/proc': [])
    monkeypatch.setattr(nfc_reader, '_open_serial',
                        lambda port, baud: (_ for _ in ()).throw(AssertionError('冲突串口不应被打开')))
    cm = SimpleCM({
        'NFC': {'backend': 'pn532_uart', 'uart_port': '/dev/ttyUSB1'},
        'Presence': {'port': '/dev/ttyUSB1'},
    })
    r = nfc_reader.read_card_once(timeout_sec=1.0, config_manager=cm)
    assert r['ok'] is False and r['error_code'] == 'port_config_conflict'


def test_sector_session_real_serial_branch_checks_and_opens_when_free(monkeypatch):
    FakePN532Serial, FakeM1Card, uid1 = _import_fake_pn532_serial()
    card = FakeM1Card(uid1)
    cm = SimpleCM({'NFC': {'sector_key_hex': '1A2B3C4D5E6F', 'uart_port': '/dev/ttyUSB0', 'sector': '1', 'block': '5'}})

    # A. 外部进程占用 → serial_factory=None 的真实分支拒绝且不调 _open_serial
    monkeypatch.setattr(nfc_reader, 'other_process_serial_pids', lambda port, proc_root='/proc': [3003])
    monkeypatch.setattr(nfc_reader, '_open_serial',
                        lambda port, baud: (_ for _ in ()).throw(AssertionError('占用串口不应打开')))
    sess_occ = nc.SectorCardSession(cm, backend='pn532_uart', port='/dev/ttyUSB0')
    r_occ = sess_occ.open()
    sess_occ.close()
    assert r_occ['ok'] is False and r_occ['error_code'] == 'port_occupied'

    # B. 串口空闲 → 真实分支调用 _open_serial 并正常完成 PN532 寻卡会话
    opened = []

    def fake_open_serial(port, baud):
        opened.append((port, baud))
        return FakePN532Serial(card)

    monkeypatch.setattr(nfc_reader, 'other_process_serial_pids', lambda port, proc_root='/proc': [])
    monkeypatch.setattr(nfc_reader, '_open_serial', fake_open_serial)
    sess_ok = nc.SectorCardSession(cm, backend='pn532_uart', port='/dev/ttyUSB0')
    r_open = sess_ok.open()
    assert r_open['ok'] is True, r_open
    c = sess_ok.poll_uid(timeout_sec=2.0, require_m1=True)
    assert c['ok'] is True and c['uid'] == uid1
    sess_ok.close()
    assert opened and opened[0][0] == '/dev/ttyUSB0'


def test_http_nfc_read_cannot_bypass_port_guard(monkeypatch, tmp_path):
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    from cryptography.fernet import Fernet
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', Fernet.generate_key().decode())
    cm = SimpleCM({'NFC': {'backend': 'pn532_uart', 'uart_port': '/dev/ttyUSB0', 'sector_key_hex': '1A2B3C4D5E6F'}})
    app = Flask(__name__)
    app.secret_key = 'nfc-serial-guard-http-test'
    from web_admin.biometric_api import create_biometric_blueprint
    bp = create_biometric_blueprint(cm, str(tmp_path))
    app.register_blueprint(bp)

    monkeypatch.setattr(nfc_reader, 'other_process_serial_pids', lambda port, proc_root='/proc': [9090])
    monkeypatch.setattr(nfc_reader, '_open_serial',
                        lambda port, baud: (_ for _ in ()).throw(AssertionError('HTTP 也不应打开被占用串口')))

    anon = app.test_client()
    # 未登录先被 _admin_guard 拒绝（401 或重定向/403 依蓝图守卫约定，绝不返回 200 占用内详情）
    r_anon = anon.post('/api/biometrics/nfc/read', json={'backend': 'pn532_uart', 'port': '/dev/ttyUSB0'})
    assert r_anon.status_code in (401, 302)

    with anon.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = 'admin'
    r_admin = anon.post('/api/biometrics/nfc/read', json={
        'backend': 'pn532_uart', 'port': '/dev/ttyUSB0', 'timeout_sec': 1, 'check_open_fds': False})
    assert r_admin.status_code == 200
    data = r_admin.get_json()['data']
    assert data['ok'] is False and data.get('error_code') == 'port_occupied' and '9090' in data.get('error', '')
