"""统一启动器：一个进程拉起 Web 管理后台 + 端侧 UI（Windows/Ubuntu/Debian/树莓派通用）。

为什么要它：开机自启、现场一键启动、以及“关掉 UI 就把后台一起收掉”这三件事，
如果各写一套 .bat/.sh/systemd 就会分叉。这里只保留一份 Python 实现：

- ``[UI] app``：``terminal``（生产端一体机）或 ``kiosk``（演示/多模态工作台）；
- ``[WebAdmin] port``：后台端口，默认 6100，监听 0.0.0.0（非回环）；
- ``--ui web``：只起后台，用于纯服务器部署；
- 退出 UI 时自动结束后台子进程，避免残留占端口。

用法::

    python deploy/launch.py                # 按 config.ini 起 UI + 后台
    python deploy/launch.py --ui kiosk     # 临时切回 Kiosk
    python deploy/launch.py --ui web       # 只起后台
    python deploy/launch.py --no-web       # 只起 UI
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LOG_DIR = ROOT / 'logs'


def _port_open(port: int, host: str = '127.0.0.1', timeout: float = 0.4) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def _read_config():
    """只读两三个键，用标准库 configparser，避免启动器把 cv2/onnxruntime 拉起来。"""
    import configparser
    parser = configparser.ConfigParser()
    path = ROOT / 'config.ini'
    if path.exists():
        parser.read(path, encoding='utf-8')
    return parser


def _value(parser, section: str, key: str, default: str = '') -> str:
    try:
        return parser.get(section, key, fallback=default) or default
    except Exception:
        return default


def _ensure_dirs() -> None:
    for rel in ('logs', 'dd', 'sideUI/dd', 'sideUI/face_images', 'web_admin/uploads'):
        (ROOT / rel).mkdir(parents=True, exist_ok=True)


def start_web_admin(port: int) -> subprocess.Popen | None:
    """后台已在跑就不重复拉；返回子进程句柄，用于退出时回收。"""
    if _port_open(port):
        print(f'[launch] Web 后台已在 {port} 端口运行，跳过启动')
        return None
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = open(LOG_DIR / 'web_admin.log', 'a', encoding='utf-8', buffering=1)
    env = dict(os.environ)
    env.setdefault('FLASK_ENV', 'production')
    env['FLASK_PORT'] = str(port)
    env['PYTHONUNBUFFERED'] = '1'
    proc = subprocess.Popen([sys.executable, '-m', 'web_admin.app'], cwd=str(ROOT),
                            env=env, stdout=log, stderr=subprocess.STDOUT,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    # 等端口就绪，最多 20 秒；起不来也不阻塞 UI
    for _ in range(40):
        if _port_open(port):
            break
        if proc.poll() is not None:
            print('[launch] Web 后台启动失败，详见 logs/web_admin.log')
            break
        time.sleep(0.5)
    return proc


def stop_web_admin(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_ui(kind: str, skip_layout_chooser: bool = False) -> int:
    # 只有开机自启（无人值守）才跳过“首次布局选择”；手动/部署启动保留首启向导，
    # 否则新设备第一次上电永远见不到布局选择页。
    if skip_layout_chooser:
        os.environ.setdefault('CAOS_SKIP_LAYOUT_CHOOSER', '1')
    if kind == 'kiosk':
        from sideUI.kiosk.app import main as ui_main
        return ui_main()
    from sideUI.terminal.app import main as ui_main
    # 显式传空参数：自启时命令行里带的是本启动器的参数，不能漏给终端
    return ui_main([])


def main() -> int:
    parser = argparse.ArgumentParser(description='Caos BioGuard 统一启动器')
    parser.add_argument('--ui', choices=('terminal', 'kiosk', 'web'), default='',
                        help='覆盖 [UI] app；web 表示只起后台')
    parser.add_argument('--no-web', action='store_true', help='只起 UI，不起后台')
    parser.add_argument('--autostart', action='store_true', help='自启入口（日志标记）')
    args = parser.parse_args()

    os.chdir(ROOT)
    _ensure_dirs()

    config = _read_config()
    kind = (args.ui or _value(config, 'UI', 'app', 'terminal')).strip().lower()
    if kind not in ('terminal', 'kiosk', 'web'):
        kind = 'terminal'
    try:
        port = int(_value(config, 'WebAdmin', 'port', '6100'))
    except ValueError:
        port = 6100

    print(f'[launch] root={ROOT} ui={kind} port={port} autostart={args.autostart}')

    web_proc = None if (args.no_web or kind == 'web') else start_web_admin(port)
    if kind == 'web':
        start_web_admin(port)  # 前台语义：只起后台，等它结束
        return 0

    try:
        return run_ui(kind, skip_layout_chooser=bool(args.autostart))
    finally:
        stop_web_admin(web_proc)


if __name__ == '__main__':
    raise SystemExit(main())
