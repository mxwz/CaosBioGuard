"""云端管理员角色与登录特征钥匙。

超级管理员固定为内置账号 ``admin``；其他管理员只是角色文件里的一条记录。
安全口径（用户拍板）：认证必须朗读数字口令，禁止自由朗读声纹——因此后台登录
钥匙只支持「人脸」与「签名」（声纹仅以数字口令因子 ``voice_challenge`` 参与现场核验）。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_ADMIN_MODALITIES = ('face', 'signature')
_LOCK = threading.RLock()


def _role_path(base_dir: str) -> Path:
    return Path(base_dir) / 'dd' / 'admin_roles.json'


def _read(base_dir: str) -> Dict[str, dict]:
    path = _role_path(base_dir)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write(base_dir: str, data: Dict[str, dict]) -> None:
    path = _role_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def load_roles(base_dir: str) -> Dict[str, dict]:
    with _LOCK:
        return _read(base_dir)


def get_role(base_dir: str, name: str) -> Optional[dict]:
    name = str(name or '').strip()
    if not name:
        return None
    if name == 'admin':
        return {'is_admin': True, 'is_super': True,
                'login_modalities': list(DEFAULT_ADMIN_MODALITIES)}
    with _LOCK:
        role = _read(base_dir).get(name)
    if not isinstance(role, dict) or not role.get('is_admin'):
        return None
    allowed = [m for m in (role.get('login_modalities') or ['face'])
               if m in DEFAULT_ADMIN_MODALITIES]
    return {**role, 'is_admin': True, 'is_super': False,
            'login_modalities': allowed or ['face']}


def set_role(base_dir: str, name: str, login_modalities: List[str],
             extra: Optional[dict] = None) -> dict:
    name = str(name or '').strip()
    allowed = [m for m in (login_modalities or []) if m in DEFAULT_ADMIN_MODALITIES]
    if not name:
        raise ValueError('管理员姓名不能为空')
    if name == 'admin':
        return get_role(base_dir, name) or {}
    if not allowed:
        raise ValueError('至少选择一种可用于登录的特征')
    with _LOCK:
        data = _read(base_dir)
        data[name] = {
            'is_admin': True,
            'login_modalities': allowed,
            'updated_at': time.time(),
            **(extra or {}),
        }
        _write(base_dir, data)
    return get_role(base_dir, name) or {}


def remove_role(base_dir: str, name: str) -> None:
    name = str(name or '').strip()
    if not name or name == 'admin':
        return
    with _LOCK:
        data = _read(base_dir)
        if name in data:
            data.pop(name, None)
            _write(base_dir, data)


def any_admin_modalities(base_dir: str, names: Optional[List[str]] = None) -> List[str]:
    mods = set()
    roles = load_roles(base_dir)
    for name, role in roles.items():
        if names is not None and name not in names:
            continue
        if role.get('is_admin'):
            mods.update(m for m in (role.get('login_modalities') or ['face'])
                        if m in DEFAULT_ADMIN_MODALITIES)
    return [m for m in DEFAULT_ADMIN_MODALITIES if m in mods]
