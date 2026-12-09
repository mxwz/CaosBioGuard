"""云端侧边缘接入登记：设备第一次请求即进入待审批，审批后才允许同步。

只保存接入审批状态，不替代设备表；存放在云端本机的 sideUI/dd 下，
SQLite / MySQL 切换都不影响这张“门禁名单”。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Dict, List

_LOCK = threading.RLock()
_STATUSES = {'pending', 'approved', 'rejected'}


def _registry_path() -> Path:
    root = Path(__file__).resolve().parent.parent
    path = root / 'sideUI' / 'dd' / 'cloud_devices.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _load() -> Dict[str, dict]:
    path = _registry_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: Dict[str, dict]) -> None:
    path = _registry_path()
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def touch(device_id: str) -> str:
    """登记一次接入请求，返回当前审批状态；已有记录不会被重置。"""
    device_id = (device_id or '').strip()
    if not device_id:
        return 'pending'
    with _LOCK:
        data = _load()
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        item = data.get(device_id)
        if not item:
            item = {'device_id': device_id, 'status': 'pending',
                    'first_seen': now, 'last_seen': now}
            data[device_id] = item
        else:
            item['last_seen'] = now
        _save(data)
        status = str(item.get('status') or 'pending')
        return status if status in _STATUSES else 'pending'


def status(device_id: str) -> str:
    with _LOCK:
        item = _load().get((device_id or '').strip()) or {}
    value = str(item.get('status') or 'pending')
    return value if value in _STATUSES else 'pending'


def set_status(device_id: str, new_status: str) -> bool:
    if new_status not in _STATUSES:
        raise ValueError(f'unknown status: {new_status}')
    device_id = (device_id or '').strip()
    if not device_id:
        return False
    with _LOCK:
        data = _load()
        item = data.get(device_id) or {
            'device_id': device_id,
            'first_seen': time.strftime('%Y-%m-%d %H:%M:%S'),
        }
        item['status'] = new_status
        item['updated_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
        data[device_id] = item
        _save(data)
    return True


def all_devices() -> List[dict]:
    with _LOCK:
        data = _load()
    rows = list(data.values())
    rows.sort(key=lambda row: str(row.get('last_seen') or ''), reverse=True)
    return rows
