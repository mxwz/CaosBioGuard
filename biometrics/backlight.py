"""屏幕背光（Linux sysfs `/sys/class/backlight`）探测与安全亮度/背光电源控制。

设计原则：
1. **零副作用探测**：``probe_backlight`` 只读取 ``max_brightness`` / ``brightness`` / ``actual_brightness``
   与文件写权限，**绝不写入改变屏幕亮度**，也不调用 ``sudo`` 或 ``chmod``。
2. **无硬件/无权限优雅降级**：普通 HDMI/USB 显示器没有背光节点（如当前树莓派接的普通显示器）时
   返回 ``supported=False, controllable=False``，终端继续使用纯黑屏保覆盖层，不报错、不崩溃；
   节点存在但普通用户无写权限时返回 ``supported=True, controllable=False``，并给出 ``video`` 组
   udev 规则说明（最小权限 0660，不建议 0666）。
3. **恢复原值而非盲目拉满**：``BacklightController`` 首次调暗前保存当前 ``brightness`` 原始值与
   ``bl_power`` 状态，唤醒/退出管理台/切无待机/程序退出时精确恢复原始亮度并确保 ``bl_power=0``
   （点亮屏幕），防止异常退出后屏幕一直黑屏或背光关闭。
4. **绝不碰 KeyA/配置 ini**：只读配置不写配置；所有写操作捕获 ``OSError`` 返回结构化失败。
"""

from __future__ import annotations

import glob
import os
import threading
from typing import Any, Dict, List, Optional, Tuple

FB_BLANK_UNBLANK = 0
FB_BLANK_POWERDOWN = 4
DEFAULT_SYSFS_ROOT = '/sys/class/backlight'

UDEV_HINT = (
    '可在 /etc/udev/rules.d/90-caos-backlight.rules 配置最小权限规则 '
    'ACTION=="add", SUBSYSTEM=="backlight", GROUP="video", MODE="0660"，并把运行用户加入 video 组（需用户自行 sudo 执行，程序不会自动改权限）'
)


def _sysfs_root(sysfs_root: Optional[str] = None) -> str:
    return str(sysfs_root or os.environ.get('CAOS_BACKLIGHT_SYSFS') or DEFAULT_SYSFS_ROOT)


def _read_int_file(path: str) -> Optional[int]:
    try:
        with open(path, 'r', encoding='ascii', errors='ignore') as fh:
            txt = fh.read().strip()
        if not txt:
            return None
        v = int(txt, 10)
        return v
    except Exception:
        return None


def _write_int_file(path: str, value: int) -> Tuple[bool, str]:
    try:
        with open(path, 'w', encoding='ascii') as fh:
            fh.write(str(int(value)))
        return True, ''
    except Exception as exc:
        return False, str(exc)


def probe_backlight(sysfs_root: Optional[str] = None) -> Dict[str, Any]:
    """只读探测系统背光设备与可写性（不修改任何亮度）。"""
    root = _sysfs_root(sysfs_root)
    devs: List[Dict[str, Any]] = []
    if os.path.isdir(root):
        try:
            entries = sorted(glob.glob(os.path.join(root, '*')))
        except Exception:
            entries = []
        for dpath in entries:
            if not os.path.isdir(dpath):
                continue
            b_path = os.path.join(dpath, 'brightness')
            m_path = os.path.join(dpath, 'max_brightness')
            if not (os.path.isfile(b_path) and os.path.isfile(m_path)):
                continue
            max_b = _read_int_file(m_path)
            if not max_b or max_b <= 0:
                continue
            act_path = os.path.join(dpath, 'actual_brightness')
            cur = _read_int_file(act_path)
            if cur is None:
                cur = _read_int_file(b_path)
            b_wr = os.access(b_path, os.W_OK)
            p_path = os.path.join(dpath, 'bl_power')
            has_power = os.path.isfile(p_path)
            p_wr = has_power and os.access(p_path, os.W_OK)
            pct = int(round(max(0, min(max_b, int(cur))) * 100.0 / max_b)) if cur is not None else None
            devs.append({
                'name': os.path.basename(dpath),
                'path': dpath,
                'max_brightness': int(max_b),
                'current': cur,
                'current_percent': pct,
                'brightness_writable': bool(b_wr),
                'bl_power_supported': bool(has_power),
                'bl_power_writable': bool(p_wr),
            })
    if not devs:
        return {
            'ok': False, 'supported': False, 'controllable': False,
            'device': '—', 'devices': [], 'driver': '',
            'current_percent': None, 'max_brightness': None,
            'bl_power_supported': False, 'bl_power_controllable': False,
            'detail': '当前显示屏未向系统提供背光控制节点（普通 HDMI/USB 显示器通常无 /sys/class/backlight，屏保用纯黑覆盖代替）',
            'reason': 'no_backlight_device',
        }
    first = devs[0]
    any_ctrl = any(d['brightness_writable'] or d['bl_power_writable'] for d in devs)
    names = [d['name'] for d in devs]
    detail = f'检测到背光设备 {first["name"]}，当前亮度 {first["current_percent"]}%'
    if not any_ctrl:
        detail += f'（无写权限，暂不能软件调光；{UDEV_HINT}）'
        reason = 'permission_denied'
    else:
        detail += '（支持背光调暗与恢复）'
        reason = ''
    return {
        'ok': True, 'supported': True, 'controllable': bool(any_ctrl),
        'device': first['name'], 'devices': names, 'driver': first['name'],
        'current_percent': first['current_percent'],
        'max_brightness': first['max_brightness'],
        'bl_power_supported': bool(first['bl_power_supported']),
        'bl_power_controllable': bool(first['bl_power_writable']),
        'detail': detail, 'reason': reason,
    }


def _cfg_get(config: Any, section: str, key: str, default: Any = None) -> Any:
    if config is None:
        return default
    try:
        if hasattr(config, 'get'):
            try:
                v = config.get(section, key, default)
            except TypeError:
                v = config.get(f'{section}.{key}', default)
            return default if v is None else v
        if hasattr(config, 'get_section'):
            sec = config.get_section(section) or {}
            low = {str(k).strip().lower(): v for k, v in sec.items()}
            return low.get(key.lower(), default)
    except Exception:
        return default
    return default


class BacklightController:
    """背光调暗/熄灭与原值恢复控制器（线程安全、幂等，可注入 sysfs_root 测试）。"""

    def __init__(self, config_manager: Any = None, sysfs_root: Optional[str] = None) -> None:
        self.config = config_manager
        self.sysfs_root = sysfs_root
        self._lock = threading.RLock()
        self._dimmed = False
        self._mode = ''
        self._saved_brightness: Optional[int] = None
        self._active_device: Optional[str] = None
        self.last_error = ''

    def _enabled(self) -> bool:
        raw = _cfg_get(self.config, 'Terminal', 'backlight_enabled', '1')
        return str(raw).strip().lower() not in ('0', 'false', 'off', 'no', '')

    def _light_percent(self) -> int:
        try:
            v = int(float(_cfg_get(self.config, 'Terminal', 'standby_backlight_percent', 20)))
        except Exception:
            v = 20
        return max(0, min(100, v))

    def _deep_off(self) -> bool:
        raw = _cfg_get(self.config, 'Terminal', 'deep_standby_backlight_off', '1')
        return str(raw).strip().lower() not in ('0', 'false', 'off', 'no')

    def _find_writable_device(self) -> Optional[Dict[str, Any]]:
        root = _sysfs_root(self.sysfs_root)
        if not os.path.isdir(root):
            return None
        try:
            entries = sorted(glob.glob(os.path.join(root, '*')))
        except Exception:
            return None
        for dpath in entries:
            b_path = os.path.join(dpath, 'brightness')
            m_path = os.path.join(dpath, 'max_brightness')
            if not (os.path.isfile(b_path) and os.path.isfile(m_path)):
                continue
            max_b = _read_int_file(m_path)
            if not max_b or max_b <= 0:
                continue
            b_wr = os.access(b_path, os.W_OK)
            p_path = os.path.join(dpath, 'bl_power')
            p_wr = os.path.isfile(p_path) and os.access(p_path, os.W_OK)
            if b_wr or p_wr:
                return {
                    'path': dpath, 'b_path': b_path, 'p_path': p_path,
                    'max': int(max_b), 'b_wr': b_wr, 'p_wr': p_wr,
                    'name': os.path.basename(dpath),
                }
        return None

    def status(self) -> Dict[str, Any]:
        info = probe_backlight(self.sysfs_root)
        with self._lock:
            info['dimmed'] = self._dimmed
            info['dimmed_mode'] = self._mode if self._dimmed else ''
            info['enabled_in_config'] = self._enabled()
            info['last_error'] = self.last_error
        return info

    def dim_for_standby(self, mode: str = 'light') -> bool:
        """按待机档位调暗或关闭背光；返回是否实际写入了背光硬件（无硬件/无权限时返回 False 并正常回退黑屏）。"""
        mode = 'standby' if str(mode) == 'standby' else 'light'
        with self._lock:
            if not self._enabled():
                return False
            dev = self._find_writable_device()
            if dev is None:
                return False
            # 已处于调暗状态：若目标模式一致则幂等返回；若从 light 升到 standby 深待机，保留最初保存的亮度
            already = self._dimmed
            if not already:
                orig = _read_int_file(dev['b_path']) if dev['b_wr'] else None
                self._saved_brightness = orig if orig is not None else int(dev['max'])
                self._active_device = dev['path']
            elif self._active_device and os.path.realpath(self._active_device) != os.path.realpath(dev['path']):
                # 热插拔换到另一背光设备：先恢复旧设备，再按新设备记录
                self.restore()

            ok_any = False
            err = ''
            if already and self._mode == mode:
                return True
            if mode == 'light':
                # 浅待机：按比例调暗（默认 20%，若原亮度比目标更低则不反向调高）
                target_pct = self._light_percent()
                target_raw = max(0, min(int(dev['max']), int(round(dev['max'] * target_pct / 100.0))))
                if dev['b_wr']:
                    if not already:
                        orig = int(self._saved_brightness or dev['max'])
                        if target_pct > 0 and orig < target_raw:
                            target_raw = max(1, orig)
                    ok_w, msg = _write_int_file(dev['b_path'], target_raw)
                    ok_any = ok_any or ok_w
                    err = err or msg
            else:
                # 深待机（standby）：关闭背光以真正省电（若屏幕支持 bl_power 或亮度 0）
                if dev['b_wr']:
                    ok_w, msg = _write_int_file(dev['b_path'], 0 if self._deep_off() else max(1, int(round(dev['max'] * 0.05))))
                    ok_any = ok_any or ok_w
                    err = err or msg
                if self._deep_off() and dev['p_wr']:
                    ok_w, msg = _write_int_file(dev['p_path'], FB_BLANK_POWERDOWN)
                    ok_any = ok_any or ok_w
                    err = err or msg
            self._dimmed = True
            self._mode = mode
            self.last_error = err
            return bool(ok_any)

    def restore(self) -> bool:
        """恢复进入待机前的原始亮度并点亮屏幕（bl_power=0）；任何失败只记录 last_error 不抛异常。"""
        with self._lock:
            if not self._dimmed:
                return True
            root = _sysfs_root(self.sysfs_root)
            candidates: List[str] = []
            if self._active_device:
                candidates.append(self._active_device)
            candidates.extend(p for p in glob.glob(os.path.join(root, '*')) if p not in candidates)
            restored = False
            errs: List[str] = []
            for dpath in candidates:
                if os.path.isdir(dpath) is False:
                    continue
                b_path = os.path.join(dpath, 'brightness')
                p_path = os.path.join(dpath, 'bl_power')
                is_active = bool(self._active_device and os.path.realpath(dpath) == os.path.realpath(self._active_device))
                # 非原调暗设备不改动亮度，只确保若被关过背光电源则点亮
                if is_active and self._saved_brightness is not None and os.path.isfile(b_path) and os.access(b_path, os.W_OK):
                    ok_w, msg = _write_int_file(b_path, max(0, int(self._saved_brightness)))
                    restored = restored or ok_w
                    if not ok_w:
                        errs.append(msg)
                if os.path.isfile(p_path) and os.access(p_path, os.W_OK):
                    ok_p, msg_p = _write_int_file(p_path, FB_BLANK_UNBLANK)
                    restored = restored or ok_p
                    if not ok_p:
                        errs.append(msg_p)
            self._dimmed = False
            self._mode = ''
            self._saved_brightness = None
            self._active_device = None
            self.last_error = '；'.join(e for e in errs if e)[:200]
            return bool(restored or not errs)


__all__ = ['probe_backlight', 'BacklightController', 'DEFAULT_SYSFS_ROOT']
