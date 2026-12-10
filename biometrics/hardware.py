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
import subprocess
import time
from typing import Any, Dict, List, Optional

# 模态对采集硬件的要求；label 用中文，方便直接展示
MODALITY_HARDWARE = {
    'face': ('camera', '摄像头'),
    'voiceprint': ('microphone', '麦克风'),
    'fingerprint': ('fingerprint', '指纹采集器'),
    'palmprint': ('ir_camera', 'IR 摄像头（掌纹）'),
    'vein': ('ir_camera', 'IR 摄像头（静脉）'),
    'iris': ('ir_camera', 'IR 摄像头（虹膜）'),
    'retina': ('fundus_camera', '眼底相机'),
    'gait': ('camera', '摄像头（步态）'),
    'signature': ('touch_panel', '触控/签字板'),
}

_CACHE: Dict[str, tuple] = {}


def _cached(key: str, ttl: float, factory):
    hit = _CACHE.get(key)
    now = time.time()
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = factory()
    _CACHE[key] = (now, value)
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


def _linux_video_names() -> List[str]:
    names = []
    seen = set()
    for path in sorted(glob.glob('/sys/class/video4linux/video*/name')):
        node = os.path.basename(os.path.dirname(path))
        try:
            with open(path, encoding='utf-8') as fh:
                name = fh.read().strip()
        except Exception:
            name = ''
        key = name or node
        if key in seen:
            continue
        seen.add(key)
        names.append(f'{name} ({node})' if name else node)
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
    """录一小段 WAV 用于“测试录音”；失败返回 None。"""
    import io
    import wave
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
        tmp = f'/tmp/caos_mic_test_{int(time.time())}.wav'
        try:
            subprocess.run(
                ['arecord', '-q', '-d', str(int(max(1, seconds))), '-f', 'S16_LE',
                 '-r', str(samplerate), '-c', '1', tmp],
                capture_output=True, timeout=float(seconds) + 4,
            )
            if os.path.exists(tmp) and os.path.getsize(tmp) > 44:
                with open(tmp, 'rb') as fh:
                    return fh.read()
        except Exception:
            pass
        finally:
            try:
                os.unlink(tmp)
            except Exception:
                pass
    return None


def _usb_serial_ports() -> List[str]:
    return _serial_ports()


def probe_fingerprint() -> Dict[str, Any]:
    """按系统找指纹采集器：Windows 生物识别设备/串口、macOS USB、Linux 串口。"""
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
                if any(key in desc for key in ('finger', 'biometric', 'bio')):
                    named.append(f'{p.device}（{p.description}）')
        except Exception:
            pass
        if named:
            return {'ok': True, 'device': named[0], 'detail': '串口指纹设备',
                    'devices': named}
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
    ports = _serial_ports()
    if ports:
        return {'ok': True, 'device': ports[0], 'detail': f'{len(ports)} 个串口设备（按指纹采集器处理）',
                'devices': ports}
    return {'ok': False, 'device': '—', 'detail': '没有发现指纹采集器串口', 'devices': []}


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
        key in n.lower() for key in ('ir', 'infra', 'thermal', 'depth'))]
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


def probe_touch_panel() -> Dict[str, Any]:
    if _is_windows():
        names = [str(d.get('FriendlyName') or '') for d in _windows_pnp()
                 if str(d.get('Class') or '') == 'HIDClass' and d.get('FriendlyName')]
        hits = [n for n in names if any(
            key in n.lower() for key in ('touch screen', 'touchscreen', 'digitizer', 'stylus', 'pen input'))
            and 'touchpad' not in n.lower() and 'trackpad' not in n.lower()]
        if hits:
            return {'ok': True, 'device': hits[0], 'detail': f'{len(hits)} 个触控/签字输入',
                    'devices': hits}
        pads = [n for n in names if 'touchpad' in n.lower() or 'trackpad' in n.lower()]
        detail = '没有触控屏/签字板'
        if pads:
            detail += '（只有触控板，不能作为签字板）'
        return {'ok': False, 'device': '—', 'detail': detail, 'devices': names}
    if _is_macos():
        names = _mac_names('SPUSBDataType')
        hits = [n for n in names if any(
            key in n.lower() for key in ('touch screen', 'digitizer', 'stylus', 'pen tablet'))]
        if hits:
            return {'ok': True, 'device': hits[0], 'detail': f'{len(hits)} 个触控/签字输入',
                    'devices': hits}
        return {'ok': False, 'device': '—',
                'detail': '没有外接触控屏/签字板；内置触控板不作为签字板', 'devices': names}
    names = _input_names()
    hits = [n for n in names
            if any(key in n.lower() for key in ('touch', 'touchscreen', 'stylus', 'pen', 'digitizer'))]
    if hits:
        return {'ok': True, 'device': hits[0], 'detail': f'{len(hits)} 个触控/签字输入',
                'devices': hits}
    return {'ok': False, 'device': '—', 'detail': '没有触控/签字板（当前输入设备只有键盘鼠标）',
            'devices': names}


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


def probe_all(config_manager: Any = None) -> Dict[str, Any]:
    """一次探完所有采集硬件，并给出每个模态是否具备采集条件。"""
    results = {
        'camera': probe_camera(),
        'microphone': probe_microphone(),
        'fingerprint': probe_fingerprint(),
        'ir_camera': probe_ir_camera(),
        'fundus_camera': probe_ir_camera(),
        'touch_panel': probe_touch_panel(),
    }
    manual = {}
    try:
        if config_manager is not None:
            section = config_manager.get_section('Hardware') or {}
            manual = {str(k).strip().lower(): str(v).strip() for k, v in section.items()}
    except Exception:
        manual = {}
    modalities = {}
    for modality, (hardware, label) in MODALITY_HARDWARE.items():
        probe = dict(results.get(hardware) or {'ok': False, 'detail': '未知硬件'})
        override = manual.get(modality)
        if override:
            probe['manual'] = override
            probe['ok'] = override.lower() not in ('0', 'false', 'no', 'off', 'none', '')
            probe['detail'] = f'手工登记：{override}'
        modalities[modality] = {
            'hardware': hardware,
            'hardware_label': label,
            'ok': bool(probe.get('ok')),
            'device': probe.get('device', ''),
            'detail': probe.get('detail', ''),
            'devices': probe.get('devices', []),
        }
    return {'hardware': results, 'modalities': modalities, 'platform': system_profile()}
