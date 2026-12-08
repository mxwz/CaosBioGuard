"""边缘机位服务：给云端提供「检测有几台摄像头 + 只读看画面 + 应用机位」的接口。

云端不能自己枚举/打开边缘的摄像头（设备在边缘那台机器上），所以由边缘单元
（和端侧 UI 同机运行的那个 Web 后台）提供三个接口：

1. ``GET /api/edge/cameras``           —— 异步逐台试帧，返回机位列表与当前在用机位；
2. ``GET /api/edge/cameras/snapshot``  —— 返回一张 JPEG 快照；
3. ``POST /api/edge/cameras/apply``    —— 让端侧 UI 热重启采集（必须拿到本机 IPC 才执行）。

关键的取舍：**正在使用的那台机位绝不二次打开。** 端侧 UI 已经独占着它跑识别，
后台再开一路会抢掉视频流、现场识别当场中断。所以端侧按低帧率把快照写到
``dd/live/active.jpg``，这里只读文件；其他空闲机位才允许临时打开取一帧。

应用机位没有离线降级：端侧界面不在线（没有 ``dd/live/ipc.json``）时直接返回 409，
配置一个字节都不改，避免“云端以为切了、现场其实没变”。
鉴权复用云边同步那套 HMAC（``X-Sync-Timestamp`` / ``X-Sync-Signature``），
没配密钥时退化为 Bearer token（与 ``/api/sync`` 的宽松度保持一致）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, Response, jsonify, request


def create_edge_camera_blueprint(config_manager, base_dir: str | os.PathLike) -> Blueprint:
    bp = Blueprint('edge_camera', __name__)
    root = Path(base_dir)
    live_dir = root / 'dd' / 'live'
    shot_path = live_dir / 'active.jpg'
    meta_path = live_dir / 'active.json'

    probe_lock = threading.Lock()
    probe_state: Dict[str, Any] = {'options': None, 'ts': 0.0, 'running': False}
    probe_done = threading.Event()
    frame_lock = threading.Lock()
    frame_cache: Dict[str, Tuple[float, bytes]] = {}
    PROBE_TTL = 180.0
    META_FRESH = 12.0

    # ---------------------------------------------------------------- 鉴权
    def _secret() -> str:
        return (os.environ.get('CAOS_SYNC_HMAC_SECRET')
                or os.environ.get('CAOS_HMAC_SECRET')
                or str((config_manager.get_section('Sync') or {}).get('hmac_secret') or '')
                or str((config_manager.get_section('Security') or {}).get('sync_hmac_secret') or ''))

    def _token() -> str:
        return (os.environ.get('CAOS_SYNC_TOKEN')
                or str((config_manager.get_section('Security') or {}).get('sync_token') or '')
                or str(config_manager.get_web_admin_config().get('token') or ''))

    def _authorized() -> bool:
        secret = _secret()
        if secret:
            ts = request.headers.get('X-Sync-Timestamp', '')
            sig = request.headers.get('X-Sync-Signature', '')
            if not ts or not sig:
                return False
            try:
                if abs(time.time() - float(ts)) > 300:
                    return False
                payload = ts.encode('utf-8') + b'.' + request.get_data(cache=True)
                expect = hmac.new(secret.encode('utf-8'), payload, hashlib.sha256).hexdigest()
                return hmac.compare_digest(sig, expect)
            except (TypeError, ValueError):
                return False
        token = _token()
        if not token:
            return False
        auth = request.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return False
        return hmac.compare_digest(auth[7:].strip(), token)

    # ------------------------------------------------------------ 当前机位
    # 采集分辨率：默认沿用现场的 1280x720，只允许往下调（树莓派上 720p 长期占用
    # 3 个多核，降一档能明显给 Web 后台腾 CPU）。分辨率变化同样要热重启采集。
    RESOLUTIONS = ((1280, 720), (960, 540), (640, 480))
    DEFAULT_RESOLUTION = (1280, 720)

    def _config_key() -> Tuple[str, int]:
        section = config_manager.get_section('Camera') or {}
        backend = str(section.get('backend', 'auto') or 'auto').strip().lower()
        try:
            index = int(section.get('index', 0) or 0)
        except (TypeError, ValueError):
            index = 0
        if backend == 'csi':
            return ('csi', 0)
        if backend in ('', 'auto', 'usb'):
            return ('usb', index)
        return (backend, index)

    def _config_resolution() -> Tuple[int, int]:
        section = config_manager.get_section('Camera') or {}
        try:
            width = int(section.get('width', 0) or 0)
            height = int(section.get('height', 0) or 0)
        except (TypeError, ValueError):
            return DEFAULT_RESOLUTION
        # 配置里可能是手工填的其它合法尺寸：只要在合理范围内就按原值显示，
        # 只有缺失/非法时才回落到默认 1280x720。
        if 160 <= width <= 1920 and 120 <= height <= 1080:
            return (width, height)
        return DEFAULT_RESOLUTION


    def _live_meta() -> Dict[str, Any]:
        try:
            data = json.loads(meta_path.read_text(encoding='utf-8'))
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        try:
            if time.time() - float(data.get('ts', 0)) > META_FRESH:
                return {}
        except (TypeError, ValueError):
            return {}
        return data

    def _active_key() -> Tuple[str, int]:
        meta = _live_meta()
        if meta.get('backend'):
            try:
                return (str(meta['backend']).lower(), int(meta.get('index', 0)))
            except (TypeError, ValueError):
                pass
        return _config_key()

    # -------------------------------------------------------------- 枚举
    def _probe_job() -> None:
        try:
            from sideUI.terminal.camera import probe_camera_options
            backend, index = _active_key()
            # 别去抢识别正在用的那台：探测时跳过它，列表里另外补"使用中"条目
            skip = (index,) if backend == 'usb' else ()
            options = probe_camera_options(max_index=4, skip=skip)
            payload = [{'backend': o.backend, 'index': int(o.index),
                        'label': o.label, 'detail': o.detail} for o in options]
        except Exception as exc:
            payload = []
            probe_state['error'] = f'探测失败：{exc}'
        with probe_lock:
            probe_state['options'] = payload
            probe_state['ts'] = time.time()
            probe_state['running'] = False
        probe_done.set()

    def _ensure_probe(force: bool = False) -> bool:
        """确保有一份探测器结果；返回 True 表示本次请求里没有跑完（仍在后台跑）。"""
        with probe_lock:
            cached = probe_state.get('options')
            fresh = bool(cached is not None and time.time() - probe_state['ts'] < PROBE_TTL)
            if fresh and not force:
                return False
            if probe_state['running']:
                return True
            probe_state['running'] = True
            probe_state['error'] = ''
            probe_done.clear()
        threading.Thread(target=_probe_job, name='edge-camera-probe', daemon=True).start()
        return True

    @bp.route('/api/edge/cameras')
    def edge_cameras():
        if not _authorized():
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
        force = request.args.get('refresh') in ('1', 'true', 'yes')
        pending = _ensure_probe(force=force)
        if pending:
            # 最多等 9 秒：逐台试帧本来就慢，等不到就让云端先看到「探测中」
            probe_done.wait(timeout=9.0)
        with probe_lock:
            options = list(probe_state.get('options') or [])
            pending = bool(probe_state['running'])
            error = probe_state.get('error', '')
        backend, index = _active_key()
        width, height = _config_resolution()
        meta = _live_meta()
        mode = 'demo' if str(meta.get('mode') or '') == 'demo' else 'live'
        cameras: List[Dict[str, Any]] = []
        for item in options:
            is_active = (item['backend'], int(item['index'])) == (backend, index)
            cameras.append(dict(item, active=is_active))
        if backend != 'demo' and not any(c['active'] for c in cameras):
            # 正在用的那台可能因为被端侧独占而探测失败：补一条，别让云端以为丢了
            cameras.append({'backend': backend, 'index': index,
                            'label': f'{backend.upper()} #{index}', 'detail': '由端侧采集',
                            'active': True, 'inferred': True})
        return jsonify({
            'ok': True,
            'probing': pending,
            'error': error,
            'ipc': _ipc_available(),
            'mode': mode,
            'demo': mode == 'demo',
            'active': {'backend': backend, 'index': index},
            'resolution': {'width': width, 'height': height},
            'resolutions': [{'width': w, 'height': h} for w, h in RESOLUTIONS],
            'live': {'ts': meta.get('ts', 0), 'describe': meta.get('describe', ''),
                     'available': bool(meta)},
            'cameras': cameras,
        })

    # -------------------------------------------------------------- 快照
    def _encode(jpeg: bytes) -> Response:
        resp = Response(jpeg, mimetype='image/jpeg')
        resp.headers['Cache-Control'] = 'no-store, max-age=0'
        return resp

    def _active_shot() -> Optional[bytes]:
        try:
            if shot_path.stat().st_mtime < time.time() - META_FRESH:
                return None
            return shot_path.read_bytes()
        except Exception:
            return None

    def _device_shot(backend: str, index: int) -> Optional[bytes]:
        """临时打开空闲机位取一帧；同一机位 1 秒内复用缓存。"""
        key = f'{backend}:{index}'
        now = time.time()
        with frame_lock:
            hit = frame_cache.get(key)
            if hit and now - hit[0] < 1.0:
                return hit[1]
        jpeg: Optional[bytes] = None
        try:
            import cv2
            from sideUI.kiosk.camera import open_camera
            source = open_camera(backend=backend if backend != 'auto' else 'usb',
                                 index=int(index), width=640, height=480,
                                 color='bgr', fourcc='MJPG')
            try:
                frame = source.read()
            finally:
                source.release()
            if frame is not None:
                ok, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
                if ok:
                    jpeg = buf.tobytes()
        except Exception:
            jpeg = None
        if jpeg:
            with frame_lock:
                frame_cache[key] = (now, jpeg)
        return jpeg

    @bp.route('/api/edge/cameras/snapshot')
    def edge_snapshot():
        if not _authorized():
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
        raw = (request.args.get('key') or '').strip()
        try:
            backend, _, index = raw.partition(':')
            index = int(index or 0)
        except ValueError:
            return jsonify({'ok': False, 'message': 'bad key'}), 400
        backend = (backend or 'usb').lower()
        if backend == 'demo':
            return jsonify({'ok': False,
                            'message': '端侧当前是演示模式（内置动画，没有真实画面）'}), 503
        if (backend, index) == _active_key():
            jpeg = _active_shot()
            if jpeg is None:
                return jsonify({'ok': False,
                                'message': '端侧界面尚未推送快照（确认界面在运行，演示版同样支持）'}), 503
            resp = _encode(jpeg)
            resp.headers['X-Camera-Source'] = 'live'
            return resp
        jpeg = _device_shot(backend, index)
        if jpeg is None:
            return jsonify({'ok': False, 'message': '这台机位当前取不到画面'}), 503
        resp = _encode(jpeg)
        resp.headers['X-Camera-Source'] = 'device'
        return resp

    # ------------------------------------------------------- 远程「应用机位」
    def _ipc_available() -> bool:
        """端侧界面是否在跑本机 IPC：这是「能不能远程应用」的唯一开关。

        不能只看 ipc.json 的 ts：文件只在终端启动时写一次，两分钟后就"过期"，
        会把一直在跑的终端误判成离线。这里直接 ping 一下回环端口，连不上才算离线。
        """
        try:
            info = json.loads((live_dir / 'ipc.json').read_text(encoding='utf-8'))
            port = int(info.get('port') or 0)
            token = str(info.get('token') or '')
        except (TypeError, ValueError, OSError, json.JSONDecodeError):
            return False
        if port <= 0 or not token:
            return False
        try:
            import urllib.request
            with urllib.request.urlopen(
                    f'http://127.0.0.1:{port}/ping', timeout=0.6) as resp:
                data = json.loads(resp.read() or b'{}')
            return str(data.get('service') or '') == 'caos-terminal-ipc'
        except Exception:
            return False

    def _ipc_apply(backend: str, index: int, width: int, height: int) -> Optional[Dict[str, Any]]:
        """走端侧本机 IPC：一次请求拿到确定回执，由端侧独占写 config.ini。

        返回 None 表示端侧界面没起 IPC（没运行/是 --preview）。此时**不降级**：
        调用方直接拒绝应用，配置一个字节都不改。
        """
        try:
            info = json.loads((live_dir / 'ipc.json').read_text(encoding='utf-8'))
        except Exception:
            return None
        try:
            port = int(info.get('port') or 0)
            token = str(info.get('token') or '')
        except (TypeError, ValueError):
            return None
        # 端口连不上时下面的请求会失败，不需要再靠 ts 猜终端还在不在
        if port <= 0 or not token:
            return None
        body = json.dumps({'backend': backend, 'index': index,
                           'width': int(width), 'height': int(height)}).encode('utf-8')
        try:
            import urllib.request
            req = urllib.request.Request(
                f'http://127.0.0.1:{port}/camera/apply', data=body,
                headers={'Content-Type': 'application/json', 'X-Caos-Ipc': token})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read() or b'{}')
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @bp.route('/api/edge/cameras/apply', methods=['POST'])
    def edge_apply():
        """让端侧 UI 热重启采集（同参数幂等，不重复重启）。

        **必须双方都在线**：只有拿到端侧本机 IPC 才执行，且由端侧独占写 config.ini。
        端侧界面没起 IPC（没运行/`--preview`）时直接拒绝，不再降级为“写配置 + 命令文件”
        ——那样配置会被改掉却没人执行，现场看到的和云端以为的不一致。
        """
        if not _authorized():
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
        payload = request.get_json(silent=True) or {}
        current_backend, current_index = _active_key()
        # 不传机位就沿用当前机位：只改分辨率时绝不能悄悄切到 usb #0
        backend = str(payload.get('backend') or current_backend).strip().lower()
        raw_index = payload.get('index')
        try:
            index = int(current_index if raw_index in (None, '') else raw_index)
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'message': 'index 必须是整数'}), 400
        if backend not in ('usb', 'csi', 'gstreamer'):
            return jsonify({'ok': False, 'message': f'不支持的 backend: {backend}'}), 400
        if backend == 'csi':
            index = 0

        current_width, current_height = _config_resolution()
        try:
            width = int(payload.get('width') or current_width)
            height = int(payload.get('height') or current_height)
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'message': 'width/height 必须是整数'}), 400
        if (width, height) not in RESOLUTIONS:
            allowed = '、'.join(f'{w}x{h}' for w, h in RESOLUTIONS)
            return jsonify({'ok': False, 'message': f'不支持的分辨率 {width}x{height}，可选：{allowed}'}), 400

        same_camera = (backend, index) == (current_backend, current_index)
        same_resolution = (width, height) == (current_width, current_height)
        if same_camera and same_resolution:
            return jsonify({'ok': True, 'applied': False,
                            'message': f'{backend} #{index} · {width}x{height} 已经是当前配置，未重启采集',
                            'camera': {'backend': backend, 'index': index,
                                       'width': width, 'height': height}})

        camera = {'backend': backend, 'index': index,
                  'width': width, 'height': height}
        ipc = _ipc_apply(backend, index, width, height)
        if ipc is None:
            return jsonify({'ok': False, 'applied': False, 'pending': False,
                            'transport': 'none', 'camera': camera,
                            'message': '端侧界面未在线（没有发布 ipc.json）：已拒绝切换，配置未改动'}), 409
        return jsonify({'ok': bool(ipc.get('ok')), 'applied': bool(ipc.get('applied')),
                        'pending': False, 'transport': 'ipc',
                        'message': ipc.get('message') or ('已切换' if ipc.get('ok')
                                                           else '端侧界面拒绝了切换'),
                        'camera': camera})

    return bp
