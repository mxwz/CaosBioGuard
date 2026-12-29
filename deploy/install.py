"""一键部署/自检：Windows、Ubuntu、Debian、树莓派共用一份。

做的事情（都可以重复执行，幂等）：

1. 建运行期目录（dd/、sideUI/dd/、sideUI/face_images/、web_admin/uploads/、logs/）；
2. 首次安装生成 edge.ini / cloud.ini（不再创建 config.ini）；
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
import configparser
import os
import platform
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


def ensure_dirs() -> None:
    for rel in DIRS:
        (ROOT / rel).mkdir(parents=True, exist_ok=True)
    print(f'[ok] 目录已就绪：{", ".join(DIRS)}')


def ensure_config() -> None:
    """首次安装直接生成 edge.ini / cloud.ini，不再创建 config.ini。"""
    from config_paths import (cloud_config_path, edge_config_path,
                              ensure_runtime_configs)

    ensure_runtime_configs()
    print(f'[ok] 配置已就绪：{edge_config_path().name} / {cloud_config_path().name}')


def _can_import(module_name: str) -> bool:
    try:
        __import__(module_name)
        return True
    except Exception:
        return False


def _local_ui_required() -> bool:
    """本机是否包含 edge（终端 UI）角色：纯云端 services=cloud 不强制 PySide6。"""
    env_services = (os.environ.get('CAOS_NODE_SERVICES') or '').strip()
    raw_services = env_services
    if not raw_services:
        try:
            from config_paths import node_config_path
            parser = configparser.ConfigParser(interpolation=None)
            cfg = node_config_path()
            if cfg.exists():
                parser.read(cfg, encoding='utf-8')
            raw_services = parser.get('Deployment', 'services', fallback='').strip()
        except Exception:
            raw_services = ''
    if not raw_services:
        return True  # 未生成配置时按默认同机 cloud,edge 保守要求 UI 依赖
    roles = {s.strip().lower() for s in raw_services.split(',') if s.strip()}
    return 'edge' in roles


def check_deps(require_ui: bool | None = None) -> list:
    if require_ui is None:
        require_ui = _local_ui_required()
    missing = []
    for module, package in MODULES:
        if module == 'PySide6' and not require_ui:
            continue
        if not _can_import(module):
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
        print(f'[ok] 依赖齐全（角色要求：{"含终端 UI" if require_ui else "纯云端后台"}）')
    return missing


def _git_origin_url() -> str:
    try:
        proc = subprocess.run(
            ['git', 'config', '--get', 'remote.origin.url'],
            cwd=str(ROOT), capture_output=True, text=True, timeout=5,
        )
        return (proc.stdout or '').strip()
    except Exception:
        return ''


def check_models(model_dir: Path | None = None) -> bool:
    """检查 buffalo_l 模型是否真实落盘（识别 131 字节 Git LFS 指针文件）。"""
    model_dir = Path(model_dir) if model_dir is not None else (ROOT / 'models' / 'insightface' / 'buffalo_l')
    files = sorted(model_dir.glob('*.onnx')) if model_dir.exists() else []
    abnormal = []
    for f in files:
        try:
            size = f.stat().st_size
            with f.open('rb') as fh:
                head = fh.read(64)
        except OSError:
            abnormal.append(f.name)
            continue
        # buffalo_l 最小的真实模型也超过 1MB；LFS 指针固定为百余字节文本。
        if size < 100_000 or head.startswith(b'version https://git-lfs'):
            abnormal.append(f.name)
    if len(files) >= 5 and not abnormal:
        total = sum(f.stat().st_size for f in files) / 1024 / 1024
        print(f'[ok] 人脸模型就绪：{len(files)} 个文件 / {total:.0f}MB')
        return True

    if abnormal:
        print(f'[!!] 人脸模型仍是 Git LFS 指针或文件损坏（异常 {len(abnormal)}/{len(files)} 个，如 {", ".join(abnormal[:3])}）')
        if 'gitee.com' in _git_origin_url():
            print('     注意：当前 origin 是 Gitee，Gitee 免费仓库不支持 Git LFS 模型下载（git lfs pull 会报 denied）！')
            print('     方案 A（有 GitHub 网络/代理）：git lfs pull https://github.com/mxwz/CaosBioGuard.git main')
            print('     方案 B（国内直连最稳）：从已部署好的机器直接拷贝整个 models/ 目录覆盖本仓库 models/')
        else:
            print('     修复：git lfs install && git lfs pull（模型约 333MB；国内直连慢时可从已部署机器拷贝 models/ 目录）')
    else:
        print('[!!] 仓库内人脸模型缺失，执行：git lfs install && git lfs pull')
    return False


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
    models_ok = check_models()

    from autostart import disable, enable, status
    if args.autostart:
        result = enable()
        print(f'[autostart] {result}')
    elif args.no_autostart:
        print(f'[autostart] {disable()}')
    else:
        print(f'[autostart] {status()}')

    if missing or not models_ok:
        print('[warn] 依赖或人脸模型未就绪，请按上方提示补齐后再启动')
        return 1
    print('[done] 部署完成，启动：python deploy/launch.py')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

