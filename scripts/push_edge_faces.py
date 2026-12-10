"""把边缘端本地人脸库补推到云端（历史上只在端侧录入、云端看不到的模板）。

用法：
    .venv/bin/python scripts/push_edge_faces.py            # 全部补推
    .venv/bin/python scripts/push_edge_faces.py --name 杨海琦
    .venv/bin/python scripts/push_edge_faces.py --dry-run
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from biometrics import BioTemplateStore, CaptureRepository  # noqa: E402
from sideUI.cloud_sync import CloudSyncClient  # noqa: E402
from sideUI.kiosk.data import KioskConfig  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--name', default='', help='只推指定姓名')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    config = KioskConfig()
    client = CloudSyncClient(config)
    print(f'endpoint={client.endpoint()} enabled={client.enabled()} bound={client.bound()}')
    if not client.enabled():
        print('云端同步未启用，退出')
        return 1

    store = BioTemplateStore(str(ROOT / 'dd' / 'biometrics.db'), config_manager=config)
    captures = CaptureRepository(str(ROOT / 'dd' / 'capture_versions.db'), config_manager=config)

    failures = 0
    for name, template in store.gallery('face'):
        if args.name and name != args.name:
            continue
        embedding = template.arrays.get('embedding')
        if embedding is None:
            print(f'{name}: 模板里没有 embedding，跳过')
            failures += 1
            continue
        image = None
        try:
            cap = captures.active_any_device(name, 'face')
            if cap and cap.image_bytes:
                image = cv2.imdecode(np.frombuffer(cap.image_bytes, np.uint8), cv2.IMREAD_COLOR)
        except Exception as exc:  # noqa: BLE001
            print(f'{name}: 读取采集图失败（只推特征）：{exc}')
        if args.dry_run:
            print(f'{name}: 待推送 embedding={np.asarray(embedding).shape} image={"有" if image is not None else "无"}')
            continue
        ok, msg = client.push_face(name, np.asarray(embedding, dtype=np.float32),
                                   image=image, metadata={'source': 'edge_backfill'})
        print(f'{name}: {"OK" if ok else "FAIL"} {msg}')
        if not ok:
            failures += 1
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
