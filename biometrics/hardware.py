"""硬件可用性探测：模态引擎能不能跑，还取决于采集硬件在不在。

只做“有没有、能不能出一帧/一段”的轻量探测，不初始化识别模型；
Web 后台、Kiosk 管理台共用同一套结果，避免两边判断不一致。
"""
from __future__ import annotations

import glob
import json
import os
import platform
import shutil
import struct
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

# 模态对采集硬件的要求；label 用中文，方便直接展示。
# 注意：签名只要求任一种指针输入（鼠标/触控板/触屏/手写笔），不要求必须有触控屏。
MODALITY_HARDWARE = {
    'face': ('camera', '摄像头'),
    'voiceprint': ('microphone', '麦克风'),
    'fingerprint': ('fingerprint', '指纹采集器'),
    'palmprint': ('ir_camera', 'IR 摄像头（掌纹）'),
    'vein': ('ir_camera', 'IR 摄像头（指静脉）'),
    'iris': ('ir_camera', 'IR 摄像头（虹膜）'),
    'retina': ('fundus_camera', '眼底/近红外观测相机'),
    'gait': ('camera', '摄像头（步态）'),
    'signature': ('pointer_input', '指针输入（鼠标/触控板/触屏/手写笔任一）'),
}

# 边缘端核验会话（MfaSessionDialog）当前真正有实时采集控件的模态。
# 指纹：已接入 ZKTeco Live 20R（USB 1b55:0120）实时采集——仅当「live20r 驱动就绪 + 设备在线可读写」
# 同时满足时才在能力矩阵里放行（见 fingerprint_live_status 与 modality_capability_report）。
# 掌纹/静脉/虹膜/视网膜/步态目前只有算法匹配与图像文件联调，未接现场实时采集驱动；
# 若允许把它们配进 all 门禁策略，现场核验弹窗没有任何可提交控件，会把人锁在门外。
EDGE_LIVE_VERIFY_MODALITIES = frozenset({'face', 'signature', 'voiceprint', 'nfc'})
EDGE_LIVE_ENROLL_MODALITIES = frozenset({'face', 'signature', 'voiceprint'})
UNWIRED_VENDOR_MODALITIES = frozenset({'fingerprint', 'palmprint', 'vein', 'iris', 'retina', 'gait'})
# 已接入实时采集驱动、但依赖硬件/驱动是否就绪的厂商模态（目前只有 Live 20R 指纹）
LIVE_CAPABLE_VENDOR_MODALITIES = frozenset({'fingerprint'})
_ZKTECO_USB_VID = '1b55'
_ZKTECO_FP_PIDS = {'0120': 'Live20R', '0124': 'Live10R'}

_CACHE: Dict[str, tuple] = {}
_CACHE_LOCKS: Dict[str, threading.RLock] = {}
_CACHE_LOCKS_GUARD = threading.Lock()
_SPK_PLAY_LOCK = threading.Lock()


def clear_probe_cache() -> None:
    """清空硬件探测缓存（供「重新检测硬件」与测试使用）。"""
    with _CACHE_LOCKS_GUARD:
        _CACHE.clear()
    try:
        from biometrics.presence import clear_presence_cache
        clear_presence_cache()
    except Exception:
        pass


def _cached(key: str, ttl: float, factory):
    """带按 key 单飞锁的探测缓存：并发缓存未命中只跑一趟子进程探测，避免多请求同时拉起 PowerShell 惊群。

    工厂函数只调用纯子进程/系统接口，不嵌套进入其它 ``_cached`` key，因此按 key 加锁无交叉死锁。
    """
    now = time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    with _CACHE_LOCKS_GUARD:
        lock = _CACHE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _CACHE_LOCKS[key] = lock
    with lock:
        hit = _CACHE.get(key)
        now = time.time()
        if hit and now - hit[0] < ttl:
            return hit[1]
        value = factory()
        _CACHE[key] = (time.time(), value)
        return value


def _run(cmd: List[str], timeout: float = 8.0) -> str:
    """只取 stdout：stderr 里的告警会破坏 JSON 解析。"""
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                             errors='replace', timeout=timeout)
        return out.stdout or ''
    except Exception:
        return ''


def _is_windows() -> bool:
    return os.name == 'nt'


def _is_macos() -> bool:
    return platform.system() == 'Darwin'


def _windows_pnp() -> List[Dict[str, str]]:
    """枚举 Windows 当前在位的设备；一次取回，按类在本地过滤。"""
    def fetch():
        shell = shutil.which('powershell') or shutil.which('pwsh')
        if not shell:
            return []
        script = (
            "$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
            "Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | "
            "Where-Object { $_.Class -in @('Camera','Image','Biometric','HIDClass','Ports','Media') } | "
            "Select-Object Class,FriendlyName,Status,InstanceId | ConvertTo-Json -Compress"
        )
        text = _run([shell, '-NoProfile', '-NonInteractive', '-Command', script]).strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except Exception:
            return []
        if isinstance(data, dict):
            data = [data]
        return [d for d in data if isinstance(d, dict)]
    return _cached('windows_pnp', 60.0, fetch)


def _mac_names(kind: str) -> List[str]:
    """macOS system_profiler 里取设备名（摄像头/USB）。"""
    def fetch():
        text = _run(['system_profiler', kind, '-json'], timeout=15.0)
        if not text.strip():
            return []
        try:
            data = json.loads(text)
        except Exception:
            return []
        names: List[str] = []

        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == '_name' and isinstance(value, str) and value.strip():
                        names.append(value.strip())
                    else:
                        walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(data)
        return list(dict.fromkeys(names))
    return _cached(f'mac_{kind}', 60.0, fetch)


_NON_CAMERA_V4L2_TOKENS = (
    'pispbe', 'hevc-dec', 'hevc_dec', 'h264-dec', 'h264_dec', 'codec',
    'rp1-cfe-fe_', 'fe_stats', 'fe_config', 'fe_image', 'embedded', 'metadata',
)


def _linux_video_names() -> List[str]:
    names = []
    seen = set()
    csi_seen = False
    for path in sorted(glob.glob('/sys/class/video4linux/video*/name')):
        node = os.path.basename(os.path.dirname(path))
        try:
            with open(path, encoding='utf-8') as fh:
                name = fh.read().strip()
        except Exception:
            name = ''
        low = (name or '').lower()
        # 排除 ISP 后端(pispbe)、编解码器(rpi-hevc-dec/codec)、前端统计/配置(fe_*)与 embedded metadata 节点
        if any(tok in low for tok in _NON_CAMERA_V4L2_TOKENS):
            continue
        # Pi 5 的 rp1-cfe-csi2 同一 CSI 接收器暴露多个 DMA 通道(ch0/ch2/ch3)，合并为一个摄像头接口避免虚报台数
        if low.startswith('rp1-cfe-csi2_ch'):
            if csi_seen:
                continue
            csi_seen = True
            label = f'rp1-cfe CSI 摄像头接口 ({node})'
            key = 'rp1-cfe-csi2'
        else:
            label = f'{name} ({node})' if name else node
            key = name or node
        if key in seen:
            continue
        seen.add(key)
        names.append(label)
    return names


def _camera_devices() -> List[str]:
    if _is_windows():
        return [str(d.get('FriendlyName') or '摄像头')
                for d in _windows_pnp()
                if str(d.get('Class') or '') in ('Camera', 'Image')]
    if _is_macos():
        return _mac_names('SPCameraDataType')
    return _linux_video_names()


def _mic_devices() -> List[str]:
    try:
        import sounddevice as sd  # type: ignore
        names = []
        for d in sd.query_devices():
            if int(d.get('max_input_channels') or 0) > 0:
                name = str(d.get('name') or '').strip()
                low = name.lower()
                # 有些平台会把扬声器/回环口也报成输入，展示时过滤掉纯输出口
                if any(key in low for key in ('扬声器', 'speaker', 'output')) and not any(
                        key in low for key in ('mix', 'loopback', '立体声混音')):
                    continue
                if name and name not in names:
                    names.append(name)
        return names
    except Exception:
        return []


def _serial_ports() -> List[str]:
    ports = sorted(glob.glob('/dev/ttyUSB*') + glob.glob('/dev/ttyACM*'))
    if _is_windows():
        try:
            from serial.tools import list_ports  # type: ignore
            return [p.device for p in list_ports.comports()]
        except Exception:
            return []
    if _is_macos():
        return sorted(glob.glob('/dev/cu.*'))
    return ports


def _zkteco_fp_from_sysfs(devdir: str) -> Optional[Dict[str, Any]]:
    """解析单个 Linux sysfs USB 设备目录；只认熵基（ZKTeco）VID 1b55 的指纹采集器。

    Live 20R = ``1b55:0120``，Live 10R = ``1b55:0124``（《ZKFinger SDK 接口开发手册》支持设备表）。
    返回的 ``node`` 是 /dev/bus/usb/BBB/DDD 设备节点，``node_accessible`` 表示当前用户能否读写它
    （False 时 SDK 的 sensorOpen 会失败，需装 udev 规则放开权限）。
    """
    def _rd(name: str) -> str:
        try:
            with open(os.path.join(devdir, name), encoding='utf-8', errors='replace') as fh:
                return fh.read().strip().strip('\x00')
        except Exception:
            return ''

    vid = _rd('idVendor').lower()
    pid = _rd('idProduct').lower()
    if vid != _ZKTECO_USB_VID or pid not in _ZKTECO_FP_PIDS:
        return None
    bus, dev = _rd('busnum'), _rd('devnum')
    node = ''
    try:
        if bus and dev:
            node = f'/dev/bus/usb/{int(bus):03d}/{int(dev):03d}'
    except ValueError:
        node = ''
    accessible = bool(node) and os.path.exists(node) and os.access(node, os.R_OK | os.W_OK)
    return {
        'vendor': 'zkteco',
        'model': _ZKTECO_FP_PIDS[pid],
        'product': _rd('product') or _ZKTECO_FP_PIDS[pid],
        'manufacturer': _rd('manufacturer') or 'ZKTeco Inc.',
        'vid': vid,
        'pid': pid,
        'serial': _rd('serial'),
        'speed': _rd('speed'),
        'busnum': bus,
        'devnum': dev,
        'node': node,
        'node_accessible': accessible,
        'sysfs': devdir,
    }


def _linux_zkteco_fingerprint_devices() -> List[Dict[str, Any]]:
    """Linux：扫 sysfs 找 ZKTeco USB 指纹采集器（纯 USB 设备，不占串口）。"""
    out: List[Dict[str, Any]] = []
    try:
        for devdir in sorted(glob.glob('/sys/bus/usb/devices/*')):
            item = _zkteco_fp_from_sysfs(devdir)
            if item is not None:
                out.append(item)
    except Exception:
        pass
    return out


def _windows_zkteco_fingerprint_devices() -> List[Dict[str, Any]]:
    """Windows：按 PnP InstanceId 查 ``VID_1B55&PID_0120/0124``（Live 20R/Live 10R）。

    未在真实 Windows 设备上实机验证；若 Windows 侧未装好 ZKTeco 驱动则查不到，会退回原有探测路径。
    """
    def fetch():
        shell = shutil.which('powershell') or shutil.which('pwsh')
        if not shell:
            return []
        script = (
            "$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
            "Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | "
            "Where-Object { $_.InstanceId -match 'VID_1B55&PID_(0120|0124)' } | "
            "Select-Object FriendlyName,Status,InstanceId | ConvertTo-Json -Compress"
        )
        text = _run([shell, '-NoProfile', '-NonInteractive', '-Command', script]).strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except Exception:
            return []
        if isinstance(data, dict):
            data = [data]
        rows: List[Dict[str, Any]] = []
        for d in data:
            if not isinstance(d, dict):
                continue
            iid = str(d.get('InstanceId') or '')
            model = 'Live10R' if 'pid_0124' in iid.lower() else 'Live20R'
            status = str(d.get('Status') or '')
            serial = ''
            tail = iid.split('\\')[-1].strip()
            if len(tail) >= 4 and '&' not in tail:
                serial = tail
            rows.append({
                'vendor': 'zkteco', 'model': model, 'product': model,
                'manufacturer': 'ZKTeco Inc.', 'vid': _ZKTECO_USB_VID,
                'pid': '0124' if model == 'Live10R' else '0120',
                'serial': serial, 'node': '', 'node_accessible': True if status == 'OK' else None,
                'instance_id': iid, 'windows_name': str(d.get('FriendlyName') or model),
                'status': status,
            })
        return rows
    return _cached('win_zkteco_fp', 60.0, fetch)


def _zkteco_fingerprint_devices() -> List[Dict[str, Any]]:
    if _is_windows():
        return _windows_zkteco_fingerprint_devices()
    if _is_macos():
        return []
    return _cached('zkteco_fp_usb', 5.0, _linux_zkteco_fingerprint_devices)


def _zkteco_probe_result(dev: Dict[str, Any]) -> Dict[str, Any]:
    """把 ZKTeco USB 设备信息整理成 probe_fingerprint 的统一返回结构。"""
    model = str(dev.get('model') or 'Live20R')
    vid = str(dev.get('vid') or _ZKTECO_USB_VID)
    pid = str(dev.get('pid') or '0120')
    parts = [f'USB {vid}:{pid}']
    if dev.get('serial'):
        parts.append(f'序列号 {dev["serial"]}')
    if dev.get('node'):
        parts.append(f'节点 {dev["node"]}')
    detail = f"ZKTeco {model} 指纹采集器已连接（{'，'.join(parts)}）"
    if dev.get('node_accessible') is False:
        detail += ('；当前用户对该 USB 节点无读写权限（SDK 会 sensorOpen 失败，'
                   '需安装 udev 规则 /etc/udev/rules.d/90-zkfinger.rules，'
                   '见 docs/hardware-selection-and-pairing.md）')
    elif dev.get('node_accessible') is True and dev.get('node'):
        detail += '；当前用户可读写'
    elif dev.get('status'):
        detail += f"；Windows 设备状态 {dev.get('status')}"
    label = f'ZKTeco {model}（USB {vid}:{pid}）'
    return {
        'ok': True,
        'device': label,
        'detail': detail,
        'devices': [label],
        'vendor': 'zkteco',
        'model': model,
        'serial': str(dev.get('serial') or ''),
        'usb_node': str(dev.get('node') or ''),
        'node_accessible': dev.get('node_accessible'),
        'candidate_ports': [],
    }


def fingerprint_live_status(config_manager: Any = None, *, force: bool = False) -> Tuple[bool, str]:
    """指纹是否具备「边缘端现场实时采集 + 核验」条件（Live 20R 驱动就绪 + 设备在线可读写）。

    供能力矩阵、``live_modality_status``、``mfa.factor_catalog`` 与策略校验共用，保证三处口径一致。
    """
    try:
        from biometrics.fingerprint_capture import fingerprint_live_support
        return fingerprint_live_support(config_manager, force=force)
    except Exception as exc:  # noqa: BLE001
        return False, f'指纹实时采集不可用：{exc}'


def _memory_gb() -> Optional[float]:
    try:
        if _is_windows():
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                            ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                            ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                            ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                            ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return round(stat.ullTotalPhys / (1024 ** 3), 1)
            return None
        if hasattr(os, 'sysconf'):
            return round(os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES') / (1024 ** 3), 1)
    except Exception:
        pass
    return None


def _disk_info() -> Optional[Dict[str, Any]]:
    """系统盘容量；本机 shell 就能取到，不依赖设备上报。"""
    try:
        root = os.path.abspath(os.sep)
        try:
            import psutil
            usage = psutil.disk_usage(root)
            total = usage.total / (1024 ** 3)
            used = usage.used / (1024 ** 3)
            free = usage.free / (1024 ** 3)
            percent = round(usage.percent)
        except Exception:
            usage = shutil.disk_usage(root)
            total = usage.total / (1024 ** 3)
            free = usage.free / (1024 ** 3)
            used = (usage.total - usage.free) / (1024 ** 3)
            percent = round(used / total * 100) if total else 0
        return {
            'total_gb': round(total, 1),
            'used_gb': round(used, 1),
            'free_gb': round(free, 1),
            'percent': percent,
            'label': f'{total:.1f} GB（已用 {used:.1f} GB，可用 {free:.1f} GB，{percent}%）',
        }
    except Exception:
        return None


def _usb_count() -> Optional[int]:
    """可扩展的 USB 接口/设备数量，跨平台取一个保守值。"""
    if _is_windows():
        def fetch():
            shell = shutil.which('powershell') or shutil.which('pwsh')
            if not shell:
                return None
            script = (
                "$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
                "(Get-PnpDevice -PresentOnly -Class USB -ErrorAction SilentlyContinue | "
                "Measure-Object).Count"
            )
            text = _run([shell, '-NoProfile', '-NonInteractive', '-Command', script]).strip()
            try:
                return int(text) if text else None
            except ValueError:
                return None
        return _cached('usb_count', 120.0, fetch)

    if _is_macos():
        names = _mac_names('SPUSBDataType')
        # system_profiler 的列表会带一层根集线器，至少能反映“有没有 USB 设备”
        return len(names) if names else None

    try:
        return len(glob.glob('/sys/bus/usb/devices/*/idVendor'))
    except Exception:
        return None


def _read_first(paths: List[str]) -> str:
    for path in paths:
        try:
            with open(path, encoding='utf-8', errors='replace') as fh:
                value = fh.read().strip().strip('\x00')
            if value:
                return value
        except Exception:
            continue
    return ''


def _linux_machine_info() -> Dict[str, str]:
    model = _read_first([
        '/proc/device-tree/model',
        '/sys/firmware/devicetree/base/model',
    ])
    serial = _read_first([
        '/sys/firmware/devicetree/base/serial-number',
        '/proc/device-tree/serial-number',
    ])
    if not serial:
        try:
            with open('/proc/cpuinfo', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    if line.lower().startswith('serial') and ':' in line:
                        serial = line.split(':', 1)[1].strip()
                        break
        except Exception:
            pass
    bios_date = _read_first(['/sys/class/dmi/id/bios_date'])
    manufacturer = ''
    if 'raspberry pi' in model.lower():
        manufacturer = 'Raspberry Pi Foundation'
    elif model:
        manufacturer = 'Linux'
    return {
        'model': model,
        'manufacturer': manufacturer,
        'serial_number': serial,
        'production_date': bios_date,
    }


def _windows_machine_info() -> Dict[str, str]:
    def fetch():
        shell = shutil.which('powershell') or shutil.which('pwsh')
        if not shell:
            return {}
        script = (
            "$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
            "$cs=Get-CimInstance Win32_ComputerSystem;"
            "$bios=Get-CimInstance Win32_BIOS;"
            "$rd=''; if($bios.ReleaseDate){ try { $rd=([datetime]$bios.ReleaseDate).ToString('yyyyMMdd') } catch { $rd=([string]$bios.ReleaseDate) } };"
            "[pscustomobject]@{Manufacturer=$cs.Manufacturer;Model=$cs.Model;"
            "SerialNumber=$bios.SerialNumber;ReleaseDate=$rd} | "
            "ConvertTo-Json -Compress"
        )
        text = _run([shell, '-NoProfile', '-NonInteractive', '-Command', script]).strip()
        if not text:
            return {}
        try:
            data = json.loads(text)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    data = _cached('windows_machine_info', 300.0, fetch) or {}
    released = str(data.get('ReleaseDate') or '')
    # WMI 日期可能形如 20240101000000.000000+000，也可能被序列化成 /Date(...)/
    digits = ''.join(ch for ch in released if ch.isdigit())
    production_date = f'{digits[:4]}-{digits[4:6]}-{digits[6:8]}' if len(digits) >= 8 else ''
    return {
        'manufacturer': str(data.get('Manufacturer') or ''),
        'model': str(data.get('Model') or ''),
        'serial_number': str(data.get('SerialNumber') or ''),
        'production_date': production_date,
    }


def _mac_machine_info() -> Dict[str, str]:
    def fetch():
        text = _run(['system_profiler', 'SPHardwareDataType', '-json'], timeout=15.0)
        if not text.strip():
            return {}
        try:
            data = json.loads(text)
        except Exception:
            return {}
        items = data.get('SPHardwareDataType') or []
        if isinstance(items, list) and items:
            return items[0] if isinstance(items[0], dict) else {}
        return {}

    data = _cached('mac_machine_info', 300.0, fetch) or {}
    return {
        'manufacturer': 'Apple',
        'model': str(data.get('model_name') or data.get('machine_model') or ''),
        'serial_number': str(data.get('serial_number') or ''),
        'production_date': '',
    }


def _machine_info() -> Dict[str, str]:
    if _is_windows():
        return _windows_machine_info()
    if _is_macos():
        return _mac_machine_info()
    return _linux_machine_info()



def _camera_index() -> int:
    try:
        from sideUI.kiosk.data import KioskConfig
        return int(KioskConfig().get('Camera', 'index', '0') or 0)
    except Exception:
        try:
            return int(os.environ.get('CAOS_CAMERA_INDEX', '0'))
        except ValueError:
            return 0


def probe_camera(index: Optional[int] = None, warmup: int = 2) -> Dict[str, Any]:
    """打开摄像头抓一帧，拿到就认为可用；不做人脸检测。"""
    import cv2
    idx = _camera_index() if index is None else int(index)
    devices = _camera_devices()
    cap = None
    try:
        cap = cv2.VideoCapture(idx)
        if not cap.isOpened():
            detail = '打不开摄像头（可能被占用）'
            if devices:
                detail += f'；系统识别到：{"、".join(devices[:3])}'
            return {'ok': False, 'device': f'index {idx}', 'detail': detail, 'devices': devices}
        frame = None
        for _ in range(max(1, warmup)):
            ok, img = cap.read()
            if ok and img is not None:
                frame = img
        if frame is None:
            return {'ok': False, 'device': f'index {idx}', 'detail': '能打开但读不到画面',
                    'devices': devices}
        h, w = frame.shape[:2]
        return {'ok': True, 'device': f'index {idx}', 'detail': f'{w}x{h}', 'devices': devices}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'device': f'index {idx}', 'detail': f'探测失败：{exc}', 'devices': devices}
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


def grab_camera_frame(index: Optional[int] = None) -> Optional[Any]:
    """返回一帧 BGR 图像，供“测试拍照”使用。"""
    import cv2
    idx = _camera_index() if index is None else int(index)
    cap = cv2.VideoCapture(idx)
    try:
        if not cap.isOpened():
            return None
        for _ in range(3):
            ok, frame = cap.read()
            if ok and frame is not None:
                return frame
        return None
    finally:
        cap.release()


def probe_microphone() -> Dict[str, Any]:
    """优先 sounddevice（Windows/macOS/Linux 通用）；没有就退回 arecord。"""
    try:
        import sounddevice as sd  # type: ignore
        devices = sd.query_devices()
        inputs = [d for d in devices if int(d.get('max_input_channels') or 0) > 0]
        names = _mic_devices() or list(dict.fromkeys(
            str(d.get('name') or '默认输入') for d in inputs))
        if inputs:
            return {'ok': True, 'device': names[0], 'detail': f'{len(inputs)} 个输入设备',
                    'devices': names}
        return {'ok': False, 'device': '—', 'detail': '系统没有录音输入设备', 'devices': []}
    except Exception:
        pass
    if shutil.which('arecord'):
        try:
            out = subprocess.run(['arecord', '-l'], capture_output=True, text=True, timeout=4)
            text = (out.stdout or '') + (out.stderr or '')
            cards = [line for line in text.splitlines() if line.startswith('card ')]
            if cards:
                return {'ok': True, 'device': cards[0].strip(), 'detail': f'{len(cards)} 个声卡',
                        'devices': [c.strip() for c in cards]}
            return {'ok': False, 'device': '—', 'detail': '没有发现录音输入设备（当前只有播放/HDMI 声卡）',
                    'devices': []}
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'device': '—', 'detail': f'arecord 探测失败：{exc}', 'devices': []}
    hint = '缺少音频库（sounddevice）'
    if _is_windows():
        hint = '缺少音频库 sounddevice（Windows 需安装 sounddevice）'
    elif _is_macos():
        hint = '缺少音频库 sounddevice，或系统未授予麦克风权限'
    return {'ok': False, 'device': '—', 'detail': hint, 'devices': []}


def record_microphone(seconds: float = 2.0, samplerate: int = 16000) -> Optional[bytes]:
    """录一小段 WAV 用于“测试录音”；失败返回 None。

    前置硬件门禁：未探测到物理录音设备时直接返回 None。Linux 桌面 PipeWire/PulseAudio 在无任何
    麦克风时也会给 ALSA ``default`` 提供静音源，``arecord`` 不查硬件会录回一段全零静音 WAV 冒充成功录音。
    """
    import io
    import wave
    try:
        if not probe_microphone().get('ok'):
            return None
    except Exception:
        return None
    try:
        import numpy as np  # noqa: F401
        import sounddevice as sd  # type: ignore
        frames = int(max(0.5, float(seconds)) * samplerate)
        data = sd.rec(frames, samplerate=samplerate, channels=1, dtype='int16')
        sd.wait()
        buffer = io.BytesIO()
        with wave.open(buffer, 'wb') as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(samplerate)
            wf.writeframes(data.tobytes())
        return buffer.getvalue()
    except Exception:
        pass
    if shutil.which('arecord'):
        import tempfile
        fd, tmp = tempfile.mkstemp(prefix='caos_mic_test_', suffix='.wav')
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            res = subprocess.run(
                ['arecord', '-q', '-y', '-d', str(int(max(1, seconds))), '-f', 'S16_LE',
                 '-r', str(samplerate), '-c', '1', tmp],
                capture_output=True, timeout=float(seconds) + 4,
            )
            if getattr(res, 'returncode', 1) == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 44:
                with open(tmp, 'rb') as fh:
                    blob = fh.read()
                if blob[:4] == b'RIFF' and len(blob) > 44:
                    return blob
        except Exception:
            pass
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return None


# ---------------------------------------------------------------------------
# 扬声器 / 音频输出（非生物识别传感器，用于语音提示、声纹口令播报与现场告警）
# ---------------------------------------------------------------------------

def _speaker_output_names() -> List[str]:
    """列出音频播放输出设备名称（剔除麦克风监听回环，保留 default/HDMI/3.5mm/USB 声卡）。"""
    try:
        import sounddevice as sd  # type: ignore
        names: List[str] = []
        for d in sd.query_devices():
            if int(d.get('max_output_channels') or 0) <= 0:
                continue
            name = str(d.get('name') or '').strip()
            low = name.lower()
            # 过滤“录制扬声器”回环输入伪装成输出的罕见情况；保留系统默认输出 default / sysdefault
            if any(k in low for k in ('monitor', 'loopback', 'what u hear')) and 'default' not in low:
                continue
            if name and name not in names:
                names.append(name)
        if names:
            return names
    except Exception:
        pass
    if shutil.which('aplay'):
        text = _run(['aplay', '-l'], timeout=4.0)
        lines = []
        for line in text.splitlines():
            line = line.strip()
            if line.startswith('card ') and line not in lines:
                lines.append(line)
        if lines:
            return lines
    return []


def probe_camera_nodes() -> Dict[str, Any]:
    """非侵入式判断视频采集硬件是否存在（只枚举设备节点，不打开摄像头）。"""
    nodes = _camera_devices()
    return {
        'ok': bool(nodes), 'device': nodes[0] if nodes else '—', 'devices': nodes,
        'detail': (f'检测到 {len(nodes)} 个摄像头采集接口（取景正被边缘识别主进程占用时显示节点仍在属正常）' if nodes
                   else '未检测到视频输入节点'),
        'node_only': True,
    }


def probe_speaker() -> Dict[str, Any]:
    """探测音频输出接口/声卡；诚实区分“有播放设备节点”与“物理扬声器已接并出声”。"""
    def fetch():
        names = _speaker_output_names()
        if names:
            preview = '、'.join(names[:2])
            return {
                'ok': True, 'device': names[0], 'devices': names,
                'detail': (f'检测到 {len(names)} 个音频输出设备（{preview}）。'
                           '系统能识别播放声卡/接口；外接扬声器是否已接好并正常发声，请点「测试扬声器」外放确认'),
            }
        # 有 /proc/asound 但 sounddevice/aplay 未装时给出明确原因
        if os.path.isdir('/proc/asound') and glob.glob('/proc/asound/card*/pcm*p'):
            return {
                'ok': True, 'device': 'ALSA PCM playback', 'devices': ['ALSA PCM playback'],
                'detail': '内核识别到音频播放节点（/proc/asound），但未安装 sounddevice 且系统无 aplay 命令，播放测试音不可用',
            }
        return {
            'ok': False, 'device': '—', 'devices': [],
            'detail': '未检测到音频输出设备（无声卡/HDMI 音频输出，或未安装 sounddevice 与 alsa-utils）',
        }
    return dict(_cached('speaker_probe', 5.0, fetch))


def _synth_chime_pcm(samplerate: int = 22050, channels: int = 1) -> bytes:
    """生成一段短促柔和的双音提示音 PCM（16-bit，带淡入淡出防爆音，支持指定采样率与声道）。"""
    import numpy as np
    sr = int(max(8000, min(192000, int(samplerate or 22050))))
    ch = int(max(1, min(2, int(channels or 1))))
    parts = []
    for freq, dur in ((880.0, 0.32), (1174.66, 0.42)):
        t = np.arange(int(sr * dur), dtype=np.float32) / sr
        wave = np.sin(2.0 * np.pi * freq * t).astype(np.float32) * 0.35
        env = np.ones_like(wave)
        fade = max(1, int(sr * 0.025))
        env[:fade] = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        env[-fade:] = np.linspace(1.0, 0.0, fade, dtype=np.float32)
        parts.append((wave * env).astype(np.float32))
    gap = np.zeros(int(sr * 0.06), dtype=np.float32)
    audio = np.concatenate([parts[0], gap, parts[1]])
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype('<i2')
    if ch == 2:
        pcm = np.stack([pcm, pcm], axis=-1).reshape(-1)
    return pcm.tobytes()


def _pcm_to_wav_bytes(pcm: bytes, samplerate: int, channels: int = 1) -> bytes:
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(int(channels))
        wf.setsampwidth(2)
        wf.setframerate(int(samplerate))
        wf.writeframes(pcm)
    return buf.getvalue()


def play_test_tone() -> Dict[str, Any]:
    """在运行本进程的机器（即边缘端本机）扬声器播放双音测试音。

    注意：不是浏览器播放——用于验证树莓派本机扬声器/HDMI/3.5mm 或 Windows 默认音箱外放链路是否出声。
    播放时优先按声卡默认采样率与声道数（如 48000Hz 立体声）合成，避免 PortAudio 不支持 22050Hz 报错；
    Windows 下 sounddevice 失败再回退系统自带 ``winsound``（走 Windows 音频混音器重采样），Linux 回退 ``aplay``。
    """
    if not _SPK_PLAY_LOCK.acquire(blocking=False):
        return {'ok': False, 'detail': '测试音正在播放中，请稍候'}
    sd_err = ''
    try:
        try:
            import sounddevice as sd  # type: ignore
            import numpy as np
            sr = 48000
            ch = 2
            try:
                info = sd.query_devices(kind='output') or {}
                sr = int(round(float(info.get('default_samplerate') or 48000)))
                ch = max(1, min(2, int(info.get('max_output_channels') or 2)))
            except Exception:
                pass
            sr = max(8000, min(192000, sr))
            pcm = _synth_chime_pcm(sr, ch)
            arr = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
            if ch > 1:
                arr = arr.reshape(-1, ch)
            # 注意：sounddevice.play 不接受 channels 形参（传入会经 kwargs 与自动推断冲突报 TypeError），
            # 声道数由 data 的 shape 决定：1D 为单声道，2D (frames, ch) 为对应声道数。
            sd.play(arr, samplerate=sr)
            sd.wait()
            spk = probe_speaker()
            dev = spk.get('device') if spk.get('ok') else (f'默认输出（{sr}Hz / {ch}声道）')
            return {'ok': True, 'device': dev,
                    'detail': f'已在边缘端本机播放测试音（输出：{dev}，{sr}Hz）；请确认现场外放设备听到了「叮-咚」声'}
        except Exception as exc:  # noqa: BLE001
            sd_err = str(exc)[:120]
            # 再试一次 44100Hz 单声道（兼容只报异常默认设备信息的老声卡）
            try:
                import sounddevice as sd  # type: ignore
                import numpy as np
                arr = np.frombuffer(_synth_chime_pcm(44100, 1), dtype='<i2').astype(np.float32) / 32768.0
                sd.play(arr, samplerate=44100)
                sd.wait()
                return {'ok': True, 'device': '默认输出（44100Hz）',
                        'detail': '已通过本机默认扬声器播放测试音（44100Hz）；请确认现场外放设备听到了「叮-咚」声'}
            except Exception as exc2:  # noqa: BLE001
                sd_err = (sd_err + '；' + str(exc2)[:80]).strip('；')

        if _is_windows():
            try:
                import winsound
                wav = _pcm_to_wav_bytes(_synth_chime_pcm(44100, 1), 44100, 1)
                flags = (getattr(winsound, 'SND_MEMORY', 4)
                         | getattr(winsound, 'SND_SYNC', 0)
                         | getattr(winsound, 'SND_NODEFAULT', 2))
                winsound.PlaySound(wav, flags)
                return {'ok': True, 'device': 'Windows 系统默认扬声器（winsound）',
                        'detail': '已在边缘端本机通过 Windows 音频系统播放测试音；请确认现场扬声器听到了「叮-咚」声（若无声请检查系统音量与外接音箱供电）'}
            except Exception as exc:  # noqa: BLE001
                return {'ok': False,
                        'detail': f'Windows 测试音播放失败：{str(exc)[:100]}（sounddevice 报错：{sd_err or "无默认输出设备"}）；请检查系统声音输出设备与音量'}

        if shutil.which('aplay'):
            tmp = f'/tmp/caos_spk_test_{os.getpid()}_{int(time.time() * 1000)}.wav'
            try:
                with open(tmp, 'wb') as fh:
                    fh.write(_pcm_to_wav_bytes(_synth_chime_pcm(44100, 1), 44100, 1))
                proc = subprocess.run(['aplay', '-q', tmp], capture_output=True,
                                      text=True, timeout=6.0)
                if proc.returncode != 0:
                    return {'ok': False, 'detail': f'aplay 播放失败：{(proc.stderr or "").strip()[:120]}'}
                return {'ok': True, 'device': 'aplay 默认输出',
                        'detail': '已通过本机扬声器（aplay）播放测试音；请确认现场外放设备听到了「叮-咚」声'}
            finally:
                try:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
                except Exception:
                    pass
        return {'ok': False, 'detail': f'本机无法播放测试音：缺少可用的声卡播放设备或 aplay（sounddevice：{sd_err or "未安装/不可用"}）'}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'detail': f'播放测试音失败：{exc}'}
    finally:
        _SPK_PLAY_LOCK.release()


def _usb_serial_ports() -> List[str]:
    return _serial_ports()

def probe_nfc_summary(config_manager: Any = None) -> Dict[str, Any]:
    """NFC 读卡环境汇总：PC/SC 感应读卡器、PN532 串口、免驱 HID 键盘模拟读卡器三种链路。"""
    try:
        from biometrics.nfc_reader import probe_nfc_cached
        info = probe_nfc_cached(config_manager) or {}
    except Exception as exc:  # noqa: BLE001
        return {
            'ok': False, 'device': '—', 'devices': [], 'hid_supported': True,
            'detail': f'NFC 探测异常：{exc}',
            'modes': {'hid_keyboard': {'ok': True, 'detail': '免驱 USB 键盘读卡器可在输入框刷卡'}},
        }
    pcsc = info.get('pcsc') or {}
    uart = info.get('uart') or {}
    pcsc_names = [str(x) for x in (pcsc.get('readers') or [])]
    uart_port = str(uart.get('port') or '')
    devices = list(pcsc_names) + ([uart_port] if uart_port else [])
    selected = str(pcsc.get('selected_reader') or (pcsc_names[0] if pcsc_names else ''))
    modes = {
        'pcsc': {'ok': bool(pcsc.get('ok')), 'detail': ('已连接：' + selected) if pcsc.get('ok') else '未连接 PC/SC 感应读卡器'},
        'uart_pn532': {
            'ok': bool(uart_port and os.path.exists(uart_port)),
            'port': uart_port,
            'configured': bool(uart_port),
            'serial_candidates': list(uart.get('serial_candidates') or []),
            'detail': (f'已配置串口 {uart_port}') if uart_port else '未配置 PN532 串口',
        },
        'hid_keyboard': {
            'ok': True,
            'detail': '免驱 USB 键盘模拟读卡器在系统中表现为键盘设备，光标聚焦输入框刷卡即可（系统不单独枚举型号）',
        },
    }
    return {
        'ok': bool(info.get('ok')),
        'device': selected or uart_port or '键盘 HID 输入',
        'devices': devices,
        'hid_supported': True,
        'detail': str(info.get('summary') or ''),
        'modes': modes,
    }



def _hardware_section(config_manager: Any = None) -> Dict[str, str]:
    try:
        if config_manager is not None:
            section = config_manager.get_section('Hardware') or {}
            return {str(k).strip().lower(): str(v).strip() for k, v in section.items()}
    except Exception:
        pass
    return {}


def probe_fingerprint(config_manager: Any = None) -> Dict[str, Any]:
    """探测指纹采集器硬件是否在场。

    注意：通用 USB 转串口芯片（CH340/CP2102/FTDI 等，/dev/ttyUSB* 或 /dev/ttyACM*）
    同样可能是 PN532 NFC 等串口模块，绝不能仅凭串口存在就判定有指纹采集器。
    """
    hw_cfg = _hardware_section(config_manager)
    cfg_port = hw_cfg.get('fingerprint_port') or hw_cfg.get('fingerprint_serial') or ''
    if cfg_port:
        ports = _serial_ports()
        exists = os.path.exists(cfg_port) or cfg_port in ports
        return {
            'ok': bool(exists),
            'configured': True,
            'port': cfg_port,
            'device': cfg_port if exists else '—',
            'devices': [cfg_port] if exists else [],
            'candidate_ports': ports,
            'detail': (f'按配置启用指纹串口 {cfg_port}（节点存在；具体实时取像能力以已接入驱动为准）'
                       if exists else f'配置的指纹串口 {cfg_port} 当前不存在（设备未接好或路径变化）'),
        }
    # 熵基 ZKTeco USB 指纹采集器（Live 20R 1b55:0120 / Live 10R 1b55:0124）：纯 USB、不占串口，
    # 是当前仓库唯一接入了实时采集驱动的指纹硬件（biometrics/fingerprint_capture.py）。
    zk_devs = _zkteco_fingerprint_devices()
    if zk_devs:
        return _zkteco_probe_result(zk_devs[0])
    # 其他拔插式采集器驱动（biometrics/fingerprint_collectors 插件）：按注册表当前生效项兜底
    try:
        from biometrics.fingerprint_collectors import registry as _fp_reg
        act = _fp_reg.resolve_active()
        if act.get('ok'):
            dev = act.get('device')
            drv = act.get('driver')
            coll = act.get('collector') or {}
            if dev is not None and drv is not None:
                vendor = (drv.vendor or '').strip().lower()
                return {
                    'ok': True,
                    'device': f'{dev.name}（{drv.display_name}）',
                    'detail': dev.detail or f'{dev.name} 在线',
                    'devices': [dev.name],
                    'vendor': vendor or drv.driver_id,
                    'model': dev.model or dev.name,
                    'serial': dev.serial,
                    'usb_node': dev.location if str(dev.location).startswith('/dev/') else '',
                    'node_accessible': True if dev.online else False,
                    'candidate_ports': [],
                    'collector_id': coll.get('id', ''),
                    'driver_id': drv.driver_id,
                    'device_key': dev.key,
                }
    except Exception:
        pass
    if _is_windows():
        devices = _windows_pnp()
        names = [str(d.get('FriendlyName') or '') for d in devices
                 if str(d.get('Class') or '') == 'Biometric']
        # Windows Hello 的人脸/虹膜也归在 Biometric 类，不能算指纹
        bios = [n for n in names if n and any(
            key in n.lower() for key in ('finger', 'fingerprint', 'touch id'))
            and not any(key in n.lower() for key in ('face', 'facial', 'iris', 'camera'))]
        if bios:
            return {'ok': True, 'device': bios[0], 'detail': f'{len(bios)} 个 Windows 指纹设备',
                    'devices': bios}
        ports = _serial_ports()
        named = []
        try:
            from serial.tools import list_ports  # type: ignore
            for p in list_ports.comports():
                desc = f'{p.description or ""} {p.manufacturer or ""}'.lower()
                if any(key in desc for key in ('finger', 'biometric')):
                    named.append(f'{p.device}（{p.description}）')
        except Exception:
            pass
        if named:
            return {'ok': True, 'device': named[0], 'detail': '串口指纹设备', 'devices': named}
        detail = '没有发现指纹采集器'
        if names:
            detail += '（Windows Hello 人脸/虹膜不算指纹）'
        if ports:
            detail += f'；有 {len(ports)} 个串口，但未识别为指纹设备'
        return {'ok': False, 'device': '—', 'detail': detail, 'devices': names + ports}
    if _is_macos():
        names = _mac_names('SPUSBDataType')
        hits = [n for n in names
                if any(key in n.lower() for key in ('fingerprint', 'biometric', 'touch id'))]
        if hits:
            return {'ok': True, 'device': hits[0], 'detail': f'{len(hits)} 个 USB 生物识别设备',
                    'devices': hits}
        return {'ok': False, 'device': '—',
                'detail': '没有发现 USB 指纹采集器；Mac 内置 Touch ID 由系统独占，应用无法直接采集',
                'devices': []}
    # Linux：优先看串口描述是否明确是指纹模组；否则只看通用串口不判 True
    ports = _serial_ports()
    named: List[str] = []
    try:
        from serial.tools import list_ports  # type: ignore
        for p in list_ports.comports():
            desc = f'{p.description or ""} {getattr(p, "product", "") or ""} {p.manufacturer or ""}'.lower()
            if any(key in desc for key in ('finger', 'as608', 'r503', 'biometric')) and not any(
                    k in desc for k in ('face', 'iris', 'nfc')):
                label = f'{p.device}（{p.description}）' if p.description else p.device
                if label not in named:
                    named.append(label)
    except Exception:
        pass
    if named:
        return {'ok': True, 'device': named[0], 'detail': '串口指纹设备（名称匹配）',
                'devices': named, 'candidate_ports': ports}
    if ports:
        return {
            'ok': False, 'device': '—', 'devices': ports, 'candidate_ports': ports,
            'detail': (f'发现 {len(ports)} 个通用串口设备（{"、".join(ports[:3])}），但通用 USB 串口不能等同于指纹采集器'
                       '（也可能是 NFC/其他串口模块）；若确认为指纹模组，请在配置 [Hardware] fingerprint_port 指定串口'),
        }
    return {'ok': False, 'device': '—', 'detail': '没有发现指纹采集器', 'devices': [], 'candidate_ports': []}


def probe_ir_camera() -> Dict[str, Any]:
    """IR/热成像/深度摄像头：Linux 看 v4l2 名称，Windows/macOS 看设备名。"""
    if _is_windows():
        names = [str(d.get('FriendlyName') or '') for d in _windows_pnp()
                 if str(d.get('Class') or '') in ('Camera', 'Image')]
        hits = [n for n in names if n and any(
            key in n.lower() for key in ('ir ', 'infrared', 'hello', 'depth', 'thermal', 'tof'))]
        if hits:
            return {'ok': True, 'device': hits[0], 'detail': '；'.join(hits[:3]), 'devices': hits}
        return {'ok': False, 'device': '—',
                'detail': '没有识别到 IR/热成像/深度摄像头（仅有普通摄像头）', 'devices': names}
    if _is_macos():
        names = _mac_names('SPCameraDataType')
        hits = [n for n in names if any(
            key in n.lower() for key in ('infrared', 'depth', 'thermal', 'truedepth'))]
        if hits:
            return {'ok': True, 'device': hits[0], 'detail': '；'.join(hits[:3]), 'devices': names}
        return {'ok': False, 'device': '—',
                'detail': '没有识别到 IR/深度摄像头（仅有普通摄像头）', 'devices': names}
    names = _linux_video_names()
    hits = [n for n in names if any(
        key in n.lower() for key in ('ir camera', 'ir_camera', 'infrared', 'ir_', '_ir', 'infra', 'thermal', 'depth', 'tof'))]
    if hits:
        return {'ok': True, 'device': hits[0], 'detail': '；'.join(hits[:3]), 'devices': names}
    return {'ok': False, 'device': '—',
            'detail': '没有识别到 IR/热成像摄像头（仅有普通视频节点）', 'devices': names}


def _input_names() -> List[str]:
    names = []
    for path in sorted(glob.glob('/sys/class/input/event*/device/name')):
        try:
            with open(path, encoding='utf-8') as fh:
                names.append(fh.read().strip())
        except Exception:
            pass
    return names


def _parse_hex_bitmask(text: str) -> int:
    """解析 Linux sysfs capabilities 的十六进制位掩码（空格分隔字，高字在前）。"""
    tokens = str(text or '').split()
    if not tokens:
        return 0
    word_bits = 64 if struct.calcsize('L') == 8 else 32
    mask = (1 << word_bits) - 1
    value = 0
    for idx, tok in enumerate(reversed(tokens)):
        try:
            value |= (int(tok, 16) & mask) << (idx * word_bits)
        except ValueError:
            continue
    return value


def _read_sys_int_hex(path: str) -> int:
    try:
        with open(path, encoding='utf-8', errors='replace') as fh:
            return _parse_hex_bitmask(fh.read())
    except Exception:
        return 0


def _linux_input_inventory() -> Dict[str, List[str]]:
    """按 Linux input 能力位与 INPUT_PROP 区分：真触摸屏、触控板、手写笔/数位板、鼠标。

    修正两类旧误判：
    1) 旧逻辑名字含 'touch' 即算触屏，会把笔记本/外接触控板（TouchPad）误判为触摸屏；
    2) 旧逻辑只靠名字关键字，Goodix / Ilitek / Atmel MXT 等树莓派 I2C 触控屏型号名不含 'touch' 而漏报。
    """
    def fetch():
        touch, pad, pen, mouse = [], [], [], []
        for dev_dir in sorted(glob.glob('/sys/class/input/event*/device')):
            name = _read_first([os.path.join(dev_dir, 'name')]) or os.path.basename(os.path.dirname(dev_dir))
            abs_mask = _read_sys_int_hex(os.path.join(dev_dir, 'capabilities', 'abs'))
            key_mask = _read_sys_int_hex(os.path.join(dev_dir, 'capabilities', 'key'))
            prop_mask = _read_sys_int_hex(os.path.join(dev_dir, 'capabilities', 'prop'))
            name_l = name.lower()

            has_mt_x = bool(abs_mask & (1 << 0x35))           # ABS_MT_POSITION_X
            has_x = bool(abs_mask & (1 << 0x00))              # ABS_X
            has_btn_left = bool(key_mask & (1 << 0x110))      # BTN_LEFT
            has_btn_touch = bool(key_mask & (1 << 0x14A))     # BTN_TOUCH
            has_pen_tool = bool(key_mask & (1 << 0x140))      # BTN_TOOL_PEN
            prop_direct = bool(prop_mask & (1 << 1))          # INPUT_PROP_DIRECT
            prop_pointer = bool(prop_mask & (1 << 0))         # INPUT_PROP_POINTER

            name_pad = any(k in name_l for k in ('touchpad', 'trackpad', 'touch pad'))
            name_ts = any(k in name_l for k in (
                'touchscreen', 'touch screen', 'touch_screen', 'touch-panel', 'touchpanel',
                'goodix', 'ilitek', 'atmel_mxt', 'focaltech', 'edt-ft', 'ft5x06', 'cyttsp', 'gt9xx'))
            is_pen = not name_pad and (has_pen_tool or any(
                k in name_l for k in ('stylus', 'digitizer', 'pen tablet', 'pen input', 'wacom', 'huion', 'xp-pen', 'xppen')))
            is_pad = name_pad or (has_mt_x and prop_pointer and not prop_direct and has_btn_left)
            is_ts = (not is_pad and not is_pen and (
                name_ts or (has_mt_x and prop_direct)
                or (has_mt_x and not has_btn_left and 'mouse' not in name_l)
                or (has_x and has_btn_touch and prop_direct)
            ))
            if is_pen:
                if name not in pen:
                    pen.append(name)
            elif is_pad:
                if name not in pad:
                    pad.append(name)
            elif is_ts:
                if name not in touch:
                    touch.append(name)
            elif has_btn_left and 'keyboard' not in name_l:
                if name not in mouse:
                    mouse.append(name)
        # 补充只注册了 mouse 节点而 event 未归类的情况
        for mpath in sorted(glob.glob('/sys/class/input/mouse*/device/name')):
            mname = _read_first([mpath])
            if mname and mname not in mouse and mname not in pad and mname not in touch and mname not in pen:
                mouse.append(mname)
        return {'touch': touch, 'touchpad': pad, 'pen': pen, 'mouse': mouse}
    return _cached('linux_input_inventory', 10.0, fetch)


def _windows_input_inventory() -> Dict[str, List[str]]:
    hid = [str(d.get('FriendlyName') or '') for d in _windows_pnp()
           if str(d.get('Class') or '') == 'HIDClass' and d.get('FriendlyName')]
    touch = [n for n in hid if any(k in n.lower() for k in ('touch screen', 'touchscreen'))
             or ('digitizer' in n.lower() and 'touch pad' not in n.lower() and 'touchpad' not in n.lower()
                 and 'pen' not in n.lower() and 'stylus' not in n.lower())]
    pad = [n for n in hid if any(k in n.lower() for k in ('touchpad', 'trackpad', 'touch pad'))]
    pen = [n for n in hid if any(k in n.lower() for k in ('stylus', 'pen input', 'pen tablet'))]
    mice = [str(d.get('FriendlyName') or '') for d in _windows_pnp() if str(d.get('Class') or '') == 'Mouse' and d.get('FriendlyName')]
    return {'touch': touch, 'touchpad': pad, 'pen': pen, 'mouse': mice}


def probe_touch_panel() -> Dict[str, Any]:
    """探测触摸屏（不含触控板）；触控板归入签名 mouse/touchpad 通道而非 touch 硬件。"""
    if _is_windows():
        inv = _windows_input_inventory()
        hits, pads = inv['touch'], inv['touchpad']
        all_names = hits + pads
        if hits:
            return {'ok': True, 'device': hits[0], 'detail': f'{len(hits)} 个触摸屏设备',
                    'devices': hits, 'touchpads': pads}
        detail = '没有触摸屏'
        if pads:
            detail += f'（检测到触控板 {len(pads)} 个，触控板走触控板/鼠标指针通道，不算触摸屏）'
        return {'ok': False, 'device': '—', 'detail': detail, 'devices': all_names, 'touchpads': pads}
    if _is_macos():
        names = _mac_names('SPUSBDataType')
        hits = [n for n in names if any(
            key in n.lower() for key in ('touch screen', 'touchscreen'))]
        if hits:
            return {'ok': True, 'device': hits[0], 'detail': f'{len(hits)} 个外接触摸屏',
                    'devices': hits, 'touchpads': []}
        return {'ok': False, 'device': '—', 'detail': '没有外接触摸屏（MacBook 内置触控板不算触摸屏）',
                'devices': names, 'touchpads': []}
    inv = _linux_input_inventory()
    hits, pads = inv['touch'], inv['touchpad']
    if hits:
        return {'ok': True, 'device': hits[0], 'detail': f'{len(hits)} 个触摸屏输入节点：' + '、'.join(hits[:2]),
                'devices': hits, 'touchpads': pads}
    detail = '没有触摸屏'
    if pads:
        detail += f'（当前仅有触控板：{"、".join(pads[:2])}，不算触摸屏）'
    else:
        detail += '（当前输入设备为鼠标/键盘）'
    return {'ok': False, 'device': '—', 'detail': detail, 'devices': inv['mouse'] + pads, 'touchpads': pads}


def probe_pointer_inputs() -> Dict[str, Dict[str, Any]]:
    """签名 4 通道在本机输入硬件上的支持情况：mouse / touchpad / touch / pen。"""
    inv = _windows_input_inventory() if _is_windows() else (
        {'touch': [], 'touchpad': [], 'pen': [], 'mouse': []} if _is_macos() else _linux_input_inventory())
    touch_probe = probe_touch_panel()
    if _is_macos():
        touch_names = touch_probe.get('devices') if touch_probe.get('ok') else []
        pen_names = [n for n in _mac_names('SPUSBDataType') if any(
            k in n.lower() for k in ('stylus', 'wacom', 'huion', 'xp-pen', 'tablet'))]
        model = str((_machine_info() or {}).get('model') or '')
        pad_ok = 'macbook' in model.lower()
        pad_names = ['MacBook 内置触控板'] if pad_ok else []
        mouse_names = ['系统指针（鼠标/触控板）']
    else:
        touch_names = list(touch_probe.get('devices') or []) if touch_probe.get('ok') else []
        pad_names = list(inv['touchpad'])
        pen_names = list(inv['pen'])
        mouse_names = list(inv['mouse'])
        if not mouse_names and (pad_names or _is_windows() or _is_macos()):
            mouse_names = ['默认系统鼠标指针']
    return {
        'mouse': {
            'ok': bool(mouse_names), 'devices': mouse_names,
            'detail': (f'检测到鼠标/指针输入（{len(mouse_names)} 个）' if mouse_names else '未检测到鼠标指针输入'),
        },
        'touchpad': {
            'ok': bool(pad_names), 'devices': pad_names,
            'detail': (f'检测到触控板：{"、".join(pad_names[:2])}' if pad_names else '未检测到触控板'),
        },
        'touch': {
            'ok': bool(touch_probe.get('ok')), 'devices': touch_names,
            'detail': str(touch_probe.get('detail') or ''),
        },
        'pen': {
            'ok': bool(pen_names), 'devices': pen_names,
            'detail': (f'检测到触控笔/手写笔输入：{"、".join(pen_names[:2])}' if pen_names else '未检测到触控笔/数位笔'),
        },
    }




def system_profile() -> Dict[str, Any]:
    """本机“硬件详情”：系统、CPU、内存、存储、序列号与采集设备。"""
    system = platform.system()
    pretty = {'Windows': 'Windows', 'Darwin': 'macOS', 'Linux': 'Linux'}.get(system, system or '未知')
    machine = _machine_info()
    disk = _disk_info() or {}
    usb_count = _usb_count()
    return {
        'system': pretty,
        'release': platform.release(),
        'machine': platform.machine(),
        'processor': platform.processor() or platform.machine(),
        'cpu_count': os.cpu_count() or 0,
        'memory_gb': _memory_gb(),
        'storage_info': disk.get('label') or '',
        'storage_total_gb': disk.get('total_gb'),
        'storage_used_gb': disk.get('used_gb'),
        'storage_free_gb': disk.get('free_gb'),
        'storage_percent': disk.get('percent'),
        'expansion_slots': f'USB 设备 {usb_count} 个' if usb_count else '',
        'model': machine.get('model') or '',
        'manufacturer': machine.get('manufacturer') or '',
        'serial_number': machine.get('serial_number') or '',
        'production_date': machine.get('production_date') or '',
        'camera': _camera_devices(),
        'camera_label': '视频节点' if system == 'Linux' else '摄像头',
        'microphone': _mic_devices(),
        'speakers': _speaker_output_names(),
        'touchscreens': probe_touch_panel().get('devices') if probe_touch_panel().get('ok') else [],
        'serial': _serial_ports(),
    }


def runtime_metrics() -> Dict[str, Any]:
    """仪表盘用的轻量运行指标；psutil 缺失时返回空值，不影响页面。"""
    metrics = {
        'cpu_percent': None,
        'cpu_count': None,
        'memory_percent': None,
        'memory_used_gb': None,
        'memory_total_gb': None,
        'storage_percent': None,
        'storage_used_gb': None,
        'storage_total_gb': None,
        'process_uptime': '',
        'process_memory_mb': None,
        'thread_count': None,
        'boot_time': '',
    }
    try:
        import psutil
    except Exception:
        return metrics
    try:
        metrics['cpu_percent'] = round(psutil.cpu_percent(interval=0.15), 1)
        metrics['cpu_count'] = psutil.cpu_count(logical=True) or 0
        mem = psutil.virtual_memory()
        metrics['memory_percent'] = round(mem.percent, 1)
        metrics['memory_used_gb'] = round(mem.used / (1024 ** 3), 1)
        metrics['memory_total_gb'] = round(mem.total / (1024 ** 3), 1)
        disk = psutil.disk_usage(os.path.abspath(os.sep))
        metrics['storage_percent'] = round(disk.percent, 1)
        metrics['storage_used_gb'] = round(disk.used / (1024 ** 3), 1)
        metrics['storage_total_gb'] = round(disk.total / (1024 ** 3), 1)
        proc = psutil.Process(os.getpid())
        seconds = max(0, int(time.time() - proc.create_time()))
        days, rem = divmod(seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, _ = divmod(rem, 60)
        metrics['process_uptime'] = (
            f'{days} 天 {hours} 小时 {minutes} 分' if days else f'{hours} 小时 {minutes} 分'
        )
        try:
            metrics['process_memory_mb'] = round(proc.memory_info().rss / (1024 ** 2), 1)
            metrics['thread_count'] = int(proc.num_threads())
        except Exception:
            pass
        metrics['boot_time'] = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(psutil.boot_time()))
    except Exception:
        pass
    return metrics


def probe_all(config_manager: Any = None, refresh: bool = False, *, open_camera: bool = False) -> Dict[str, Any]:
    """一次探完所有采集硬件（含扬声器、NFC），并给出每个模态是否具备采集条件。

    ``refresh=True`` 清空探测缓存立即重扫（供「重新检测硬件」按钮使用）。
    默认 ``open_camera=False`` 只枚举摄像头节点、绝不打开 ``VideoCapture``，避免设备管理页轮询
    ``/api/hardware/status`` 时抢占/干扰边缘识别主进程的摄像头画面。
    """
    if refresh:
        clear_probe_cache()
    results = {
        'camera': probe_camera() if open_camera else probe_camera_nodes(),
        'microphone': probe_microphone(),
        'speaker': probe_speaker(),
        'fingerprint': probe_fingerprint(config_manager),
        'ir_camera': probe_ir_camera(),
        'fundus_camera': probe_ir_camera(),
        'touch_panel': probe_touch_panel(),
        'nfc': probe_nfc_summary(config_manager),
    }
    try:
        from biometrics.presence import probe_presence
        results['presence_sensor'] = probe_presence(config_manager, probe_handshake=False)
    except Exception as exc:
        results['presence_sensor'] = {'ok': False, 'supported': False, 'detail': f'人体存在传感器探测异常：{exc}'}
    try:
        from biometrics.backlight import probe_backlight
        results['backlight'] = probe_backlight()
    except Exception as exc:
        results['backlight'] = {'ok': False, 'supported': False, 'detail': f'屏幕背光探测异常：{exc}'}
    manual = _hardware_section(config_manager)
    modalities: Dict[str, Any] = {}
    for modality, (hardware, label) in MODALITY_HARDWARE.items():
        if modality == 'signature':
            # 签名与 mfa.factor_catalog 口径一致：鼠标/触控板/触屏/手写笔任一即可，绝不因无触屏判不可用
            pi = probe_pointer_inputs()
            labels = {'mouse': '鼠标', 'touchpad': '触控板', 'touch': '触摸屏', 'pen': '手写笔'}
            ok_chs = [ck for ck in ('mouse', 'touchpad', 'touch', 'pen') if (pi.get(ck) or {}).get('ok')]
            probe = {
                'ok': bool(ok_chs),
                'device': '、'.join(labels[c] for c in ok_chs[:2]) or '—',
                'detail': ('可用书写输入：' + '、'.join(labels[c] for c in ok_chs)) if ok_chs
                          else '未检测到鼠标/触控板/触摸屏/手写笔等书写输入设备',
                'devices': [(pi.get(c) or {}).get('detail', '') for c in ok_chs],
            }
            entry_extra = {
                'channels': {
                    ck: {'ok': bool((pi.get(ck) or {}).get('ok')), 'detail': str((pi.get(ck) or {}).get('detail') or '')}
                    for ck in ('mouse', 'touchpad', 'touch', 'pen')
                }
            }
        else:
            probe = dict(results.get(hardware) or {'ok': False, 'detail': '未知硬件'})
            entry_extra = {}
        override = manual.get(modality)
        if override:
            probe['manual'] = override
            probe['ok'] = override.lower() not in ('0', 'false', 'no', 'off', 'none', '')
            probe['detail'] = f'手工登记：{override}'
        entry = {
            'hardware': hardware,
            'hardware_label': label,
            'ok': bool(probe.get('ok')),
            'device': probe.get('device', ''),
            'detail': probe.get('detail', ''),
            'devices': probe.get('devices', []),
        }
        entry.update(entry_extra)
        modalities[modality] = entry
    # NFC（持有物因子）也放入模态采集条件，硬件键对应 hardware['nfc']
    modalities['nfc'] = {
        'hardware': 'nfc', 'hardware_label': 'NFC 读卡器',
        'ok': bool(results['nfc'].get('ok')), 'device': results['nfc'].get('device', ''),
        'detail': results['nfc'].get('detail', ''), 'devices': results['nfc'].get('devices', []),
    }
    return {
        'hardware': results, 'modalities': modalities,
        'pointer_inputs': probe_pointer_inputs(), 'platform': system_profile(),
        'probed_at': time.time(),
    }


# ---------------------------------------------------------------------------
# 统一「模态能力矩阵」：算法引擎可用 / 采集硬件在场 / 实时录入与实时核验链路 三层分离
# ---------------------------------------------------------------------------

_MOD_CAP_ORDER = [
    ('face', '人脸'), ('signature', '签名'), ('voiceprint', '声纹'), ('nfc', 'NFC 门禁卡'),
    ('fingerprint', '指纹'), ('iris', '虹膜'), ('palmprint', '掌纹'), ('vein', '指静脉'),
    ('retina', '视网膜'), ('gait', '步态'),
]


def modality_capability_report(
    config_manager: Any = None,
    registry: Any = None,
    *,
    camera_ok: Optional[bool] = None,
    include_camera_open_probe: bool = False,
) -> List[Dict[str, Any]]:
    """回答三件事（互不混淆）：

    1. ``engine_ok``：算法引擎能不能跑（如 OpenCV / InsightFace 是否就绪）；
    2. ``hardware_ok``：本机对应采集硬件是否检测到（摄像头节点、麦克风、扬声器、触摸屏、读卡器等）；
    3. ``edge_live_enroll`` / ``edge_live_verify`` / ``web_browser_enroll``：
       代码当前是否真正支持从该硬件实时采集录入/核验，还是只支持导入文件联调。
    本函数默认不打开摄像头取流（``include_camera_open_probe=False``），避免干扰边缘端正在运行的人脸识别画面。
    """
    mic = probe_microphone()
    pi = probe_pointer_inputs()
    touch = probe_touch_panel()
    fp = probe_fingerprint(config_manager)
    fp_live_ok, fp_live_reason = fingerprint_live_status(config_manager)
    ir = probe_ir_camera()
    nfc = probe_nfc_summary(config_manager)
    cam_nodes = _camera_devices()
    cam_present = bool(camera_ok) if camera_ok is not None else bool(cam_nodes)

    engine_cache: Dict[str, tuple] = {}

    def _engine(mod: str) -> tuple:
        if mod == 'nfc':
            return True, 'NFC 卡号匹配引擎内置可用（持有物因子，非生物特征）'
        if mod in engine_cache:
            return engine_cache[mod]
        ok, reason = True, '算法引擎可用'
        if registry is not None:
            try:
                ok, reason = registry.resolve(mod).check_available()
                ok = bool(ok)
                reason = str(reason or ('算法引擎可用' if ok else '算法引擎不可用'))
            except Exception as exc:  # noqa: BLE001
                ok, reason = False, f'引擎检查异常：{exc}'
        engine_cache[mod] = (ok, reason)
        return ok, reason

    # 各模态所需采集硬件描述
    hw_map = {
        'face': ('camera', '摄像头', cam_present,
                 (f'检测到 {len(cam_nodes)} 个视频输入节点：{"、".join(cam_nodes[:2])}' if cam_nodes
                  else '未检测到摄像头节点（若摄像头被独占占用中，请先确认边缘端主程序画面正常）')),
        'voiceprint': ('microphone', '麦克风', bool(mic.get('ok')),
                       str(mic.get('detail') or '') + ('；设备：' + str(mic.get('device')) if mic.get('ok') else '')),
        'nfc': ('nfc', 'NFC 读卡器', bool(nfc.get('ok')), str(nfc.get('detail') or '')),
        'signature': ('pointer_input', '指针输入（鼠标/触控板/触屏/手写笔任一）',
                      any((pi.get(k) or {}).get('ok') for k in ('mouse', 'touchpad', 'touch', 'pen')),
                      '可用输入：' + ('、'.join(lbl for k, lbl in (('mouse', '鼠标'), ('touchpad', '触控板'), ('touch', '触摸屏'), ('pen', '手写笔'))
                                                       if (pi.get(k) or {}).get('ok')) or '无')),
        'fingerprint': ('fingerprint', '指纹采集器', bool(fp.get('ok')), str(fp.get('detail') or '')),
        'iris': ('ir_camera', '近红外虹膜相机', bool(ir.get('ok')), str(ir.get('detail') or '')),
        'palmprint': ('ir_camera', '掌纹/掌静脉采集设备', bool(ir.get('ok')), str(ir.get('detail') or '')),
        'vein': ('ir_camera', '近红外指静脉模组', bool(ir.get('ok')), str(ir.get('detail') or '')),
        'retina': ('fundus_camera', '眼底/视网膜成像相机', bool(ir.get('ok')),
                   str(ir.get('detail') or '') + '（以近红外/深度成像节点近似判断，未单独确认眼底相机光路）'),
        'gait': ('camera', '摄像头（步态）', cam_present, '步态需 3~5 秒连续行走视频序列'),
    }
    if include_camera_open_probe:
        c_open = probe_camera()
        hk, hl, _, _ = hw_map['face']
        hw_map['face'] = (hk, hl, bool(c_open.get('ok')), str(c_open.get('detail') or ''))

    out: List[Dict[str, Any]] = []
    for mod, label in _MOD_CAP_ORDER:
        hk, hlabel, hok, hdetail = hw_map[mod]
        eok, edetail = _engine(mod)
        is_bio = mod != 'nfc'
        channels_info = None

        if mod == 'face':
            en_ok = bool(hok)
            en_reason = ('本机摄像头实时取景采集（人脸注册/人脸管理入口）' if en_ok else '未检测到本机摄像头，无法现场实采')
            en_entry = '边缘端「注册 / 人脸管理」页摄像头采集'
            ver_ok = bool(hok)
            ver_reason = '主摄像头现场刷脸核验' if ver_ok else '本机无可用摄像头'
            wb = {'supported': True, 'kind': 'camera', 'allow_file_import': True,
                  'reason': '使用当前浏览器所在设备（电脑/手机）的摄像头实时拍照，也可导入照片；需 HTTPS 或 localhost 安全上下文'}
        elif mod == 'signature':
            en_ok = bool(hok)
            en_reason = ('签名板现场实时手写（已具备输入：' + hdetail.replace('可用输入：', '') + '）' if en_ok
                         else '未检测到可用指针书写输入设备')
            en_entry = '终端管理台「多模态录入 → 手写签名」'
            ver_ok = True
            ver_reason = '手写签名板现场实时书写（鼠标/触控板/触屏/手写笔任一即可，无需专用硬件）'
            channels_info = {k: {'ok': bool((pi.get(k) or {}).get('ok')), 'detail': str((pi.get(k) or {}).get('detail') or '')}
                             for k in ('mouse', 'touchpad', 'touch', 'pen')}
            wb = {'supported': True, 'kind': 'draw', 'allow_file_import': False,
                  'reason': '当前浏览器米字签名板直接手写；手机/平板默认触摸屏（touch）通道，鼠标/触控板/手写笔分开建模'}
        elif mod == 'voiceprint':
            en_ok = bool(mic.get('ok'))
            en_reason = (f"本机麦克风现场实采可用（{mic.get('device', '默认麦克风')}）" if en_ok
                         else f"本机未检测到麦克风（{mic.get('detail', '')}）；边缘端禁止导入音频文件，只能接麦克风实采")
            en_entry = '终端管理台「多模态录入 → 声纹」或 Kiosk 声纹页麦克风现场录音'
            ver_ok = bool(mic.get('ok'))
            ver_reason = ('现场麦克风实采核验可用' if ver_ok else '本机无麦克风，现场声纹核验不可用（仅支持麦克风实采）')
            wb = {'supported': True, 'kind': 'audio', 'allow_file_import': True,
                  'reason': '使用当前浏览器所在设备的麦克风实时录音，或导入 WAV（录音在浏览器端，与服务器有无麦克风无关）'}
        elif mod == 'nfc':
            en_ok = True
            pcsc_ok = bool(((nfc.get('modes') or {}).get('pcsc') or {}).get('ok'))
            uart_ok = bool(((nfc.get('modes') or {}).get('uart_pn532') or {}).get('ok'))
            if pcsc_ok or uart_ok:
                en_reason = '已检测到自动感应读卡器，可刷卡实时读取卡号绑定'
            else:
                en_reason = ('未检测到 PC/SC 或已配置的 PN532 自动读卡器；若有免驱 USB 键盘读卡器可在输入框刷卡，'
                             '或手动登记已知卡号（手动填号不属于自动读卡器实采）')
            en_entry = '终端管理台「多模态录入 → NFC 门禁卡」或 Web「多因子/NFC 卡管理」'
            ver_ok = True
            ver_reason = ('支持刷卡核验（键盘读卡器/PC/SC/串口）' + ('；当前已有自动感应读卡器' if (pcsc_ok or uart_ok)
                                                                    else '；当前未接自动读卡器时依赖免驱键盘读卡器'))
            wb = {'supported': False, 'kind': '', 'allow_file_import': False,
                  'reason': '普通电脑/手机浏览器不能直接读取门禁 IC 卡芯片 UID；请在 Web「NFC 卡管理」手动填卡号或在边缘端读卡器刷卡绑定'}
        elif mod == 'fingerprint':
            # 指纹：已接入 ZKTeco Live 20R 实时采集（biometrics/fingerprint_capture.py）。
            # 只有「驱动就绪 + 采集器在线可读写」时才算现场实时录入/核验可用；否则如实按文件联调标注。
            en_ok = bool(fp_live_ok and hok)
            ver_ok = bool(fp_live_ok and hok)
            if en_ok:
                en_reason = (f'本机 ZKTeco 指纹采集器现场实时采集可用（{fp_live_reason}）：'
                             '按压采集 300×400 灰度图后由指纹引擎提取细节点模板入库')
                en_entry = '终端管理台「录入认证特征与 NFC 卡 → 指纹」现场按压采集'
                ver_reason = f'主屏多因子核验弹窗「指纹」现场按压采集并 1:1 比对（{fp_live_reason}）'
            else:
                en_reason = ('指纹实时采集不可用：当前仅支持导入采集器导出的图像文件做算法联调，'
                             '不支持边缘端从硬件实时录入（原因：' + (fp_live_reason or hdetail) + '）')
                en_entry = '终端管理台「录入认证特征与 NFC 卡 → 指纹 → 导入文件联调」（非实时硬件采集）'
                ver_reason = ('边缘端指纹实时核验不可用（' + (fp_live_reason or hdetail) +
                              '）；为避免配入门禁策略后现场无控件可采，暂不开放作为门禁现场策略因子')
            wb = {'supported': False, 'kind': '', 'allow_file_import': True,
                  'reason': '浏览器无法直接访问 USB 指纹采集器：Web 端仅支持导入采集器导出的 500dpi 灰度指纹图像'
                            '（PNG/JPG/BMP）做模板联调，现场实时采集请在接有 Live 20R 的边缘终端完成'}
        else:
            # 掌纹 / 静脉 / 虹膜 / 视网膜 / 步态：算法可用，但尚未接传感器实时采集驱动
            en_ok = False
            src_kind = '视频文件' if mod == 'gait' else '图像文件'
            en_reason = (f'尚未接入{label}传感器的实时取像驱动：当前仅支持导入采集器导出的{src_kind}做算法联调，'
                         '不支持边缘端从硬件实时录入' +
                         ('（当前硬件状态：' + ('已检测到相关采集设备节点' if hok else '未检测到对应专用硬件') + '）'))
            en_entry = '终端管理台「多模态录入 → 导入文件联调」（非实时硬件采集）'
            ver_ok = False
            ver_reason = ('边缘端多因子核验弹窗尚未接入该模态的现场采集控件；若配入门禁策略（尤其「全部通过」）会导致现场无法核验，'
                          '因此暂不开放作为门禁现场策略因子')
            wb = {'supported': False, 'kind': '', 'allow_file_import': True,
                  'reason': f'Web 端仅支持导入专用采集器导出的{src_kind}（普通摄像头照片不能替代{label}专用光学/传感图像）'}

        out.append({
            'modality': mod,
            'label': label,
            'is_biometric': is_bio,
            'engine_ok': bool(eok),
            'engine_detail': edetail,
            'hardware_key': hk,
            'hardware_label': hlabel,
            'hardware_ok': bool(hok),
            'hardware_detail': hdetail,
            'edge_live_enroll': {'supported': bool(en_ok and (mod == 'nfc' or mod in EDGE_LIVE_ENROLL_MODALITIES
                                                               or (mod == 'fingerprint' and fp_live_ok))),
                                 'reason': en_reason, 'entry': en_entry},
            'edge_live_verify': {'supported': bool(ver_ok and (mod in EDGE_LIVE_VERIFY_MODALITIES
                                                                or (mod == 'fingerprint' and fp_live_ok))),
                                 'reason': ver_reason},
            'web_browser_enroll': wb,
            'signature_channels': channels_info,
        })
    return out


def live_modality_status(modality: str, config_manager: Any = None) -> Dict[str, Any]:
    """单模态轻量现场采集状态（只探测该模态所需硬件，供 Qt 下拉切换实时调用，不打开摄像头）。"""
    mod = str(modality or '').strip()
    if mod == 'signature':
        pi = probe_pointer_inputs()
        labels = {'mouse': '鼠标', 'touchpad': '触控板', 'touch': '触摸屏', 'pen': '手写笔'}
        ok_chs = [labels[k] for k in ('mouse', 'touchpad', 'touch', 'pen') if pi.get(k, {}).get('ok')]
        ok = bool(ok_chs)
        return {
            'modality': mod, 'hardware_ok': ok, 'live_enroll_supported': ok, 'live_verify_supported': True,
            'detail': ('当前可用书写输入：' + '、'.join(ok_chs) + '。签名无需专用触屏，鼠标/触控板/触屏/笔均可直接现场书写。'
                       if ok else '未检测到鼠标/触控板/触屏/手写笔等书写输入设备'),
        }
    if mod == 'voiceprint':
        mic = probe_microphone()
        ok = bool(mic.get('ok'))
        return {
            'modality': mod, 'hardware_ok': ok, 'live_enroll_supported': ok, 'live_verify_supported': ok,
            'detail': (f"已检测到麦克风：{mic.get('device', '默认设备')}，可现场麦克风实采（边缘端禁止导入音频文件）。"
                       if ok else f"未检测到本机麦克风（{mic.get('detail', '无录音设备')}）。边缘端声纹仅支持麦克风现场实采、禁止导入文件，"
                                  '请接好麦克风后点击「重新检测」，或前往 Web 云端录入声纹。'),
        }
    if mod == 'nfc':
        nfc = probe_nfc_summary(config_manager)
        auto_ok = bool(nfc.get('ok'))
        return {
            'modality': mod, 'hardware_ok': auto_ok, 'live_enroll_supported': True, 'live_verify_supported': True,
            'detail': (str(nfc.get('detail') or '') + ('；支持读卡器自动感应/键盘刷卡绑定。' if auto_ok
                       else '；未接自动感应读卡器，可聚焦输入框用免驱 USB 键盘读卡器刷卡，或手动登记已知卡号（非自动读卡器实采）。')),
        }
    if mod == 'face':
        c = probe_camera_nodes()
        return {
            'modality': mod, 'hardware_ok': bool(c.get('ok')), 'live_enroll_supported': bool(c.get('ok')),
            'live_verify_supported': bool(c.get('ok')),
            'detail': (str(c.get('detail') or '') + '；实时人脸采集请使用边缘端「注册 / 人脸管理」入口。'),
        }
    # 指纹：Live 20R 已接入实时采集（驱动 + 采集器在线可读写才算可用）
    if mod == 'fingerprint':
        hp = probe_fingerprint(config_manager)
        live_ok, live_reason = fingerprint_live_status(config_manager)
        ok = bool(live_ok and hp.get('ok'))
        return {
            'modality': mod, 'hardware_ok': bool(hp.get('ok')),
            'live_enroll_supported': ok, 'live_verify_supported': ok,
            'detail': ((f'ZKTeco 指纹采集器现场实时采集可用（{live_reason}）。按压采集器取 300×400 灰度图，'
                        '由指纹引擎提取细节点模板。') if ok else
                       (f"硬件状态：{hp.get('detail') or '未检测到指纹采集器'}；"
                        f'实时采集不可用：{live_reason}。当前仅支持导入采集器导出的图像文件做算法联调。')),
        }
    if mod == 'gait':
        hp = probe_camera_nodes()
    else:
        hp = probe_ir_camera()
    hok = bool(hp.get('ok'))
    return {
        'modality': mod, 'hardware_ok': hok, 'live_enroll_supported': False, 'live_verify_supported': False,
        'detail': ('硬件状态：' + ('检测到相关节点（' + str(hp.get('detail') or '') + '）' if hok else '未检测到专用采集硬件（' + str(hp.get('detail') or '') + '）')
                   + f'。尚未接入 {mod} 的传感器实时取像驱动，本处「导入文件/抓当前画面」仅作算法联调，非实时硬件录入。'),
    }


def edge_hardware_capability_bundle(
    config_manager: Any = None,
    registry: Any = None,
    *,
    camera_ok: Optional[bool] = None,
    include_camera_open_probe: bool = False,
    light: bool = False,
) -> Dict[str, Any]:
    """供 Web API 与边缘 Qt 界面共用的「本机硬件 + 模态实时录入/核验能力」完整报告。

    默认 ``include_camera_open_probe=False``：全程只用设备节点/声卡枚举，绝不打开摄像头，
    因此高频刷新也不会抢占或干扰边缘端正在运行的人脸识别摄像头画面。
    ``light=True`` 供高频策略页使用：跳过仅供「硬件详情」展示的重资产库存（磁盘/USB 串口/序列号
    ``system_profile()`` 与重复的 ``modality_capability_report``），保留 ``hardware``、``modalities``、
    ``host_info`` 与 ``platform.system``，避免策略接口单次冷启动数十秒。
    """
    if include_camera_open_probe:
        probe = probe_all(config_manager, open_camera=True)
    else:
        cam_nodes = _camera_devices()
        cam_present = bool(camera_ok) if camera_ok is not None else bool(cam_nodes)
        cam_detail = (f'检测到 {len(cam_nodes)} 个视频输入节点：{"、".join(cam_nodes[:2])}（取景可由边缘端识别主进程占用，属正常）'
                      if cam_nodes else '未检测到视频输入节点')
        hardware = {
            'camera': {'ok': cam_present, 'device': cam_nodes[0] if cam_nodes else '—',
                       'detail': cam_detail, 'devices': cam_nodes, 'node_only': True},
            'microphone': probe_microphone(),
            'speaker': probe_speaker(),
            'fingerprint': probe_fingerprint(config_manager),
            'ir_camera': probe_ir_camera(),
            'fundus_camera': probe_ir_camera(),
            'touch_panel': probe_touch_panel(),
            'nfc': probe_nfc_summary(config_manager),
        }
        try:
            from biometrics.presence import probe_presence
            hardware['presence_sensor'] = _cached(
                'presence_sensor', 2.0, lambda: probe_presence(config_manager, probe_handshake=False))
        except Exception as exc:
            hardware['presence_sensor'] = {'ok': False, 'supported': False, 'detail': f'人体存在传感器探测异常：{exc}'}
        try:
            from biometrics.backlight import probe_backlight
            hardware['backlight'] = _cached('backlight', 4.0, probe_backlight)
        except Exception as exc:
            hardware['backlight'] = {'ok': False, 'supported': False, 'detail': f'屏幕背光探测异常：{exc}'}
        pi = probe_pointer_inputs()
        labels = {'mouse': '鼠标', 'touchpad': '触控板', 'touch': '触摸屏', 'pen': '手写笔'}
        ok_chs = [ck for ck in labels if pi.get(ck, {}).get('ok')]
        modalities = {}
        for mod, (hk, hl) in MODALITY_HARDWARE.items():
            if mod == 'signature':
                modalities[mod] = {
                    'hardware': hk, 'hardware_label': hl, 'ok': bool(ok_chs),
                    'device': '、'.join(labels[c] for c in ok_chs) or '—',
                    'detail': ('可用书写输入：' + '、'.join(labels[c] for c in ok_chs)) if ok_chs else '未检测到书写输入设备',
                    'devices': [],
                    'channels': {ck: {'ok': bool(pi.get(ck, {}).get('ok')), 'detail': pi.get(ck, {}).get('detail', '')}
                                 for ck in labels},
                }
            else:
                src = hardware.get(hk) or {}
                modalities[mod] = {
                    'hardware': hk, 'hardware_label': hl, 'ok': bool(src.get('ok')),
                    'device': src.get('device', ''), 'detail': src.get('detail', ''),
                    'devices': src.get('devices', []),
                }
        modalities['nfc'] = {
            'hardware': 'nfc', 'hardware_label': 'NFC 读卡器',
            'ok': bool(hardware['nfc'].get('ok')), 'device': hardware['nfc'].get('device', ''),
            'detail': hardware['nfc'].get('detail', ''), 'devices': hardware['nfc'].get('devices', []),
        }
        if light:
            sys_name = {'Windows': 'Windows', 'Darwin': 'macOS', 'Linux': 'Linux'}.get(
                platform.system(), platform.system() or '未知')
            platform_info = {'system': sys_name}
        else:
            platform_info = system_profile()
        probe = {'hardware': hardware, 'modalities': modalities, 'pointer_inputs': pi,
                 'platform': platform_info}
    cam_from_probe = bool((probe.get('hardware', {}).get('camera') or {}).get('ok'))
    if not light:
        caps = modality_capability_report(
            config_manager, registry, camera_ok=cam_from_probe,
            include_camera_open_probe=False,
        )
    else:
        caps = []
    mi = _machine_info() or {}
    host_info = {
        'hostname': platform.node() or '',
        'model': str(mi.get('model') or mi.get('name') or ''),
        'system': platform.system() or '',
        'is_raspberry_pi': 'raspberry pi' in str(mi.get('model') or '').lower(),
    }
    return {
        'ok': True,
        'probed_at': time.time(),
        'host_info': host_info,
        'hardware': probe.get('hardware') or {},
        'modalities': probe.get('modalities') or {},
        'pointer_inputs': probe.get('pointer_inputs') or {},
        'platform': probe.get('platform') or {},
        'capabilities': caps,
        'capability_notes': {
            'hardware_ok': '硬件是否检测到（驱动/设备节点/声卡枚举层面）',
            'engine_ok': '算法引擎是否就绪（与硬件无关）',
            'edge_live_enroll': '边缘端（本机现场界面）是否支持从硬件实时采集录入；声纹严禁文件导入',
            'edge_live_verify': '边缘端门禁多因子核验会话是否有现场实时采集控件；无控件的因子不能配入门禁策略，防锁死',
            'web_browser_enroll': 'Web 页面能否用「访问网页的这台电脑/手机」自身硬件实时录入（录音/拍照发生在浏览器端）',
        },
    }
