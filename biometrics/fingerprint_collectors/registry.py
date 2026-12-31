"""指纹采集器注册表（拔插式采集器架构核心）。

存储位置（唯一权威源）：**edge.ini 的 [Fingerprint] 段**
- ``collectors``：JSON 数组，每项 ``{id, name, driver_id, device_key, params, created_at}``；
- ``selected``：当前选用的采集器 id（空 = 自动模式：优先第一台在线的已注册采集器，
  否则第一台在线设备）。

为什么直接读写 edge.ini 而不是某个进程的 config_manager：
Qt 终端读 edge.ini，而本机 Web 子进程读 cloud.ini；云端请求经边缘 HTTP 服务落到本模块，
如果写进 cloud.ini，终端采集时根本看不到。直接原子写 edge.ini 后，两个进程读到的
永远是同一份采集器配置（终端在展示管理台卡片前会 ``config.reload()``）。

安全约束：
- 仅接受已加载驱动白名单里的 driver_id；
- 参数按驱动 schema 白名单过滤并做范围钳制；
- 名称/设备 key 限长、去除控制字符；
- 插件驱动只能来自仓库受控目录 ``plugins/fingerprint_collectors`` /
  ``custom_plugins/fingerprint_collectors`` 的本地 .py，不提供任何 HTTP 上传代码入口。
"""

from __future__ import annotations

import configparser
import hashlib
import importlib.util
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .base import (
    MAX_COLLECTORS,
    MAX_KEY_LEN,
    MAX_NAME_LEN,
    CollectorDevice,
    CollectorDriver,
)

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LOCK = threading.RLock()
_DRIVERS_LOCK = threading.RLock()
_DRIVERS: Dict[str, CollectorDriver] = {}
_LOADED = False
_ID_RE = re.compile(r'^[A-Za-z0-9_\-]{4,40}$')
_CTRL_RE = re.compile(r'[\x00-\x1f\x7f]')


# ---------------------------------------------------------------------------
# 驱动注册
# ---------------------------------------------------------------------------
def register_driver(driver: CollectorDriver, *, replace: bool = False) -> None:
    did = str(getattr(driver, 'driver_id', '') or '').strip()
    if not did or not re.match(r'^[a-z0-9_]{2,40}$', did):
        raise ValueError(f'驱动 driver_id 非法：{did!r}')
    if not getattr(driver, 'display_name', ''):
        raise ValueError(f'驱动 {did} 缺少 display_name')
    with _DRIVERS_LOCK:
        if did in _DRIVERS and not replace:
            raise ValueError(f'驱动 {did} 已注册')
        _DRIVERS[did] = driver


def get_driver(driver_id: str) -> Optional[CollectorDriver]:
    ensure_loaded()
    return _DRIVERS.get(str(driver_id or '').strip())


def list_drivers() -> List[CollectorDriver]:
    ensure_loaded()
    return list(_DRIVERS.values())


def _discover_directory(folder: Path, loaded_files: set) -> None:
    if not folder.is_dir():
        return
    try:
        entries = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix == '.py'
                         and not p.name.startswith('_'))
    except Exception:
        return
    for path in entries[:20]:
        key = str(path.resolve())
        if key in loaded_files:
            continue
        loaded_files.add(key)
        mod_name = f'caos_fp_driver_{hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]}'
        try:
            spec = importlib.util.spec_from_file_location(mod_name, str(path))
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)
            register = getattr(module, 'register', None)
            if callable(register):
                register(sys.modules[__name__])
            for cls in getattr(module, 'DRIVERS', ()) or ():
                drv = cls() if isinstance(cls, type) else cls
                if isinstance(drv, CollectorDriver) and drv.driver_id not in _DRIVERS:
                    register_driver(drv)
        except Exception as exc:  # noqa: BLE001
            logger.warning('加载指纹采集器驱动插件失败 %s: %s', path.name, exc)


def ensure_loaded() -> None:
    """首次调用时注册内置驱动并扫描受控插件目录。"""
    global _LOADED
    if _LOADED:
        return
    with _DRIVERS_LOCK:
        if _LOADED:
            return
        try:
            from .zkteco_live20r import ZKTecoLive20RDriver
            register_driver(ZKTecoLive20RDriver(), replace=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning('注册内置 ZKTeco 指纹驱动失败：%s', exc)
        loaded: set = set()
        _discover_directory(_REPO_ROOT / 'plugins' / 'fingerprint_collectors', loaded)
        _discover_directory(_REPO_ROOT / 'custom_plugins' / 'fingerprint_collectors', loaded)
        _LOADED = True


def reload_plugins() -> None:
    """测试/热加载用：清空已加载标记，下次调用重新扫描插件目录。"""
    global _LOADED
    with _DRIVERS_LOCK:
        _LOADED = False


# ---------------------------------------------------------------------------
# edge.ini [Fingerprint] 读写（原子替换）
# ---------------------------------------------------------------------------
def _config_path() -> Path:
    env = os.environ.get('CAOS_EDGE_CONFIG', '').strip()
    if env:
        return Path(env)
    try:
        from config_paths import edge_config_path
        return Path(edge_config_path())
    except Exception:
        return _REPO_ROOT / 'edge.ini'


def _clean_text(value: Any, max_len: int, default: str = '') -> str:
    s = _CTRL_RE.sub('', str(value if value is not None else '')).strip()
    if len(s) > max_len:
        s = s[:max_len].strip()
    return s or default


def _new_id(driver_id: str, device_key: str) -> str:
    digest = hashlib.sha1(f'{driver_id}|{device_key}'.encode('utf-8')).hexdigest()[:10]
    return f'fp_{digest}'


def _default_params(driver_id: str) -> Dict[str, Any]:
    drv = get_driver(driver_id)
    return drv.normalize_params({}) if drv is not None else {}


def _read_raw() -> Tuple[List[Dict[str, Any]], str]:
    path = _config_path()
    parser = configparser.ConfigParser(interpolation=None)
    try:
        if path.exists():
            parser.read(str(path), encoding='utf-8')
    except Exception:
        return [], ''
    if not parser.has_section('Fingerprint'):
        return [], ''
    sec = parser['Fingerprint']
    try:
        raw = json.loads(sec.get('collectors', '[]') or '[]')
    except Exception:
        raw = []
    if not isinstance(raw, list):
        raw = []
    collectors: List[Dict[str, Any]] = []
    seen_ids = set()
    for item in raw[:MAX_COLLECTORS * 2]:
        if not isinstance(item, dict):
            continue
        driver_id = _clean_text(item.get('driver_id'), 40).lower()
        device_key = _clean_text(item.get('device_key'), MAX_KEY_LEN)
        if not driver_id or not device_key:
            continue
        cid = _clean_text(item.get('id'), 40)
        if not _ID_RE.match(cid) or cid in seen_ids:
            cid = _new_id(driver_id, device_key)
            base = cid
            n = 1
            while cid in seen_ids:
                cid = f'{base}_{n}'
                n += 1
        seen_ids.add(cid)
        name = _clean_text(item.get('name'), MAX_NAME_LEN, device_key)
        drv = _DRIVERS.get(driver_id)
        params = drv.normalize_params(item.get('params')) if drv is not None else {}
        try:
            created_at = int(item.get('created_at') or 0)
        except (TypeError, ValueError):
            created_at = 0
        collectors.append({
            'id': cid,
            'name': name,
            'driver_id': driver_id,
            'device_key': device_key,
            'params': params,
            'created_at': created_at,
        })
        if len(collectors) >= MAX_COLLECTORS:
            break
    selected = _clean_text(sec.get('selected', ''), 40)
    return collectors, selected


def _write_raw(collectors: List[Dict[str, Any]], selected: str) -> None:
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    parser = configparser.ConfigParser(interpolation=None)
    if path.exists():
        try:
            parser.read(str(path), encoding='utf-8')
        except Exception as exc:
            # 绝不把解析失败的 edge.ini 当成空文件重写，否则会丢掉其它段配置
            raise RuntimeError(f'edge.ini 解析失败，已拒绝覆盖：{exc}') from exc
    if not parser.has_section('Fingerprint'):
        parser.add_section('Fingerprint')
    parser['Fingerprint']['collectors'] = json.dumps(collectors, ensure_ascii=False, separators=(',', ':'))
    parser['Fingerprint']['selected'] = str(selected or '')
    mode = None
    if path.exists():
        try:
            mode = os.stat(str(path)).st_mode & 0o777
        except OSError:
            mode = None
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    try:
        with open(tmp, 'w', encoding='utf-8') as fh:
            parser.write(fh)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if mode is not None and os.name != 'nt':
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _load_state() -> Tuple[List[Dict[str, Any]], str]:
    ensure_loaded()
    with _LOCK:
        return _read_raw()


# ---------------------------------------------------------------------------
# 探测与解析
# ---------------------------------------------------------------------------
def probe_devices_all(force: bool = False) -> List[Tuple[CollectorDriver, List[CollectorDevice]]]:
    ensure_loaded()
    if force:
        try:
            from biometrics import hardware as hw
            hw.clear_probe_cache()
        except Exception:
            pass
    out: List[Tuple[CollectorDriver, List[CollectorDevice]]] = []
    for drv in list_drivers():
        try:
            devs = drv.probe_devices() or []
        except Exception as exc:  # noqa: BLE001
            logger.warning('指纹采集器驱动 %s 探测失败：%s', drv.driver_id, exc)
            devs = []
        clean: List[CollectorDevice] = []
        for dev in devs:
            if not isinstance(dev, CollectorDevice):
                continue
            if not dev.key or dev.driver_id != drv.driver_id:
                continue
            clean.append(dev)
        out.append((drv, clean))
    return out


def _find_device(probes, driver_id: str, device_key: str) -> Optional[CollectorDevice]:
    for drv, devs in probes:
        if drv.driver_id != driver_id:
            continue
        for dev in devs:
            if dev.key == device_key:
                return dev
    return None


def resolve_active(*, force: bool = False,
                   probes: Optional[List[Tuple[CollectorDriver, List[CollectorDevice]]]] = None
                   ) -> Dict[str, Any]:
    """解析当前生效的采集器。

    返回 ``{'ok', 'reason', 'collector', 'driver', 'device', 'source'}``。
    - 选了采集器（selected 非空）：严格匹配该采集器 + 对应设备在线，离线不偷偷换别的；
    - 未选用：第一台在线的已注册采集器，否则第一台在线的已探测设备（自动模式）。
    """
    collectors, selected = _load_state()
    if probes is None:
        probes = probe_devices_all(force=force)

    def _fail(reason: str, code: str = 'no_device') -> Dict[str, Any]:
        return {'ok': False, 'reason': reason, 'code': code, 'collector': None,
                'driver': None, 'device': None, 'source': ''}

    if selected:
        coll = next((c for c in collectors if c['id'] == selected), None)
        if coll is None:
            return _fail('已选用的采集器配置不存在（可能已被删除），请重新选用或取消选用',
                         'selected_missing')
        drv = _DRIVERS.get(coll['driver_id'])
        if drv is None:
            return _fail(f'采集器“{coll["name"]}”的驱动 {coll["driver_id"]} 未安装', 'driver_missing')
        dev = _find_device(probes, coll['driver_id'], coll['device_key'])
        if dev is None:
            return _fail(f'已选用的采集器“{coll["name"]}”当前离线或未插入（请插回该采集器，或改选其他采集器）',
                         'selected_offline')
        if not dev.online:
            return _fail(f'已选用的采集器“{coll["name"]}”当前离线或不可用：{dev.detail or "设备未就绪"}',
                         'selected_offline')
        return {'ok': True, 'reason': '', 'code': '', 'collector': dict(coll), 'driver': drv,
                'device': dev, 'source': 'selected'}

    # 未选用：先看已注册的采集器有没有在线的
    for coll in collectors:
        drv = _DRIVERS.get(coll['driver_id'])
        if drv is None:
            continue
        dev = _find_device(probes, coll['driver_id'], coll['device_key'])
        if dev is not None and dev.online:
            return {'ok': True, 'reason': '', 'code': '', 'collector': dict(coll), 'driver': drv,
                    'device': dev, 'source': 'registered_auto'}
    # 再自动取第一台在线设备（即插即用，无需先注册）
    offline_note = ''
    for drv, devs in probes:
        for dev in devs:
            if dev.online:
                synth = {
                    'id': '', 'name': dev.name, 'driver_id': drv.driver_id,
                    'device_key': dev.key, 'params': drv.normalize_params({}),
                    'created_at': 0, 'synthetic': True,
                }
                return {'ok': True, 'reason': '', 'code': '', 'collector': synth, 'driver': drv,
                        'device': dev, 'source': 'auto'}
            if not offline_note and dev.detail:
                offline_note = f'（{dev.name}：{dev.detail}）'
    if offline_note:
        return _fail(f'发现指纹采集器但当前不可用{offline_note}')
    return _fail('未检测到可用的指纹采集器（ZKTeco Live 20R / Live 10R 等已注册驱动均未发现在线设备）')


def snapshot(force: bool = False) -> Dict[str, Any]:
    """给 Web / 终端管理台的一站式状态快照。"""
    ensure_loaded()
    collectors, selected = _load_state()
    probes = probe_devices_all(force=force)
    active = resolve_active(probes=probes)
    active_coll = active.get('collector') or {}
    active_dev = active.get('device')
    active_id = str(active_coll.get('id') or '')
    active_key = str(active_coll.get('device_key') or '')

    reg_by_dev: Dict[Tuple[str, str], Dict[str, Any]] = {
        (c['driver_id'], c['device_key']): c for c in collectors
    }

    drivers_payload = []
    for drv in list_drivers():
        try:
            ready, ready_reason = drv.ready()
        except Exception as exc:  # noqa: BLE001
            ready, ready_reason = False, f'驱动自检异常：{exc}'
        drivers_payload.append({
            'driver_id': drv.driver_id,
            'display_name': drv.display_name,
            'vendor': drv.vendor,
            'description': drv.description,
            'ready': bool(ready),
            'ready_reason': str(ready_reason or ''),
            'params': drv.param_schema(),
        })

    devices_payload: List[Dict[str, Any]] = []
    seen_keys = set()
    for drv, devs in probes:
        for dev in devs:
            uk = (drv.driver_id, dev.key)
            if uk in seen_keys:
                continue
            seen_keys.add(uk)
            reg = reg_by_dev.get(uk)
            is_active = bool(active.get('ok') and active_dev is not None
                             and drv.driver_id == active_coll.get('driver_id')
                             and dev.key == active_key)
            d = dev.to_dict()
            d.update({
                'registered_id': reg['id'] if reg else '',
                'registered_name': reg['name'] if reg else '',
                'active': is_active,
            })
            devices_payload.append(d)

    registered_payload: List[Dict[str, Any]] = []
    for coll in collectors:
        drv = _DRIVERS.get(coll['driver_id'])
        dev = _find_device(probes, coll['driver_id'], coll['device_key'])
        online = bool(dev is not None and dev.online)
        is_active = bool(active.get('ok') and active_id and coll['id'] == active_id)
        item = dict(coll)
        item.update({
            'driver_name': drv.display_name if drv is not None else coll['driver_id'],
            'driver_ready': bool(drv.ready()[0]) if drv is not None else False,
            'online': online,
            'active': is_active,
            'device': dev.to_dict() if dev is not None else None,
            'detail': (dev.detail if dev is not None else '未检测到该设备（可能已拔出）'),
        })
        registered_payload.append(item)

    active_payload = {
        'ok': bool(active.get('ok')),
        'reason': str(active.get('reason') or ''),
        'source': active.get('source') or '',
        'name': active_coll.get('name') or '',
        'collector_id': active_id,
        'driver_id': active_coll.get('driver_id') or '',
        'device_key': active_key,
        'params': active_coll.get('params') or {},
        'device': active_dev.to_dict() if active_dev is not None else None,
    }
    return {
        'drivers': drivers_payload,
        'devices': devices_payload,
        'registered': registered_payload,
        'selected': selected,
        'active': active_payload,
        'max_collectors': MAX_COLLECTORS,
    }


# ---------------------------------------------------------------------------
# 注册 / 更新 / 选用 / 删除（写入 edge.ini [Fingerprint]）
# ---------------------------------------------------------------------------
def active_or_first_params() -> Dict[str, Any]:
    """读取当前已选采集器（若未显式选择且仅注册 1 台则取该台）的参数；不探测 USB。"""
    ensure_loaded()
    with _LOCK:
        collectors, selected = _read_raw()
    if selected:
        coll = next((c for c in collectors if c['id'] == selected), None)
        if coll is not None:
            return dict(coll.get('params') or {})
    if len(collectors) == 1:
        return dict(collectors[0].get('params') or {})
    return {}


def list_collectors() -> List[Dict[str, Any]]:
    collectors, _ = _load_state()
    return collectors


def get_collector(collector_id: str) -> Optional[Dict[str, Any]]:
    cid = str(collector_id or '').strip()
    collectors, _ = _load_state()
    return next((c for c in collectors if c['id'] == cid), None)


def _validate_name(name: Any, default: str) -> str:
    text = _clean_text(name, MAX_NAME_LEN)
    return text or default[:MAX_NAME_LEN]


def register_collector(driver_id: str, device_key: str, *, name: Any = None,
                       params: Any = None, select: bool = False) -> Dict[str, Any]:
    ensure_loaded()
    did = _clean_text(driver_id, 40).lower()
    dkey = _clean_text(device_key, MAX_KEY_LEN)
    drv = _DRIVERS.get(did)
    if drv is None:
        raise ValueError(f'不支持的采集器驱动：{did or "（空）"}')
    if not dkey:
        raise ValueError('缺少设备标识 device_key')
    probes = probe_devices_all()
    dev = _find_device(probes, did, dkey)
    if dev is None:
        raise ValueError('未检测到该采集器，请插好设备后点「重新检测」再注册')
    if not dev.online:
        raise ValueError(f'该采集器当前不可用：{dev.detail or "设备未就绪"}')
    norm_params = drv.normalize_params(params)
    display = _validate_name(name, dev.name or dkey)
    with _LOCK:
        collectors, selected = _read_raw()
        existing = next((c for c in collectors if c['driver_id'] == did and c['device_key'] == dkey), None)
        if existing is not None:
            existing['name'] = display
            existing['params'] = norm_params
            coll = dict(existing)
        else:
            if len(collectors) >= MAX_COLLECTORS:
                raise ValueError(f'最多只能注册 {MAX_COLLECTORS} 台采集器，请先删除不用的采集器')
            cid = _new_id(did, dkey)
            while any(c['id'] == cid for c in collectors):
                cid = cid + 'x'
            coll = {
                'id': cid, 'name': display, 'driver_id': did, 'device_key': dkey,
                'params': norm_params, 'created_at': int(time.time()),
            }
            collectors.append(coll)
        if select:
            selected = coll['id']
        _write_raw(collectors, selected)
    out = dict(coll)
    out['selected'] = selected
    return out


def update_collector(collector_id: str, *, name: Any = None, params: Any = None) -> Dict[str, Any]:
    cid = _clean_text(collector_id, 40)
    if not cid:
        raise ValueError('缺少采集器 id')
    with _LOCK:
        collectors, selected = _read_raw()
        coll = next((c for c in collectors if c['id'] == cid), None)
        if coll is None:
            raise ValueError('采集器不存在（可能已被删除）')
        drv = _DRIVERS.get(coll['driver_id'])
        if name is not None:
            coll['name'] = _validate_name(name, coll['name'])
        if params is not None:
            if drv is None:
                raise ValueError(f'采集器驱动 {coll["driver_id"]} 未安装，无法校验参数')
            coll['params'] = drv.normalize_params(params)
        _write_raw(collectors, selected)
        return dict(coll)


def select_collector(collector_id: Any) -> str:
    cid = _clean_text(collector_id, 40)
    with _LOCK:
        collectors, _selected = _read_raw()
        if cid and not any(c['id'] == cid for c in collectors):
            raise ValueError('要选用的采集器不存在（可能已被删除）')
        _write_raw(collectors, cid)
        return cid


def remove_collector(collector_id: str) -> bool:
    cid = _clean_text(collector_id, 40)
    with _LOCK:
        collectors, selected = _read_raw()
        remain = [c for c in collectors if c['id'] != cid]
        if len(remain) == len(collectors):
            return False
        if selected == cid:
            selected = ''
        _write_raw(remain, selected)
        return True


def active_label(*, force: bool = False) -> str:
    """当前生效采集器的展示名称（给 mfa note / 状态提示用）；无可用时返回空串。"""
    try:
        res = resolve_active(force=force)
    except Exception:
        return ''
    if not res.get('ok'):
        return ''
    coll = res.get('collector') or {}
    return str(coll.get('name') or '')


def ensure_fingerprint_section_defaults() -> None:
    """在 edge.ini 缺少 [Fingerprint] 时补一个空段（首次启动可调用，保持文件自描述）。"""
    path = _config_path()
    if not path.exists():
        return
    parser = configparser.ConfigParser()
    try:
        parser.read(str(path), encoding='utf-8')
    except Exception:
        return
    if parser.has_section('Fingerprint'):
        return
    with _LOCK:
        collectors, selected = [], ''
        _write_raw(collectors, selected)
