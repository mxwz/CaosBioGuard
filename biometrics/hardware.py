"""硬件可用性探测：模态引擎能不能跑，还取决于采集硬件在不在。

只做“有没有、能不能出一帧/一段”的轻量探测，不初始化识别模型；
Web 后台、Kiosk 管理台共用同一套结果，避免两边判断不一致。
"""
from __future__ import annotations

import glob
import os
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
    cap = None
    try:
        cap = cv2.VideoCapture(idx)
        if not cap.isOpened():
            return {'ok': False, 'device': f'index {idx}', 'detail': '打不开摄像头（可能被终端占用）'}
        frame = None
        for _ in range(max(1, warmup)):
            ok, img = cap.read()
            if ok and img is not None:
                frame = img
        if frame is None:
            return {'ok': False, 'device': f'index {idx}', 'detail': '能打开但读不到画面'}
        h, w = frame.shape[:2]
        return {'ok': True, 'device': f'index {idx}', 'detail': f'{w}x{h}'}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'device': f'index {idx}', 'detail': f'探测失败：{exc}'}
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
    """优先 sounddevice；没有就退回 arecord -l / Windows 设备枚举。"""
    try:
        import sounddevice as sd  # type: ignore
        devices = sd.query_devices()
        inputs = [d for d in devices if int(d.get('max_input_channels') or 0) > 0]
        if inputs:
            name = str(inputs[0].get('name') or '默认输入')
            return {'ok': True, 'device': name, 'detail': f'{len(inputs)} 个输入设备'}
        return {'ok': False, 'device': '—', 'detail': '系统没有录音输入设备'}
    except Exception:
        pass
    if shutil.which('arecord'):
        try:
            out = subprocess.run(['arecord', '-l'], capture_output=True, text=True, timeout=4)
            text = (out.stdout or '') + (out.stderr or '')
            cards = [line for line in text.splitlines() if line.startswith('card ')]
            if cards:
                return {'ok': True, 'device': cards[0].strip(), 'detail': f'{len(cards)} 个声卡'}
            return {'ok': False, 'device': '—', 'detail': '没有发现录音输入设备（当前只有播放/HDMI 声卡）'}
        except Exception as exc:  # noqa: BLE001
            return {'ok': False, 'device': '—', 'detail': f'arecord 探测失败：{exc}'}
    return {'ok': False, 'device': '—', 'detail': '缺少音频库（sounddevice/arecord）'}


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
    ports = sorted(glob.glob('/dev/ttyUSB*') + glob.glob('/dev/ttyACM*'))
    if os.name == 'nt':
        try:
            from serial.tools import list_ports  # type: ignore
            return [p.device for p in list_ports.comports()]
        except Exception:
            return []
    return ports


def probe_fingerprint() -> Dict[str, Any]:
    ports = _usb_serial_ports()
    if ports:
        return {'ok': True, 'device': ports[0], 'detail': f'{len(ports)} 个串口设备'}
    return {'ok': False, 'device': '—', 'detail': '没有发现指纹采集器串口'}


def _video_nodes() -> List[str]:
    if os.name == 'nt':
        return []
    return sorted(glob.glob('/dev/video*'))


def probe_ir_camera() -> Dict[str, Any]:
    nodes = _video_nodes()
    named = []
    for node in nodes:
        name = ''
        try:
            with open(f'/sys/class/video4linux/{os.path.basename(node)}/name', encoding='utf-8') as fh:
                name = fh.read().strip()
        except Exception:
            pass
        if any(key in name.lower() for key in ('ir', 'infra', 'thermal', 'depth')):
            named.append(f'{node}({name})')
    if named:
        return {'ok': True, 'device': named[0], 'detail': '；'.join(named[:3])}
    return {'ok': False, 'device': '—', 'detail': '没有识别到 IR/热成像摄像头（仅有普通视频节点）'}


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
    names = _input_names()
    hits = [n for n in names
            if any(key in n.lower() for key in ('touch', 'touchscreen', 'stylus', 'pen', 'digitizer'))]
    if hits:
        return {'ok': True, 'device': hits[0], 'detail': f'{len(hits)} 个触控/签字输入'}
    return {'ok': False, 'device': '—', 'detail': '没有触控/签字板（当前输入设备只有键盘鼠标）'}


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
        }
    return {'hardware': results, 'modalities': modalities}
