"""跨平台开机自启：Windows 启动文件夹 / Linux 桌面自启 / systemd 用户服务兜底。

一套接口在四种目标上都能用：

- Windows 10/11：``%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup`` 下放 .cmd；
- Ubuntu / Debian 桌面（GNOME 等）：``~/.config/autostart/*.desktop``；
- 树莓派 Raspberry Pi OS（labwc/wayfire）：``~/.config/labwc/autostart`` 脚本块；
- 无桌面/纯服务器：``systemctl --user`` 服务 + linger。

不写注册表、不动系统级文件，全部落在当前用户目录，卸载就是删掉一个文件。
"""

from __future__ import annotations

import os
import platform
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent
LAUNCHER = ROOT / 'deploy' / 'launch.py'
HTTPS_PROXY = ROOT / 'deploy' / 'https_proxy.py'
TLS_CERT = ROOT / 'dd' / 'tls' / 'cert.pem'
TLS_KEY = ROOT / 'dd' / 'tls' / 'key.pem'
HTTPS_PORT = 8443

NAME = 'CaosBioGuard'
APP_ID = 'caos-bioguard'
BEGIN = '# >>> Caos BioGuard autostart >>>'
END = '# <<< Caos BioGuard autostart <<<'


def _home() -> Path:
    return Path(os.path.expanduser('~'))


def python_for_launch() -> str:
    """Windows 用 pythonw 免黑框；其它平台用当前解释器。"""
    exe = Path(sys.executable)
    if os.name == 'nt':
        candidate = exe.with_name('pythonw.exe')
        if candidate.exists():
            return str(candidate)
    return str(exe)


def launcher_argv() -> List[str]:
    return [python_for_launch(), str(LAUNCHER), '--autostart']


def _shell_line() -> str:
    return ' '.join(shlex.quote(part) for part in launcher_argv())


def _https_proxy_line() -> str:
    """有自签证书时顺带拉起 HTTPS 代理。

    浏览器只在安全上下文（HTTPS / localhost）里开放摄像头与麦克风，
    没有这层代理，人脸和声纹登录在局域网里会被直接禁掉。
    """
    if os.name == 'nt' or not TLS_CERT.exists():
        return ''
    argv = [
        python_for_launch(), str(HTTPS_PROXY),
        '--cert', str(TLS_CERT),
        '--key', str(TLS_KEY),
        '--port', str(HTTPS_PORT),
    ]
    log_dir = ROOT / 'logs'
    log_dir.mkdir(exist_ok=True)
    log = log_dir / 'https_proxy.log'
    return (' '.join(shlex.quote(str(part)) for part in argv)
            + f' >> {shlex.quote(str(log))} 2>&1 &')


# ----------------------------------------------------------------------
# 各平台路径
# ----------------------------------------------------------------------
def windows_startup_file() -> Path:
    appdata = os.environ.get('APPDATA', str(_home() / 'AppData' / 'Roaming'))
    return Path(appdata) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs' / 'Startup' / f'{NAME}.cmd'


def xdg_desktop_file() -> Path:
    return _home() / '.config' / 'autostart' / f'{APP_ID}.desktop'


def labwc_autostart_file() -> Path:
    return _home() / '.config' / 'labwc' / 'autostart'


def systemd_unit_file() -> Path:
    return _home() / '.config' / 'systemd' / 'user' / f'{APP_ID}.service'


def detect_method() -> str:
    """选一个最合适的自启方式，返回 ``windows|labwc|xdg|systemd|unsupported``。"""
    if os.name == 'nt':
        return 'windows'
    if sys.platform.startswith('linux'):
        if (labwc_autostart_file().parent.exists()
                or (Path('/usr/bin/labwc').exists() and not xdg_desktop_file().parent.exists())):
            return 'labwc'
        if os.environ.get('XDG_CURRENT_DESKTOP') or (Path('/usr/share/xsessions').exists()
                                                     or Path('/usr/share/wayland-sessions').exists()):
            return 'xdg'
        return 'systemd'
    return 'unsupported'


# ----------------------------------------------------------------------
# 读状态
# ----------------------------------------------------------------------
def _read(path: Path) -> str:
    try:
        return path.read_text(encoding='utf-8')
    except Exception:
        return ''


def status() -> Dict[str, object]:
    method = detect_method()
    enabled = False
    path = ''
    detail = ''
    if method == 'windows':
        path = str(windows_startup_file())
        enabled = windows_startup_file().exists()
    elif method == 'labwc':
        path = str(labwc_autostart_file())
        body = _read(labwc_autostart_file())
        has_block = BEGIN in body
        active_launch = False
        if has_block:
            # 只统计标记块内部「未被注释且实际执行 launch.py --autostart」的行：
            # 以前只查 BEGIN 标记在不在，导致行首加 # 注释掉后仍报 enabled=True，
            # 管理台开关显示开启、重启后终端却不会自启。
            for segment in body.split(BEGIN)[1:]:
                inner = segment.split(END, 1)[0] if END in segment else ''
                for raw_line in inner.splitlines():
                    line = raw_line.strip()
                    if line and not line.startswith('#') and 'launch.py' in line and '--autostart' in line:
                        active_launch = True
                        break
                if active_launch:
                    break
        enabled = bool(has_block and active_launch)
        if not has_block:
            detail = 'labwc 桌面自启脚本（未写入标记块）'
        elif active_launch:
            detail = 'labwc 桌面自启脚本'
        else:
            detail = 'labwc 自启块存在，但 launch.py --autostart 行被注释或缺失'
    elif method == 'xdg':
        path = str(xdg_desktop_file())
        enabled = xdg_desktop_file().exists()
        detail = 'XDG 桌面自启项'
    elif method == 'systemd':
        path = str(systemd_unit_file())
        if systemd_unit_file().exists():
            try:
                out = subprocess.run(['systemctl', '--user', 'is-enabled', f'{APP_ID}.service'],
                                     capture_output=True, text=True, timeout=8)
                enabled = out.stdout.strip() == 'enabled'
            except Exception:
                enabled = False
        detail = 'systemd 用户服务'
    return {
        'supported': method != 'unsupported',
        'method': method,
        'enabled': enabled,
        'path': path,
        'detail': detail,
        'platform': platform.platform(),
    }


# ----------------------------------------------------------------------
# 开关
# ----------------------------------------------------------------------
def _write_labwc_block() -> None:
    path = labwc_autostart_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = _read(path)

    lines = [f'{_shell_line()} &']
    proxy_line = _https_proxy_line()
    if proxy_line:
        lines.append(proxy_line)
    block = f'{BEGIN}\n' + '\n'.join(lines) + f'\n{END}\n'

    if BEGIN in body:
        # 已有块就原地替换，这样再次 enable 能补上/更新 HTTPS 代理行
        head, rest = body.split(BEGIN, 1)
        tail = rest.split(END, 1)[1] if END in rest else ''
        new_body = head + block + tail
    else:
        new_body = body + ('\n' if body and not body.endswith('\n') else '') + block

    path.write_text(new_body, encoding='utf-8')
    path.chmod(0o755)


def _write_systemd_unit() -> None:
    path = systemd_unit_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    env_lines = []
    if os.environ.get('DISPLAY'):
        env_lines.append(f'Environment=DISPLAY={os.environ["DISPLAY"]}')
    if os.environ.get('XAUTHORITY'):
        env_lines.append(f'Environment=XAUTHORITY={os.environ["XAUTHORITY"]}')
    unit = '\n'.join([
        '[Unit]',
        f'Description={NAME} 门禁终端（自启）',
        'After=graphical-session.target network-online.target',
        '',
        '[Service]',
        'Type=simple',
        f'WorkingDirectory={ROOT}',
        ' '.join(env_lines) if env_lines else 'Environment=PYTHONUNBUFFERED=1',
        f'ExecStart={python_for_launch()} {LAUNCHER} --autostart',
        'Restart=on-failure',
        'RestartSec=5',
        '',
        '[Install]',
        'WantedBy=default.target',
        '',
    ])
    path.write_text(unit, encoding='utf-8')


def enable() -> Dict[str, object]:
    method = detect_method()
    path = ''
    if method == 'windows':
        path = str(windows_startup_file())
        path_obj = Path(path)
        path_obj.parent.mkdir(parents=True, exist_ok=True)
        cmd = ' '.join([f'"{python_for_launch()}"', f'"{LAUNCHER}"', '--autostart'])
        path_obj.write_text(f'@echo off\r\nstart "" {cmd}\r\n', encoding='utf-8')
    elif method == 'labwc':
        _write_labwc_block()
        path = str(labwc_autostart_file())
    elif method == 'xdg':
        path = str(xdg_desktop_file())
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text('\n'.join([
            '[Desktop Entry]',
            'Type=Application',
            f'Name={NAME}',
            'Comment=Caos BioGuard 门禁终端自启',
            f'Exec={_shell_line()}',
            f'Path={ROOT}',
            'Terminal=false',
            'X-GNOME-Autostart-enabled=true',
            'Hidden=false',
            '',
        ]), encoding='utf-8')
    elif method == 'systemd':
        _write_systemd_unit()
        path = str(systemd_unit_file())
        try:
            subprocess.run(['systemctl', '--user', 'daemon-reload'], capture_output=True, timeout=15)
            subprocess.run(['systemctl', '--user', 'enable', '--now', f'{APP_ID}.service'],
                           capture_output=True, timeout=20)
            subprocess.run(['loginctl', 'enable-linger', os.environ.get('USER', '')],
                           capture_output=True, timeout=15)
        except Exception as exc:
            return {'ok': False, 'method': method, 'path': path, 'error': str(exc)}
    else:
        return {'ok': False, 'method': method, 'error': '当前平台不支持自动开机自启，请手动加入启动项'}
    return {'ok': True, 'method': method, 'path': path}


def disable() -> Dict[str, object]:
    method = detect_method()
    if method == 'windows':
        Path(windows_startup_file()).unlink(missing_ok=True)
        return {'ok': True, 'method': method}
    if method == 'labwc':
        path = labwc_autostart_file()
        body = _read(path)
        if BEGIN in body:
            lines = body.splitlines()
            out, skip = [], False
            for line in lines:
                if line.strip() == BEGIN:
                    skip = True
                    continue
                if line.strip() == END:
                    skip = False
                    continue
                if not skip:
                    out.append(line)
            path.write_text('\n'.join(out).rstrip() + '\n', encoding='utf-8')
        return {'ok': True, 'method': method}
    if method == 'xdg':
        Path(xdg_desktop_file()).unlink(missing_ok=True)
        return {'ok': True, 'method': method}
    if method == 'systemd':
        try:
            subprocess.run(['systemctl', '--user', 'disable', '--now', f'{APP_ID}.service'],
                           capture_output=True, timeout=20)
        except Exception:
            pass
        Path(systemd_unit_file()).unlink(missing_ok=True)
        try:
            subprocess.run(['systemctl', '--user', 'daemon-reload'], capture_output=True, timeout=15)
        except Exception:
            pass
        return {'ok': True, 'method': method}
    return {'ok': False, 'method': method, 'error': '当前平台不支持'}


if __name__ == '__main__':
    import json
    action = sys.argv[1] if len(sys.argv) > 1 else 'status'
    if action == 'enable':
        print(json.dumps(enable(), ensure_ascii=False, indent=2))
    elif action == 'disable':
        print(json.dumps(disable(), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
