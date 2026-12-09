"""一键部署/自检：Windows、Ubuntu、Debian、树莓派共用一份。

做的事情（都可以重复执行，幂等）：

1. 建运行期目录（dd/、sideUI/dd/、sideUI/face_images/、web_admin/uploads/、logs/）；
2. 补齐 config.ini 必需段（不覆盖已有值）：[UI]/[Camera]/[WebAdmin]/[Startup]/[Security]；
3. 检查依赖与模型是否就位，缺什么给出**对应平台**的安装命令；
4. ``--install-deps`` 时按 requirements 装依赖（用的是当前解释器，建议先建好 venv）；
5. ``--autostart`` 时写入开机自启（Windows 启动文件夹 / XDG / labwc / systemd）。

用法::

    python deploy/install.py                 # 只自检
    python deploy/install.py --install-deps  # 装依赖 + 自检
    python deploy/install.py --autostart     # 自检并开启开机自启
"""

from __future__ import annotations

import argparse
import platform
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from platform_utils import IS_LINUX, IS_WINDOWS, OS_FAMILY, ARCH_FAMILY  # noqa: E402

MODULES = [
    ('PySide6', 'PySide6'),
    ('cv2', 'opencv-python-headless'),
    ('numpy', 'numpy'),
    ('onnxruntime', 'onnxruntime'),
    ('insightface', 'insightface'),
    ('flask', 'flask'),
    ('waitress', 'waitress'),
]

DIRS = ('logs', 'dd', 'sideUI/dd', 'sideUI/face_images', 'web_admin/uploads')

CONFIG_TEMPLATE = """[UI]
theme = obsidian
app = terminal

[Deployment]
operation_mode = online
network_scope = lan
services = cloud,edge

[Camera]
backend = auto
index = 0
width = 1280
height = 720
color = auto
fourcc = MJPG

[Startup]
autostart = 0
force_fullscreen = 1

[WebAdmin]
host = 0.0.0.0
port = 6100
protocol = http

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
device_id = caos-terminal-01
secret =

[Security]
encryptionkey = {key}
flask_secret_key = {secret}
"""


def ensure_dirs() -> None:
    for rel in DIRS:
        (ROOT / rel).mkdir(parents=True, exist_ok=True)
    print(f'[ok] 目录已就绪：{", ".join(DIRS)}')


def ensure_config() -> None:
    import configparser

    path = ROOT / 'config.ini'
    parser = configparser.ConfigParser()
    parser.optionxform = str
    if path.exists():
        parser.read(path, encoding='utf-8')
    else:
        path.write_text(CONFIG_TEMPLATE.format(
            key=__import__('base64').b64encode(secrets.token_bytes(32)).decode(),
            secret=secrets.token_hex(32)), encoding='utf-8')
        parser.read(path, encoding='utf-8')
        print(f'[ok] 生成 {path.name}')

    changed = False
    defaults = {
        'UI': {'theme': 'obsidian', 'app': 'terminal'},
        'Camera': {'backend': 'auto', 'index': '0', 'width': '1280', 'height': '720',
                   'color': 'auto', 'fourcc': 'MJPG'},
        'Startup': {'autostart': '0', 'force_fullscreen': '1'},
        'WebAdmin': {'host': '0.0.0.0', 'port': '6100', 'protocol': 'http'},
        'Deployment': {'operation_mode': 'online', 'network_scope': 'lan', 'services': 'cloud,edge'},
        # 云边一体：端侧默认走本机回环访问同机管理服务，管理服务监听 0.0.0.0 对外
        'Sync': {'endpoint': 'http://127.0.0.1:6100/api/sync/events',
                 'device_id': 'caos-terminal-01', 'secret': ''},
    }
    for section, values in defaults.items():
        if not parser.has_section(section):
            parser.add_section(section)
            changed = True
        for key, value in values.items():
            if not parser.has_option(section, key):
                parser.set(section, key, value)
                changed = True

    if parser.has_section('Security'):
        if not parser.get('Security', 'encryptionkey', fallback=''):
            parser.set('Security', 'encryptionkey',
                       __import__('base64').b64encode(secrets.token_bytes(32)).decode())
            changed = True
        if not parser.get('Security', 'flask_secret_key', fallback=''):
            parser.set('Security', 'flask_secret_key', secrets.token_hex(32))
            changed = True
    else:
        parser.add_section('Security')
        parser.set('Security', 'encryptionkey',
                   __import__('base64').b64encode(secrets.token_bytes(32)).decode())
        parser.set('Security', 'flask_secret_key', secrets.token_hex(32))
        changed = True

    if parser.has_section('Sync') and not parser.get('Sync', 'secret', fallback=''):
        # 云边同机：服务端与端侧共用同一份 secret，首次安装生成并持久化
        parser.set('Sync', 'secret', secrets.token_hex(24))
        changed = True

    if changed:
        with open(path, 'w', encoding='utf-8') as fh:
            parser.write(fh)
        print('[ok] config.ini 已补齐缺失项')
    else:
        print('[ok] config.ini 无需改动')

    # 物理拆分：旧现场自动补 edge.ini / cloud.ini；已存在则不覆盖。
    try:
        from deploy.split_config import split
        split(path, ROOT / 'edge.ini', ROOT / 'cloud.ini', force=False)
    except SystemExit as exc:
        # 已拆分过的现场会走到这里，不是错误
        print(f'[ok] {exc}')


def check_deps() -> list:
    missing = []
    for module, package in MODULES:
        try:
            __import__(module)
        except Exception:
            missing.append(package)
    if missing:
        print(f'[!!] 缺少依赖：{", ".join(missing)}')
        if IS_WINDOWS:
            print('     修复：.\\.venv\\Scripts\\python.exe -m pip install -r requirements\\requirements-edge.txt '
                  '-r requirements\\requirements-web.txt')
        elif IS_LINUX:
            print('     修复：.venv/bin/pip install -r requirements/requirements-edge.txt '
                  '-r requirements/requirements-web.txt')
            print('     PySide6 在 aarch64 上没有 pip 轮子：apt install -y python3-pyside6.qtwidgets，'
                  '且 venv 需带 --system-site-packages')
    else:
        print('[ok] 依赖齐全')
    return missing


def check_models() -> None:
    model_dir = ROOT / 'models' / 'insightface' / 'buffalo_l'
    files = list(model_dir.glob('*.onnx')) if model_dir.exists() else []
    if len(files) >= 5:
        total = sum(f.stat().st_size for f in files) / 1024 / 1024
        print(f'[ok] 人脸模型就绪：{len(files)} 个文件 / {total:.0f}MB')
    else:
        print('[!!] 仓库内模型缺失，执行：git lfs install && git lfs pull')


def install_deps() -> None:
    reqs = ['requirements/requirements-edge.txt', 'requirements/requirements-web.txt']
    args = [sys.executable, '-m', 'pip', 'install', '-r', reqs[0], '-r', reqs[1]]
    print('[..] pip install -r requirements-edge.txt -r requirements-web.txt')
    subprocess.run(args, cwd=str(ROOT), check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description='Caos BioGuard 一键部署/自检')
    parser.add_argument('--install-deps', action='store_true', help='安装 Python 依赖')
    parser.add_argument('--autostart', action='store_true', help='开启开机自启')
    parser.add_argument('--no-autostart', action='store_true', help='关闭开机自启')
    args = parser.parse_args()

    print(f'[env] {OS_FAMILY.value}/{ARCH_FAMILY.value} · {platform.platform()}')
    print(f'[env] python={sys.executable}')

    ensure_dirs()
    ensure_config()
    if args.install_deps:
        install_deps()
    missing = check_deps()
    check_models()

    from autostart import disable, enable, status
    if args.autostart:
        result = enable()
        print(f'[autostart] {result}')
    elif args.no_autostart:
        print(f'[autostart] {disable()}')
    else:
        print(f'[autostart] {status()}')

    if missing:
        print('[warn] 依赖未齐，UI 可能起不来')
        return 1
    print('[done] 部署完成，启动：python deploy/launch.py')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

