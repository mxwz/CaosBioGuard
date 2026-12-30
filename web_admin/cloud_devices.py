"""云端侧边缘接入审批名单。

状态是单值，一台设备同一时间只能处于一种名单：
- pending  待审批
- approved 白名单（允许同步）
- silent   静默名单（拒绝后 24 小时，到期自动回到 pending）
- blocked  黑名单（需人工移出，才能重新申请）

稳定身份是 ``uid``，``device_id`` 只是显示名/设备标签；改标签不换审批，
改 uid 才等于换了一台设备，需要重新审批。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

_LOCK = threading.RLock()
_STATUSES = {'pending', 'approved', 'silent', 'blocked'}
SILENT_SECONDS = 24 * 3600


def _registry_path() -> Path:
    root = Path(__file__).resolve().parent.parent
    override = (os.environ.get('CAOS_CLOUD_DEVICES_FILE') or '').strip()
    if override:
        path = Path(override).expanduser().resolve()
    else:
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


def _stamp(ts: float | None = None) -> str:
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts or time.time()))


def _normalize(item: dict, now: float | None = None) -> bool:
    """修正旧状态、处理静默到期；返回是否有改动。"""
    changed = False
    now = now or time.time()
    status = str(item.get('status') or 'pending').lower()
    if status == 'rejected':  # 旧版本把“拒绝”写成 rejected
        status = 'silent'
        item['status'] = status
        item.setdefault('silent_until', now + SILENT_SECONDS)
        changed = True
    if status == 'silent':
        try:
            until = float(item.get('silent_until') or 0)
        except (TypeError, ValueError):
            until = 0
        if until <= now:
            item['status'] = 'pending'
            item.pop('silent_until', None)
            changed = True
    elif status not in _STATUSES:
        item['status'] = 'pending'
        changed = True
    return changed


def touch(device_id: str, uid: str = '', pubkey: str = '',
          hardware: str = '', board: str = '') -> str:
    """登记一次接入请求，返回当前审批状态；不会重置已批准的名单。

    uid 是稳定身份；旧数据没有 uid 时用 device_id 当 key。若同一 device_id
    下已有审批记录、现在第一次带 uid 请求，则把旧记录迁到 uid 上，避免
    升级后要求所有边缘重新审批。
    """
    device_id = (device_id or '').strip()
    uid = (uid or '').strip()
    key = uid or device_id
    if not key:
        return 'pending'
    with _LOCK:
        data = _load()
        now = time.time()
        dirty = False
        item = data.get(key)
        if item is None and uid and device_id:
            legacy = data.get(device_id)
            if legacy and str(legacy.get('status')) in _STATUSES:
                item = legacy
                item['uid'] = uid
                item['key'] = key
                data[key] = item
                data.pop(device_id, None)
                dirty = True
        if item is None:
            item = {
                'key': key,
                'uid': uid,
                'device_id': device_id or key,
                'status': 'pending',
                'first_seen': _stamp(now),
                'last_seen': _stamp(now),
                'last_seen_ts': now,
            }
            data[key] = item
            dirty = True
        else:
            last_ts = float(item.get('last_seen_ts') or 0)
            if now - last_ts >= 60.0 or 'last_seen_ts' not in item:
                item['last_seen'] = _stamp(now)
                item['last_seen_ts'] = now
                dirty = True
            # 未显式传新标签时（device_id 回落成 uid），绝不把已绑定的标签覆盖成 uid 串
            if device_id and not (uid and device_id == uid and item.get('device_id') and item['device_id'] != uid):
                if item.get('device_id') != device_id:
                    item['device_id'] = device_id
                    dirty = True
            if uid and item.get('uid') != uid:
                item['uid'] = uid
                dirty = True
        if pubkey and not item.get('pubkey'):
            item['pubkey'] = pubkey
            dirty = True
        if hardware and not item.get('hardware'):
            item['hardware'] = hardware
            dirty = True
        # 已批准的老记录不在 touch 里补主板哈希，避免未验签的请求先绑定；
        # 首次验签通过后由 app._device_access 调 set_board 补。
        if board and not item.get('board') and str(item.get('status')) != 'approved':
            item['board'] = board
            dirty = True
        if _normalize(item, now):
            dirty = True
        if dirty:
            _save(data)
        status = str(item.get('status') or 'pending')
        return status if status in _STATUSES else 'pending'


def set_board(key: str, board: str) -> bool:
    """只允许在设备签名验签通过后补记主板哈希。"""
    key = (key or '').strip()
    board = (board or '').strip()
    if not key or not board:
        return False
    with _LOCK:
        data = _load()
        item = data.get(key)
        if not item:
            return False
        item['board'] = board
        item['updated_at'] = _stamp()
        _save(data)
    return True


def update_hardware(key: str, hardware: str, *,
                    aliases: Optional[List[str]] = None,
                    board: Optional[str] = None) -> bool:
    """硬件指纹 v2 无感迁移：把旧指纹与签名声明的历史指纹并入 ``hardware_aliases`` 后落盘新指纹。

    幂等、原子写盘（新值与已存一致且无新增别名/board 时不写盘），返回是否实际写入。
    """
    key = (key or '').strip()
    hardware = (hardware or '').strip()
    if not key or not hardware:
        return False
    with _LOCK:
        data = _load()
        item = data.get(key)
        if not item:
            return False
        cur_hw = str(item.get('hardware') or '').strip()
        hist: List[str] = []
        merged = (list(item.get('hardware_aliases') or [])
                  + ([cur_hw] if cur_hw else [])
                  + list(aliases or []))
        for h in merged:
            hs = str(h or '').strip()
            if hs and hs != hardware and hs not in hist:
                hist.append(hs)
        hist = hist[-12:]
        need_board = bool(board and not item.get('board'))
        if cur_hw == hardware and list(item.get('hardware_aliases') or []) == hist and not need_board:
            return False
        item['hardware'] = hardware
        item['hardware_aliases'] = hist
        if need_board:
            item['board'] = board
        item['updated_at'] = _stamp()
        _save(data)
    return True


def status(device_id: str, uid: str = '') -> str:
    key = (uid or device_id or '').strip()
    if not key:
        return 'pending'
    with _LOCK:
        item = _load().get(key)
        if item is None and uid and device_id:
            item = _load().get(device_id)
    if not item:
        return 'pending'
    _normalize(item)
    value = str(item.get('status') or 'pending')
    return value if value in _STATUSES else 'pending'


def get(key: str) -> dict:
    with _LOCK:
        item = _load().get((key or '').strip())
    return dict(item) if item else {}


def set_status(key: str, new_status: str, silent_seconds: int = SILENT_SECONDS) -> bool:
    """设置单一名单状态；白/黑互斥由单值状态天然保证。"""
    if new_status not in _STATUSES:
        raise ValueError(f'unknown status: {new_status}')
    key = (key or '').strip()
    if not key:
        return False
    with _LOCK:
        data = _load()
        item = data.get(key) or {
            'key': key,
            'uid': key,
            'device_id': key,
            'first_seen': _stamp(),
        }
        item['status'] = new_status
        item['updated_at'] = _stamp()
        if new_status == 'silent':
            item['silent_until'] = time.time() + max(0, int(silent_seconds))
        else:
            item.pop('silent_until', None)
        data[key] = item
        _save(data)
    return True


def release(key: str) -> bool:
    """移出白/黑/静默名单，回到待审批；用于“移出后重新申请”。"""
    return set_status(key, 'pending')


def all_devices() -> List[dict]:
    with _LOCK:
        data = _load()
        changed = False
        for key, item in data.items():
            item.setdefault('key', key)
            item.setdefault('device_id', key)
            changed = _normalize(item) or changed
        if changed:
            _save(data)
    rows = list(data.values())
    for item in rows:
        until = item.get('silent_until')
        if until:
            try:
                item['silent_until_text'] = _stamp(float(until))
            except (TypeError, ValueError):
                item['silent_until_text'] = ''
        pubkey = str(item.get('pubkey') or '')
        item['pubkey_short'] = pubkey[:16] + '…' if len(pubkey) > 16 else pubkey
        item['hardware_short'] = str(item.get('hardware') or '')[:16]
        item['board_short'] = str(item.get('board') or '')[:16]
    rows.sort(key=lambda row: str(row.get('last_seen') or ''), reverse=True)
    return rows


def by_status(status: str) -> List[dict]:
    """按名单取设备：pending / approved(白) / blocked(黑) / silent(静默)。"""
    want = (status or 'pending').strip().lower()
    return [row for row in all_devices() if str(row.get('status')) == want]

