"""云端管理员角色与登录特征钥匙。

超级管理员固定为内置账号 ``admin``；其他管理员只是角色文件里的一条记录。
安全口径（用户拍板）：认证必须朗读数字口令，禁止自由朗读声纹——因此后台登录
钥匙支持「人脸」「声纹·数字口令（voice_challenge）」「签名」；历史 ``voiceprint``
钥匙仅作归一映射到 ``voice_challenge``，自由朗读 ``login_type='voiceprint'`` 在
``/login`` 与 ``PolicyStore`` 中被硬拒绝，绝不会被当作有效登录方式执行。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_ADMIN_MODALITIES = ('face', 'voice_challenge', 'signature')
_LOCK = threading.RLock()


def normalize_login_modalities(login_modalities: Any,
                               fallback: Optional[List[str]] = None) -> List[str]:
    """把角色中的登录钥匙列表归一到受支持的钥匙键（旧 ``voiceprint`` 归一为 ``voice_challenge``）。"""
    if isinstance(login_modalities, str):
        login_modalities = [m.strip() for m in login_modalities.replace('|', ',').split(',') if m.strip()]
    raw = list(login_modalities or [])
    clean: List[str] = []
    for m in raw:
        key = 'voice_challenge' if str(m) == 'voiceprint' else str(m)
        if key in DEFAULT_ADMIN_MODALITIES and key not in clean:
            clean.append(key)
    if not clean and fallback is not None:
        return list(fallback)
    return clean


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
    raw_lm = role.get('login_modalities') if 'login_modalities' in role else ['face']
    allowed = normalize_login_modalities(raw_lm, fallback=None)
    return {**role, 'is_admin': True, 'is_super': False,
            'login_modalities': allowed}


def legacy_face_admin_modalities(base_dir: str) -> Dict[str, List[str]]:
    """兼容没有 admin_roles.json 的历史管理员：从人脸镜像 metadata 推断登录钥匙。

    旧边缘/云端回填的人脸记录只带 ``metadata.is_admin=true``，没有角色文件。
    这里统一复用同一套推断口径，避免登录放行、删除防自锁、会话守卫三处判断不一致。
    """
    import os
    import sqlite3

    out: Dict[str, List[str]] = {}
    candidates = [
        os.path.join(str(base_dir), 'sideUI', 'dd', 'records.db'),
        os.path.join(str(base_dir), 'dd', 'records.db'),
    ]
    for db_path in candidates:
        if not os.path.exists(db_path):
            continue
        try:
            conn = sqlite3.connect(db_path, timeout=3.0)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute('SELECT user_name, device_id, metadata FROM faces').fetchall()
            finally:
                conn.close()
        except Exception:
            continue
        for r in rows:
            name = str(r['user_name'] or '').strip()
            if not name or name == 'admin':
                continue
            try:
                meta = json.loads(r['metadata'] or '{}')
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}
            mods = set(out.get(name) or [])
            if meta.get('is_admin'):
                raw = meta.get('admin_modalities') or []
                if isinstance(raw, str):
                    raw = [m.strip() for m in raw.replace('|', ',').split(',') if m.strip()]
                got = normalize_login_modalities(raw)
                if got:
                    mods.update(got)
                else:
                    mods.add('face')
            elif str(r['device_id'] or '') == 'admin':
                mods.add('face')
            if mods:
                out[name] = [m for m in DEFAULT_ADMIN_MODALITIES if m in mods]
    return out


def get_role_or_legacy(base_dir: str, name: str) -> Optional[dict]:
    """读取角色；角色文件缺失时把历史人脸管理员按同口径合成角色返回。"""
    role = get_role(base_dir, name)
    if role is not None:
        return role
    if name == 'admin':
        return None
    mods = legacy_face_admin_modalities(base_dir).get(str(name or '').strip()) or []
    if mods:
        return {'is_admin': True, 'is_super': False, 'login_modalities': list(mods)}
    return None


def set_role(base_dir: str, name: str, login_modalities: List[str],
             extra: Optional[dict] = None, allow_empty: bool = False) -> dict:
    name = str(name or '').strip()
    allowed = normalize_login_modalities(login_modalities)
    if not name:
        raise ValueError('管理员姓名不能为空')
    if name == 'admin':
        return get_role(base_dir, name) or {}
    if not allowed and not allow_empty:
        raise ValueError('至少选择一种可用于登录的特征')
    with _LOCK:
        data = _read(base_dir)
        clean_extra = {k: v for k, v in (extra or {}).items()
                       if k not in ('login_modalities', 'is_admin')}
        data[name] = {
            'is_admin': True,
            'login_modalities': allowed,
            'updated_at': time.time(),
            **clean_extra,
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
            mods.update(normalize_login_modalities(role.get('login_modalities') or ['face']))
    return [m for m in DEFAULT_ADMIN_MODALITIES if m in mods]
