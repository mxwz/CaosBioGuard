"""把旧 config.ini 物理拆成 edge.ini / cloud.ini。

运行：
    python deploy/split_config.py            # 只补缺失文件
    python deploy/split_config.py --force    # 重新生成，旧文件先备份

拆分后：
- edge.ini：终端 UI、摄像头、Kiosk、部署、云边同步、设备身份；
- cloud.ini：Web 后台、MySQL/S3、模板/枚举、云端密钥。
"""

from __future__ import annotations

import argparse
import configparser
import shutil
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

EDGE_SECTIONS = [
    'General', 'Cloud', 'Security', 'Deployment', 'Kiosk', 'UI',
    'Camera', 'Fingerprint', 'Startup', 'Terminal', 'Sync', 'Identity',
]
CLOUD_EXCLUDE = {
    'Kiosk', 'UI', 'Camera', 'Fingerprint', 'Startup', 'Terminal', 'Sync', 'Identity',
}


def _copy_sections(source: configparser.ConfigParser,
                   target: configparser.ConfigParser,
                   sections: list[str]) -> None:
    for section in sections:
        if source.has_section(section):
            target[section] = dict(source.items(section))


def split(source_path: Path, edge_path: Path, cloud_path: Path,
          force: bool = False) -> None:
    if not source_path.exists():
        raise SystemExit(f'找不到源配置：{source_path}')
    if (edge_path.exists() or cloud_path.exists()) and not force:
        raise SystemExit('edge.ini/cloud.ini 已存在；要重新生成请加 --force')

    source = configparser.ConfigParser()
    source.read(source_path, encoding='utf-8')

    backup = ''
    if force and (edge_path.exists() or cloud_path.exists()):
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        for path in (edge_path, cloud_path):
            if path.exists():
                target = path.with_name(f'{path.stem}.{stamp}.bak')
                shutil.copy2(path, target)
                backup = str(target.parent)

    edge = configparser.ConfigParser()
    _copy_sections(source, edge, EDGE_SECTIONS)
    if edge.has_section('Security') and edge.has_option('Security', 'flask_secret_key'):
        edge.remove_option('Security', 'flask_secret_key')
    web_token = source.get('WebAdmin', 'token', fallback='')
    sync_token = source.get('Security', 'sync_token', fallback='')
    if not edge.has_section('Sync'):
        edge['Sync'] = {}
    if not edge.get('Sync', 'token', fallback=''):
        edge.set('Sync', 'token', sync_token or web_token)
    edge_path.write_text('', encoding='utf-8')
    with edge_path.open('w', encoding='utf-8') as fh:
        edge.write(fh)

    cloud = configparser.ConfigParser()
    for section in source.sections():
        if section not in CLOUD_EXCLUDE:
            cloud[section] = dict(source.items(section))
    # 云端同步接收也要校验同一个 secret；只保留密钥，不把 endpoint/device 带过去。
    if source.has_section('Sync'):
        keep = {key: value for key, value in source.items('Sync')
                if key in ('secret', 'hmac_secret')}
        if keep:
            cloud['Sync'] = keep
    cloud_path.write_text('', encoding='utf-8')
    with cloud_path.open('w', encoding='utf-8') as fh:
        cloud.write(fh)

    try:
        edge_path.chmod(0o600)
        cloud_path.chmod(0o600)
    except Exception:
        pass

    print(f'[split] 已生成 {edge_path.name} / {cloud_path.name}')
    if backup:
        print(f'[split] 旧文件备份在 {backup}')


def main() -> int:
    parser = argparse.ArgumentParser(description='拆分 CaosBioGuard 配置')
    parser.add_argument('--source', default=str(ROOT / 'config.ini'))
    parser.add_argument('--edge', default=str(ROOT / 'edge.ini'))
    parser.add_argument('--cloud', default=str(ROOT / 'cloud.ini'))
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    split(Path(args.source), Path(args.edge), Path(args.cloud), args.force)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
