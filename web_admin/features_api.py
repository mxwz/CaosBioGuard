"""多模态管理：特征管理 / 特征比对 / 模态可用性。

复用 biometrics 下的模板库、引擎注册器与硬件探测；人脸仍与既有
``db_manager`` 双向兼容（新注册的人脸会镜像进人脸库，旧人脸也能在特征列表里看到）。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from flask import (Blueprint, Response, jsonify, render_template, request,
                   session, url_for)

from biometrics import BioSample, BioTemplateStore, CaptureRepository
from biometrics.hardware import (grab_camera_frame, probe_all, record_microphone,
                                 system_profile)
from biometrics.registry import BiometricRegistry
from biometrics.service import BiometricService

FACE_MODALITIES = {'face'}


def _decode_image(raw: bytes):
    import cv2
    if not raw:
        return None
    return cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)


def _read_wav(raw: bytes):
    import io
    import wave
    if not raw:
        return None
    with wave.open(io.BytesIO(raw), 'rb') as wf:
        sr = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
        channels = wf.getnchannels()
    data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return data, sr


def _read_video_frames(path: str, limit: int = 36) -> List[Any]:
    import cv2
    frames: List[Any] = []
    cap = cv2.VideoCapture(path)
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        picks = np.linspace(0, max(total - 1, 0), min(limit, max(total, 1))).astype(int) if total else []
        for idx in picks:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(idx))
            ok, frame = cap.read()
            if ok and frame is not None:
                frames.append(frame)
        if not frames:
            while len(frames) < limit:
                ok, frame = cap.read()
                if not ok:
                    break
                frames.append(frame)
    finally:
        cap.release()
    return frames


def create_features_blueprint(config_manager, base_dir: str) -> Blueprint:
    bp = Blueprint('features', __name__)
    base = Path(base_dir)
    store = BioTemplateStore(str(base / 'dd' / 'biometrics.db'), config_manager=config_manager)
    captures = CaptureRepository(str(base / 'dd' / 'capture_versions.db'),
                                 config_manager=config_manager)
    registry = BiometricRegistry(config_manager=config_manager)
    service = BiometricService(registry, store, config_manager=config_manager)

    def _login_required():
        if not session.get('logged_in'):
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
        return None

    def _db():
        from web_admin import app as app_module
        return app_module.db_manager

    def _specs() -> List[dict]:
        return registry.specs(with_availability=True)

    def _bio_subjects() -> Dict[str, List[dict]]:
        out: Dict[str, List[dict]] = {}
        for name in store.subjects():
            items = []
            for modality in store.modalities_of(name):
                entry = store.get_entry(name, modality)
                if entry is None:
                    items.append({'modality': modality, 'device_id': '', 'quality': None,
                                  'updated_at': None})
                    continue
                items.append({
                    'modality': modality,
                    'device_id': entry.device_id,
                    'quality': round(float(entry.template.quality or 0), 3),
                    'updated_at': entry.updated_at,
                })
            out[name] = items
        return out

    def _subjects_payload() -> List[dict]:
        db = _db()
        merged: Dict[str, dict] = {}
        for name, faces in (db.database or {}).items():
            item = merged.setdefault(name, {'subject': name, 'modalities': [], 'devices': set()})
            for face in faces:
                item['modalities'].append({
                    'modality': 'face',
                    'device_id': face.get('device_id') or 'admin',
                    'quality': None,
                    'updated_at': None,
                    'source': 'face',
                })
                item['devices'].add(face.get('device_id') or 'admin')
        for name, entries in _bio_subjects().items():
            item = merged.setdefault(name, {'subject': name, 'modalities': [], 'devices': set()})
            for entry in entries:
                if entry['modality'] == 'face' and any(
                        m['modality'] == 'face' and m['device_id'] == entry['device_id']
                        for m in item['modalities']):
                    continue
                item['modalities'].append({**entry, 'source': 'bio'})
                if entry.get('device_id'):
                    item['devices'].add(entry['device_id'])
        out = []
        for name, item in merged.items():
            modalities = sorted({m['modality'] for m in item['modalities']})
            out.append({
                'subject': name,
                'modalities': item['modalities'],
                'modality_keys': modalities,
                'devices': sorted(d for d in item['devices'] if d),
            })
        return sorted(out, key=lambda x: x['subject'])

    def _live_snapshot() -> Optional[bytes]:
        """端侧界面会持续把当前画面写到 dd/live/active.jpg，优先用它判断摄像头。"""
        path = base / 'dd' / 'live' / 'active.jpg'
        try:
            if path.exists() and time.time() - path.stat().st_mtime < 12:
                return path.read_bytes()
        except Exception:
            pass
        return None

    def _probe_with_live():
        probe = probe_all(config_manager)
        shot = _live_snapshot()
        if shot and not (probe.get('hardware', {}).get('camera') or {}).get('ok'):
            probe['hardware']['camera'] = {'ok': True, 'device': '端侧界面',
                                           'detail': f'实时画面（{len(shot)} 字节）'}
            for modality, info in probe.get('modalities', {}).items():
                if info.get('hardware') == 'camera':
                    info.update({'ok': True, 'device': '端侧界面', 'detail': '端侧界面实时画面'})
        return probe

    @bp.get('/features')
    def features_page():
        return render_template('features.html', subjects=_subjects_payload(),
                               specs=_specs())

    @bp.get('/feature_compare')
    def compare_page():
        return render_template('feature_compare.html', specs=_specs())

    @bp.get('/modality_availability')
    def availability_page():
        db = _db()
        devices = []
        for d in (db.get_all_devices() or []):
            device_id = d.get('device_id')
            devices.append({'device_id': device_id, 'status': d.get('status'),
                            'last_seen': d.get('last_seen'),
                            'hardware': db.get_device_hardware(device_id) if device_id else {}})
        probe = _probe_with_live()
        modalities = []
        for spec in _specs():
            hardware = probe['modalities'].get(spec['name'], {})
            modalities.append({**spec, 'hardware': hardware})
        return render_template('modality_availability.html', modalities=modalities,
                               probe=probe, devices=devices,
                               profile=probe.get('platform') or system_profile())

    @bp.get('/api/features/subjects')
    def api_subjects():
        guard = _login_required()
        if guard:
            return guard
        return jsonify({'ok': True, 'data': _subjects_payload()})

    @bp.post('/api/features/enroll')
    def api_enroll():
        guard = _login_required()
        if guard:
            return guard
        name = str(request.form.get('name') or '').strip()
        device_id = str(request.form.get('device_id') or 'WEB').strip() or 'WEB'
        raw_modalities = request.form.get('modalities') or '[]'
        try:
            modalities = [str(m).strip() for m in json.loads(raw_modalities) if str(m).strip()]
        except Exception:
            return jsonify({'ok': False, 'message': '模态列表格式错误'}), 400
        if not name:
            return jsonify({'ok': False, 'message': '姓名不能为空'}), 400
        if not modalities:
            return jsonify({'ok': False, 'message': '至少选择一个模态'}), 400

        saved: List[dict] = []
        failed: List[dict] = []
        for modality in modalities:
            upload = request.files.get(f'file_{modality}')
            if upload is None or not upload.filename:
                failed.append({'modality': modality, 'reason': '未选择样本文件'})
                continue
            raw = upload.read()
            sample = None
            image_for_face = None
            try:
                if modality == 'voiceprint':
                    wav = _read_wav(raw)
                    if wav is None:
                        raise ValueError('WAV 解析失败')
                    sample = BioSample.audio(*wav)
                elif modality == 'gait':
                    tmp = os.path.join(str(base), 'dd', f'_gait_{int(time.time() * 1000)}.mp4')
                    with open(tmp, 'wb') as fh:
                        fh.write(raw)
                    try:
                        frames = _read_video_frames(tmp)
                    finally:
                        try:
                            os.unlink(tmp)
                        except Exception:
                            pass
                    if not frames:
                        raise ValueError('视频解析失败')
                    sample = BioSample.frames(frames)
                elif modality == 'signature':
                    strokes = request.form.get('strokes') or ''
                    sample = BioSample.strokes(json.loads(strokes) if strokes else [], image=_decode_image(raw))
                else:
                    image = _decode_image(raw)
                    if image is None:
                        raise ValueError('图片解析失败')
                    image_for_face = image
                    sample = BioSample.image(image)
            except Exception as exc:  # noqa: BLE001
                failed.append({'modality': modality, 'reason': f'样本无法解析：{exc}'})
                continue

            try:
                result = service.enroll(name, modality, [sample], device_id=device_id,
                                        min_samples=1, min_quality=0.35 if modality != 'face' else 0.3,
                                        use_liveness=False)
                # 证件照/自拍常见“脸占满整幅”，检测器会漏；补一圈边再试一次
                if not result.ok and modality == 'face' and image_for_face is not None:
                    import cv2
                    padded = cv2.copyMakeBorder(image_for_face, 200, 200, 200, 200, cv2.BORDER_REPLICATE)
                    result = service.enroll(name, modality, [BioSample.image(padded)],
                                            device_id=device_id, min_samples=1,
                                            min_quality=0.3, use_liveness=False)
            except Exception as exc:  # noqa: BLE001
                failed.append({'modality': modality, 'reason': f'注册异常：{exc}'})
                continue
            if not result.ok:
                failed.append({'modality': modality,
                               'reason': '；'.join(result.issues) or '未通过校验'})
                continue
            saved.append({'modality': modality, 'quality': round(float(result.quality or 0), 3)})
            # 人脸镜像进旧人脸库，保证人脸名单/记录页仍能看到
            if modality in FACE_MODALITIES and image_for_face is not None:
                try:
                    entry = store.get_entry(name, 'face', device_id)
                    embedding = None
                    if entry is not None:
                        embedding = entry.template.arrays.get('embedding')
                    if embedding is not None:
                        _db().add_face(name, np.asarray(embedding, dtype=np.float32),
                                       face_image=image_for_face, device_id=device_id,
                                       proxy=False)
                except Exception as exc:  # noqa: BLE001
                    failed.append({'modality': 'face(镜像)', 'reason': str(exc)})
            try:
                captures.save_capture(name, modality, raw,
                                      store.get_entry(name, modality, device_id).template,
                                      device_id=device_id, meta={'source': 'web_features'})
            except Exception:
                pass

        message = f'已保存 {len(saved)} 项' + (f'；{len(failed)} 项未通过' if failed else '')
        return jsonify({'ok': bool(saved), 'saved': saved, 'failed': failed,
                        'message': message}), (200 if saved else 422)

    @bp.post('/api/features/delete')
    def api_delete():
        guard = _login_required()
        if guard:
            return guard
        payload = request.get_json(silent=True) or {}
        subject = str(payload.get('subject') or '').strip()
        modality = str(payload.get('modality') or '').strip()
        device_id = str(payload.get('device_id') or '').strip()
        if not subject:
            return jsonify({'ok': False, 'message': '缺少 subject'}), 400
        deleted = 0
        try:
            deleted += store.delete(subject, modality or None, device_id or None)
        except Exception:
            pass
        if modality in ('', 'face'):
            try:
                deleted += 1 if _db().delete_face(subject, device_id or None) else 0
            except Exception:
                pass
        return jsonify({'ok': True, 'deleted': deleted})

    @bp.post('/api/features/device_hardware')
    def api_device_hardware():
        guard = _login_required()
        if guard:
            return guard
        payload = request.get_json(silent=True) or {}
        device_id = str(payload.get('device_id') or '').strip()
        hardware = payload.get('hardware') or {}
        if not device_id:
            return jsonify({'ok': False, 'message': '缺少 device_id'}), 400
        if not isinstance(hardware, dict):
            return jsonify({'ok': False, 'message': 'hardware 必须是对象'}), 400
        ok = _db().set_device_hardware(device_id, hardware)
        return jsonify({'ok': bool(ok), 'message': '' if ok else '设备不存在或写入失败'})

    @bp.get('/api/hardware/status')
    def api_hardware_status():
        guard = _login_required()
        if guard:
            return guard
        probe = _probe_with_live()
        return jsonify({'ok': True, 'data': probe, 'modalities': _specs()})

    @bp.post('/api/hardware/test/camera')
    def api_test_camera():
        guard = _login_required()
        if guard:
            return guard
        payload = request.get_json(silent=True) or {}
        try:
            index = int(payload.get('index')) if payload.get('index') not in (None, '') else None
        except (TypeError, ValueError):
            index = None
        frame = grab_camera_frame(index)
        if frame is None:
            shot = _live_snapshot()
            if shot:
                return Response(shot, mimetype='image/jpeg')
            return jsonify({'ok': False, 'message': '摄像头打不开或没有画面'}), 422
        import cv2
        ok, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        if not ok:
            return jsonify({'ok': False, 'message': '画面编码失败'}), 500
        return Response(buf.tobytes(), mimetype='image/jpeg')

    @bp.post('/api/hardware/test/microphone')
    def api_test_microphone():
        guard = _login_required()
        if guard:
            return guard
        payload = request.get_json(silent=True) or {}
        seconds = float(payload.get('seconds') or 2)
        blob = record_microphone(seconds=seconds)
        if not blob:
            return jsonify({'ok': False, 'message': '录音失败：没有可用的麦克风或录音库'}), 422
        return Response(blob, mimetype='audio/wav',
                        headers={'Content-Disposition': 'inline; filename=mic_test.wav'})

    return bp
