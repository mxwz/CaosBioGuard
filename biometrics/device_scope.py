"""生物特征与 NFC 卡「所属设备 / 使用范围」统一判定（云、边、现场终端共用纯函数）。

口径：
- ``device_scope='global'``（或未显式设置 ``device_scope`` 的历史模板）：所有设备与 Web 后台均可用，
  保证升级前已录入的特征不会因增加范围字段而突然失效。
- ``device_scope='devices'``：仅对 ``bound_devices`` 中列出的目标设备可用（支持 Kiosk/Sync 设备号别名归一）；
  ``bound_devices`` 为空时按安全失败关闭处理（谁都不放行，提示重新配置范围）。
- 特殊标识 ``WEB`` 表示 **Web 后台浏览器登录视角**：
  - Web 登录页刷脸/签名/声纹口令登录时，若模板是 ``devices`` 范围，则 ``bound_devices`` 必须包含 ``WEB``；
  - 现场终端核验时传本机真实设备号（``Kiosk`` / ``Sync`` 的 ``device_id`` 别名都可命中）。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

WEB_DEVICE_ID = 'WEB'
GLOBAL_SCOPE = 'global'
DEVICES_SCOPE = 'devices'


def normalize_scope(value: Any) -> str:
    s = str(value or '').strip().lower()
    return DEVICES_SCOPE if s in ('devices', 'device', 'specific', 'selected', 'partial') else GLOBAL_SCOPE


def normalize_bound_devices(values: Any, *, canonical: Optional[Any] = None) -> List[str]:
    if isinstance(values, str):
        values = [v.strip() for v in values.replace('|', ',').split(',') if v.strip()]
    out: List[str] = []
    for v in values or []:
        s = str(v or '').strip()
        if not s:
            continue
        if canonical is not None and s.upper() != WEB_DEVICE_ID:
            try:
                s = str(canonical(s) or s).strip() or s
            except Exception:
                pass
        if not any(s.upper() == x.upper() for x in out):
            out.append(s)
    return out


def scope_from_meta(meta: Optional[dict]) -> Tuple[str, List[str]]:
    m = meta if isinstance(meta, dict) else {}
    scope = normalize_scope(m.get('device_scope'))
    bound = normalize_bound_devices(m.get('bound_devices') or [])
    return scope, bound


def _canon(dev: str, aliases: Optional[Dict[str, str]]) -> str:
    d = str(dev or '').strip()
    if not d:
        return ''
    if aliases and d in aliases:
        return str(aliases[d] or d).strip()
    return d


def devices_equal(a: Any, b: Any, aliases: Optional[Dict[str, str]] = None) -> bool:
    da = _canon(str(a or ''), aliases)
    db_ = _canon(str(b or ''), aliases)
    if not da or not db_:
        return False
    return da == db_ or da.upper() == db_.upper()


def meta_allows_device(meta: Optional[dict], device_id: Optional[str],
                       aliases: Optional[Dict[str, str]] = None) -> bool:
    """判断模板 meta 是否允许在指定设备（``for_device``）上使用；``device_id`` 为空不限制。"""
    if not device_id:
        return True
    scope, bound = scope_from_meta(meta)
    if scope != DEVICES_SCOPE:
        return True
    if not bound:
        return False
    target = str(device_id or '').strip()
    if target.upper() == WEB_DEVICE_ID:
        return meta_allows_web_login(meta)
    for b in bound:
        if devices_equal(b, target, aliases):
            return True
    return False


def local_scope_allows(meta: Optional[dict], primary: str, aliases: Optional[Dict[str, str]] = None) -> bool:
    """现场终端本地设备范围判定：主编号或同映射别名（Kiosk / Sync device_id）任一命中即视为允许。"""
    if not primary:
        return True
    if meta_allows_device(meta, primary, aliases):
        return True
    p = str(primary).strip().upper()
    for k, v in (aliases or {}).items():
        if str(v or '').strip().upper() == p:
            if meta_allows_device(meta, k, aliases):
                return True
    return False


def meta_allows_web_login(meta: Optional[dict]) -> bool:
    """判断模板 meta 是否允许在 Web 后台登录使用。"""
    scope, bound = scope_from_meta(meta)
    if scope != DEVICES_SCOPE:
        return True
    return any(str(b).strip().upper() == WEB_DEVICE_ID for b in bound)


def scope_summary(meta: Optional[dict], aliases: Optional[Dict[str, str]] = None) -> dict:
    scope, bound = scope_from_meta(meta)
    if aliases:
        canon_bound: List[str] = []
        for b in bound:
            if b.upper() == WEB_DEVICE_ID:
                c = WEB_DEVICE_ID
            else:
                c = str(aliases.get(b, b))
            if not any(c.upper() == x.upper() for x in canon_bound):
                canon_bound.append(c)
        bound = canon_bound
    return {'device_scope': scope, 'bound_devices': bound}


def apply_scope_to_meta(meta: Optional[dict], scope: Any, bound_devices: Any,
                        canonical: Optional[Any] = None) -> Dict[str, Any]:
    """返回写入 ``device_scope`` / ``bound_devices`` 的新 meta 字典（不修改原对象）。"""
    out = dict(meta or {})
    sc = normalize_scope(scope)
    bd = normalize_bound_devices(bound_devices or [], canonical=canonical)
    out['device_scope'] = sc
    if sc == DEVICES_SCOPE:
        out['bound_devices'] = [b for b in bd]
    else:
        out.pop('bound_devices', None)
    return out


def local_device_context(config_manager: Any = None,
                         db_dir: Optional[str] = None) -> Tuple[str, Dict[str, str]]:
    """解析本机终端使用的 ``(主 device_id, 设备别名映射)``。

    树莓派上 Qt 终端常用 ``[Kiosk] device_id``，云端通信常用 ``[Sync] device_id``；
    把两者互映射，令配置在任一编号下命中即生效。
    """
    import configparser
    from pathlib import Path
    kiosk_dev = ''
    sync_dev = ''
    pairs = []
    if config_manager is not None:
        try:
            pairs.append((dict(config_manager.get_section('Kiosk') or {}),
                          dict(config_manager.get_section('Sync') or {})))
        except Exception:
            pass
    roots = []
    if db_dir:
        roots.append(Path(db_dir).resolve().parent)
    roots.append(Path(__file__).resolve().parents[1])
    seen = set()
    for r in roots:
        if str(r) in seen:
            continue
        seen.add(str(r))
        for fn in ('edge.ini', 'cloud.ini', 'config.ini'):
            p = r / fn
            if not p.exists():
                continue
            try:
                cp = configparser.ConfigParser()
                cp.read(str(p), encoding='utf-8')
                pairs.append((dict(cp['Kiosk']) if cp.has_section('Kiosk') else {},
                              dict(cp['Sync']) if cp.has_section('Sync') else {}))
            except Exception:
                continue
    aliases: Dict[str, str] = {}
    for ks, ss in pairs:
        k = str(ks.get('device_id') or '').strip()
        s = str(ss.get('device_id') or '').strip()
        if k and s and k != s:
            aliases.setdefault(k, s)
            aliases.setdefault(s, s)
        if not sync_dev and s:
            sync_dev = s
        if not kiosk_dev and k:
            kiosk_dev = k
    primary = sync_dev or kiosk_dev or 'admin'
    return primary, aliases


_BLACK_CACHE: Dict[Any, Tuple[float, bool]] = {}


def is_blacklisted_subject(subject: str, db_dir: Optional[str] = None,
                           config_manager: Any = None) -> bool:
    """现场门禁黑名单快速判定（0.5 秒缓存，供视频流每帧调用不拖慢识别）。"""
    import os
    import sqlite3
    import time
    from pathlib import Path
    subj = str(subject or '').strip()
    if not subj:
        return False
    base = Path(db_dir or (Path(db_dir_env()) if db_dir_env() else Path(__file__).resolve().parents[1]))
    dd = base if base.name == 'dd' else base / 'dd'
    key = (str(dd), subj)
    now = time.time()
    hit = _BLACK_CACHE.get(key)
    if hit and now - hit[0] < 0.5:
        return bool(hit[1])
    result = False
    try:
        bio_db = dd / 'biometrics.db'
        if bio_db.exists():
            c1 = sqlite3.connect(f'file:{bio_db}?mode=ro', uri=True, timeout=1.0)
            try:
                row = c1.execute(
                    'SELECT list_type FROM bio_subject_meta WHERE subject=?', (subj,)
                ).fetchone()
                if row and str(row[0] or '').lower() == 'black':
                    result = True
            except Exception:
                pass
            finally:
                c1.close()
        if not result:
            # 真实人脸镜像库在 <root>/sideUI/dd/records.db（app.py SQLITE_PATH），旧代码只查根 dd/records.db
            # 导致 0 字节的根 dd/records.db 掩盖了真实 faces 黑名单记录；这里同时覆盖 CAOS_DATA_DIR 配置。
            rec_cands = [
                dd / 'records.db',
                dd / 'face_records.db',
                dd.parent / 'sideUI' / 'dd' / 'records.db',
            ]
            env_data = os.environ.get('CAOS_DATA_DIR')
            if env_data:
                rec_cands.append(Path(env_data) / 'sideUI' / 'dd' / 'records.db')
            seen_rec = set()
            for rec in rec_cands:
                try:
                    rec_key = str(rec.resolve())
                except Exception:
                    rec_key = str(rec)
                if rec_key in seen_rec:
                    continue
                seen_rec.add(rec_key)
                if not rec.exists():
                    continue
                try:
                    c2 = sqlite3.connect(f'file:{rec}?mode=ro', uri=True, timeout=1.0)
                    try:
                        row = c2.execute(
                            "SELECT 1 FROM faces WHERE user_name=? AND lower(list_type)='black' LIMIT 1",
                            (subj,),
                        ).fetchone()
                        if row:
                            result = True
                    except Exception:
                        pass
                    finally:
                        c2.close()
                except Exception:
                    pass
                if result:
                    break
    except Exception:
        result = False
    if not result:
        try:
            import json
            rf = dd / 'admin_roles.json'
            if rf.exists():
                roles = json.loads(rf.read_text(encoding='utf-8'))
                r = roles.get(subj) if isinstance(roles, dict) else None
                if isinstance(r, dict) and str(r.get('list_type') or '').lower() == 'black':
                    result = True
        except Exception:
            pass
    _BLACK_CACHE[key] = (now, result)
    if len(_BLACK_CACHE) > 2048:
        _BLACK_CACHE.clear()
    return bool(result)


def db_dir_env() -> str:
    import os
    return os.environ.get('CAOS_BASE_DIR') or os.environ.get('CAOS_PROJECT_ROOT') or ''



def clear_scope_caches() -> None:
    """立即清空名单黑名单短缓存（本地库重载后调用，确保变更立即生效）。"""
    try:
        _BLACK_CACHE.clear()
    except Exception:
        pass
