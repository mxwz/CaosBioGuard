"""把 443 端口的 HTTPS 代理装成系统服务（Linux / 树莓派，需要 root）。

为什么不直接在 ``https_proxy.py`` 里绑 443：1024 以下端口是特权端口，普通用户
绑不上，而把整个代理用 root 跑又没必要。这里借 systemd 的
``AmbientCapabilities=CAP_NET_BIND_SERVICE``，让服务仍以普通用户运行，只额外
拿到“绑定低端口”这一项能力。

和 ``autostart.py`` 里的 8443 用户态代理并存：8443 走桌面自启、不需要任何权限，
443 走系统服务、开机即起，两条入口都指向同一个后台，互为备份。

用法::

    sudo .venv/bin/python deploy/https_service.py install     # 安装并立即启动
    sudo .venv/bin/python deploy/https_service.py status      # 看状态
    sudo .venv/bin/python deploy/https_service.py uninstall   # 停用并删除
"""

from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVICE = 'caos-https'
UNIT_PATH = Path('/etc/systemd/system') / f'{SERVICE}.service'
PROXY = ROOT / 'deploy' / 'https_proxy.py'
DEFAULT_CERT = ROOT / 'dd' / 'tls' / 'cert.pem'
DEFAULT_KEY = ROOT / 'dd' / 'tls' / 'key.pem'


def _run(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def _service_user() -> str:
    user = os.environ.get('SUDO_USER') or getpass.getuser()
    if user in ('', 'root'):
        raise SystemExit('请用 sudo 从普通用户会话执行，服务不应以 root 运行')
    return user


def unit_text(port: int, cert: Path, key: Path) -> str:
    user = _service_user()
    return '\n'.join([
        '[Unit]',
        'Description=Caos BioGuard HTTPS 终止代理',
        f'Documentation=file://{ROOT}/README.md',
        'After=network-online.target',
        'Wants=network-online.target',
        '',
        '[Service]',
        'Type=simple',
        f'User={user}',
        f'WorkingDirectory={ROOT}',
        '# 只给"绑定 1024 以下端口"这一项能力，服务本体仍以普通用户运行',
        'AmbientCapabilities=CAP_NET_BIND_SERVICE',
        'CapabilityBoundingSet=CAP_NET_BIND_SERVICE',
        f'ExecStart={sys.executable} {PROXY} --port {port} --cert {cert} --key {key}',
        'Restart=on-failure',
        'RestartSec=3',
        '',
        '[Install]',
        'WantedBy=multi-user.target',
        '',
    ])


def install(port: int, cert: Path, key: Path) -> int:
    if os.geteuid() != 0:
        print('需要 root：sudo .venv/bin/python deploy/https_service.py install', file=sys.stderr)
        return 2
    for path in (cert, key):
        if not path.exists():
            print(f'缺少证书文件：{path}', file=sys.stderr)
            return 2

    UNIT_PATH.write_text(unit_text(port, cert, key), encoding='utf-8')
    UNIT_PATH.chmod(0o644)
    for cmd in (['systemctl', 'daemon-reload'],
                ['systemctl', 'enable', '--now', f'{SERVICE}.service']):
        code, out = _run(cmd)
        if code != 0:
            print(f'{" ".join(cmd)} 失败：{out}', file=sys.stderr)
            return 1

    code, active = _run(['systemctl', 'is-active', f'{SERVICE}.service'])
    code2, enabled = _run(['systemctl', 'is-enabled', f'{SERVICE}.service'])
    print(f'已安装 {UNIT_PATH}\n状态：{active} / {enabled}\n入口：https://<本机IP>:{port}')
    return 0


def uninstall() -> int:
    if os.geteuid() != 0:
        print('需要 root：sudo .venv/bin/python deploy/https_service.py uninstall', file=sys.stderr)
        return 2
    _run(['systemctl', 'disable', '--now', f'{SERVICE}.service'])
    UNIT_PATH.unlink(missing_ok=True)
    _run(['systemctl', 'daemon-reload'])
    print(f'已移除 {UNIT_PATH}')
    return 0


def status() -> int:
    print(f'单元文件：{UNIT_PATH}（{"存在" if UNIT_PATH.exists() else "不存在"}）')
    for label, cmd in (('运行', ['systemctl', 'is-active', f'{SERVICE}.service']),
                       ('自启', ['systemctl', 'is-enabled', f'{SERVICE}.service'])):
        code, out = _run(cmd)
        print(f'{label}：{out or "未知"}')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description='Caos BioGuard 443 HTTPS 代理系统服务')
    parser.add_argument('action', nargs='?', default='status', choices=['install', 'uninstall', 'status'])
    parser.add_argument('--port', type=int, default=443, help='监听端口，默认 443')
    parser.add_argument('--cert', default=str(DEFAULT_CERT), help='证书路径')
    parser.add_argument('--key', default=str(DEFAULT_KEY), help='私钥路径')
    args = parser.parse_args()

    if args.action == 'install':
        return install(args.port, Path(args.cert), Path(args.key))
    if args.action == 'uninstall':
        return uninstall()
    return status()


if __name__ == '__main__':
    raise SystemExit(main())