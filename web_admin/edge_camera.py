"""边缘机位服务：给云端提供「检测有几台摄像头 + 只读看画面」的最小接口。

云端不能自己枚举/打开边缘的摄像头（设备在边缘那台机器上），所以由边缘单元
（和终端 UI 同机运行的那个 Web 后台）提供两个只读接口：

1. ``GET /api/edge/cameras``           —— 异步逐台试帧，返回机位列表与当前在用机位；
2. ``GET /api/edge/cameras/snapshot``  —— 返回一张 JPEG 快照。

关键的取舍：**正在使用的那台机位绝不二次打开。** 终端 UI 已经独占着它跑识别，
后台再开一路会抢掉视频流、现场识别当场中断。所以终端按低帧率把快照写到
``dd/live/active.jpg``，这里只读文件；其他空闲机位才允许临时打开取一帧。

接口只做只读：写配置、热重启采集都留在终端管理台（单一写入口）。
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
    def _write_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
        live_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + '.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, path)

    def _read_ack() -> Dict[str, Any]:
        try:
            data = json.loads((live_dir / 'camera_ack.json').read_text(encoding='utf-8'))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _ipc_available() -> bool:
        """终端是否开了本机 IPC（决定「应用」走直连还是文件降级）。"""
        try:
            info = json.loads((live_dir / 'ipc.json').read_text(encoding='utf-8'))
            return (int(info.get('port') or 0) > 0
                    and bool(info.get('token'))
                    and time.time() - float(info.get('ts', 0)) <= 120)
        except (TypeError, ValueError, OSError):
            return False

    def _ipc_apply(backend: str, index: int) -> Optional[Dict[str, Any]]:
        """优先走终端本机 IPC：一次请求拿到确定回执，且由终端独占写 config.ini。

        返回 None 表示「这台机器没起 IPC」（终端没跑/是 --preview），调用方再退回
        命令文件通道；返回 dict 则是终端的真实结果，不再落配置、不再等 ack。
        """
        try:
            info = json.loads((live_dir / 'ipc.json').read_text(encoding='utf-8'))
        except Exception:
            return None
        try:
            port = int(info.get('port') or 0)
            token = str(info.get('token') or '')
            age = time.time() - float(info.get('ts', 0))
        except (TypeError, ValueError):
            return None
        if port <= 0 or not token or age > 120:
            return None
        body = json.dumps({'backend': backend, 'index': index}).encode('utf-8')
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
        """写入 [Camera] 并让终端 UI 热重启采集线程（同参数幂等，不重复重启）。

        终端 UI 和本后台是两个进程：这里只负责"落配置 + 写命令"，真正停/起
        采集线程由终端轮询 ``dd/live/camera_command.json`` 完成，再写回执。
        """
        if not _authorized():
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
        payload = request.get_json(silent=True) or {}
        backend = str(payload.get('backend') or 'usb').strip().lower()
        try:
            index = int(payload.get('index') or 0)
        except (TypeError, ValueError):
            return jsonify({'ok': False, 'message': 'index 必须是整数'}), 400
        if backend not in ('usb', 'csi', 'gstreamer'):
            return jsonify({'ok': False, 'message': f'不支持的 backend: {backend}'}), 400
        if backend == 'csi':
            index = 0
        current_backend, current_index = _active_key()
        if (backend, index) == (current_backend, current_index):
            return jsonify({'ok': True, 'applied': False,
                            'message': f'{backend} #{index} 已经是当前机位，未重启采集',
                            'camera': {'backend': backend, 'index': index}})

        camera = {'backend': backend, 'index': index}
        ipc = _ipc_apply(backend, index)
        if ipc is not None:
            ok = bool(ipc.get('ok'))
            return jsonify({'ok': ok, 'applied': bool(ipc.get('applied')),
                            'pending': False, 'transport': 'ipc',
                            'message': ipc.get('message') or ('已切换' if ok else '端侧界面拒绝了切换'),
                            'camera': camera})

        try:
            config_manager.set_section('Camera', {'backend': backend, 'index': str(index)})
            # 旧键只做兼容镜像：老版本程序仍能读到同一台，不算独立写入口
            config_manager.set_section('Kiosk', {'camera_index': str(index)})
        except Exception as exc:
            return jsonify({'ok': False, 'message': f'写配置失败：{exc}'}), 500

        cmd = {'id': f'{int(time.time() * 1000)}-{os.getpid()}',
               'backend': backend, 'index': index, 'ts': time.time()}
        try:
            _write_json_atomic(live_dir / 'camera_command.json', cmd)
        except Exception as exc:
            return jsonify({'ok': False, 'message': f'下发命令失败：{exc}'}), 500

        ack: Dict[str, Any] = {}
        deadline = time.time() + 6.0
        while time.time() < deadline:
            got = _read_ack()
            if str(got.get('id')) == cmd['id']:
                ack = got
                break
            time.sleep(0.2)
        if not ack:
            return jsonify({'ok': True, 'applied': None, 'pending': True,
                            'transport': 'file',
                            'message': '配置已写入并下发，端侧界面尚未回执（可能正在重启采集）',
                            'camera': {'backend': backend, 'index': index}})
        ok = bool(ack.get('ok'))
        return jsonify({'ok': ok, 'applied': ok, 'pending': False,
                        'transport': 'file',
                        'message': ack.get('message') or ('已切换' if ok else '切换失败'),
                        'camera': {'backend': backend, 'index': index}})

    return bp
