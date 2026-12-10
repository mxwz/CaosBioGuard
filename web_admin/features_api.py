"""多模态管理：特征管理 / 特征比对 / 模态可用性。

复用 biometrics 下的模板库、引擎注册器与硬件探测；人脸仍与既有
``db_manager`` 双向兼容（新注册的人脸会镜像进人脸库，旧人脸也能在特征列表里看到）。
"""
from __future__ import annotations

import json
import io
import csv
import configparser
import os
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from flask import (Blueprint, Response, jsonify, render_template, request,
                   send_file, session, url_for)

from biometrics import BioSample, BioTemplateStore, CaptureRepository
from biometrics.hardware import grab_camera_frame, probe_all, record_microphone
from biometrics.registry import BiometricRegistry
from biometrics.service import BiometricService
from web_admin.admin_roles import (DEFAULT_ADMIN_MODALITIES, get_role,
                                   remove_role, set_role)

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


def match_login_modality(config_manager, base_dir: str, modality: str, sample: BioSample,
                         threshold: Optional[float] = None):
    """后台特征登录用：在全部模板中做 1:N，返回 MatchResult。"""
    base = Path(base_dir)
    store = BioTemplateStore(str(base / 'dd' / 'biometrics.db'), config_manager=config_manager)
    registry = BiometricRegistry(config_manager=config_manager)
    service = BiometricService(registry, store, config_manager=config_manager)
    return service.match_one(modality, sample, device_id=None, threshold=threshold,
                             require_liveness=False)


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

    def _is_local_device(device_id: str) -> bool:
        """判断这台设备是不是当前 Web 后台所在的机器（只有本机才能直接测硬件）。"""
        db = _db()
        details = db.get_device_details(device_id) or {}
        try:
            local = db.get_local_device_info() or {}
            if device_id and device_id == local.get('device_id'):
                return True
        except Exception:
            pass
        ip = str(details.get('ip_address') or '').split(':')[0].strip()
        if ip in ('127.0.0.1', 'localhost', '::1'):
            return True
        try:
            from managers import detect_lan_ip
            return bool(ip) and ip == detect_lan_ip()
        except Exception:
            return False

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

    _alias_cache: Dict[str, Any] = {}

    def _device_alias_map() -> Dict[str, str]:
        """同一台机器在端侧叫 Kiosk ID、上云后叫 Sync ID，展示时合并成一个设备。"""
        cached = _alias_cache.get('value')
        if cached is not None and time.time() - float(_alias_cache.get('at') or 0) < 2.0:
            return cached
        aliases: Dict[str, str] = {}
        pairs = []
        try:
            pairs.append((config_manager.get_section('Kiosk') or {},
                          config_manager.get_section('Sync') or {}))
        except Exception:
            pass
        # ConfigManager 在树莓派上默认读 cloud.ini，Kiosk 段通常在 edge.ini；
        # 这里把项目根目录几份配置都读一遍，避免页面把同一台机器拆成两台。
        for filename in ('edge.ini', 'cloud.ini', 'config.ini'):
            path = base / filename
            if not path.exists():
                continue
            try:
                parser = configparser.ConfigParser()
                parser.read(path, encoding='utf-8')
                kiosk = dict(parser['Kiosk']) if parser.has_section('Kiosk') else {}
                sync = dict(parser['Sync']) if parser.has_section('Sync') else {}
                pairs.append((kiosk, sync))
            except Exception:
                continue
        for kiosk_sec, sync_sec in pairs:
            kiosk = str(kiosk_sec.get('device_id') or '').strip()
            sync = str(sync_sec.get('device_id') or '').strip()
            if kiosk and sync:
                aliases[kiosk] = sync
                aliases[sync] = sync
        # 云端没有 edge.ini 时，用已登记设备做兜底：同一个人的脸同时出现在
        # “已登记设备”和“未登记的历史 Kiosk 号”上，多半是同一台机器的两个编号。
        try:
            known = {str(d.get('device_id')).strip()
                     for d in (_db().get_all_devices() or []) if d.get('device_id')}
            for name, faces in (_db().database or {}).items():
                registered = [str(f.get('device_id')).strip() for f in faces
                              if str(f.get('device_id') or '').strip() in known]
                if not registered:
                    continue
                target = registered[0]
                for face in faces:
                    dev = str(face.get('device_id') or '').strip()
                    if dev and dev not in known:
                        aliases.setdefault(dev, target)
                try:
                    entry = store.get_entry(name, 'face')
                    if entry is not None and entry.device_id and entry.device_id not in known:
                        aliases.setdefault(str(entry.device_id), target)
                except Exception:
                    pass
        except Exception:
            pass
        _alias_cache['value'] = aliases
        _alias_cache['at'] = time.time()
        return aliases

    def _canonical_device(device_id: str) -> str:
        device_id = str(device_id or '').strip() or 'admin'
        return _device_alias_map().get(device_id, device_id)

    def _merge_modality(item: dict, entry: dict) -> None:
        """同一模态只展示一个入口；多个设备/重复模板合并质量，不再出现两个“人脸”。"""
        modality = str(entry.get('modality') or '')
        if not modality:
            return
        bucket = next((m for m in item['modalities'] if m['modality'] == modality), None)
        device = _canonical_device(entry.get('device_id') or 'admin')
        if bucket is None:
            bucket = {
                'modality': modality,
                'device_id': device,
                'devices': [],
                'quality': None,
                'updated_at': entry.get('updated_at'),
                'source': entry.get('source') or 'bio',
            }
            item['modalities'].append(bucket)
        if device and device not in bucket['devices']:
            bucket['devices'].append(device)
        quality = entry.get('quality')
        if quality is not None and (bucket.get('quality') is None or float(quality) > float(bucket['quality'])):
            bucket['quality'] = round(float(quality), 3)
            bucket['device_id'] = device
        if entry.get('updated_at') and not bucket.get('updated_at'):
            bucket['updated_at'] = entry['updated_at']
        item['devices'].add(device)

    def _subjects_payload() -> List[dict]:
        db = _db()
        merged: Dict[str, dict] = {}
        for name, faces in (db.database or {}).items():
            item = merged.setdefault(name, {'subject': name, 'modalities': [], 'devices': set()})
            for face in faces:
                face_device_id = face.get('device_id') or 'admin'
                quality = None
                try:
                    entry = store.get_entry(name, 'face', face_device_id)
                    if entry is not None:
                        quality = round(float(entry.template.quality or 0), 3)
                except Exception:
                    quality = None
                _merge_modality(item, {
                    'modality': 'face',
                    'device_id': face_device_id,
                    'quality': quality,
                    'updated_at': None,
                    'source': 'face',
                })
        for name, entries in _bio_subjects().items():
            item = merged.setdefault(name, {'subject': name, 'modalities': [], 'devices': set()})
            for entry in entries:
                _merge_modality(item, {**entry, 'source': 'bio'})

        out = []
        current_user = str(session.get('user') or '')
        for name, item in merged.items():
            modalities = sorted({m['modality'] for m in item['modalities']})
            faces = list((db.database or {}).get(name, []) or [])
            groups = set()
            list_type = 'white'
            metadata = {}
            face_image_device = ''
            face_image_candidates = []
            for face in faces:
                raw_groups = str(face.get('groups') or 'all')
                if raw_groups and raw_groups != 'all':
                    groups.update(g.strip() for g in raw_groups.split(',') if g.strip())
                list_type = face.get('list_type') or list_type
                device = str(face.get('device_id') or 'admin')
                face_image_candidates.append(device)
                if not metadata and face.get('metadata'):
                    meta = face.get('metadata')
                    if isinstance(meta, str):
                        try:
                            meta = json.loads(meta)
                        except Exception:
                            meta = {}
                    if isinstance(meta, dict):
                        metadata = meta

            # 角色以独立角色文件为准；旧数据从人脸 metadata 兜底
            role = get_role(str(base), name)
            if role:
                is_admin = True
                admin_modalities = role.get('login_modalities') or ['face']
                # 只有声纹/签名、没有脸的管理员，分组和信息模板只能从角色文件取
                if not faces:
                    raw_role_groups = str(role.get('groups') or '').strip()
                    if raw_role_groups and raw_role_groups != 'all':
                        groups.update(g.strip() for g in raw_role_groups.split(',') if g.strip())
                    list_type = str(role.get('list_type') or list_type)
                    if role.get('info_template'):
                        metadata = {**metadata, 'info_template': role['info_template']}
            else:
                is_admin = bool(metadata.get('is_admin'))
                admin_modalities = metadata.get('admin_modalities') or (['face'] if is_admin else [])
            admin_modalities = [m for m in admin_modalities if m in DEFAULT_ADMIN_MODALITIES]
            if list_type == 'black':
                is_admin = False
                admin_modalities = []
            is_super = name == 'admin'

            # 选一张真实存在的底图；设备展示仍用规范 ID，避免同一台机器出现两个名字
            for candidate in face_image_candidates:
                try:
                    if db.check_face_image_exists(name, candidate):
                        face_image_device = candidate
                        break
                except Exception:
                    continue
            face_device = next((m['device_id'] for m in item['modalities']
                                if m['modality'] == 'face'), '')
            can_manage = bool(name and name != 'admin' and name != current_user and
                              (current_user == 'admin' or not is_admin))
            out.append({
                'subject': name,
                'modalities': sorted(item['modalities'], key=lambda x: x['modality']),
                'modality_keys': modalities,
                'devices': sorted(d for d in item['devices'] if d),
                'groups': ','.join(sorted(groups)) if groups else 'all',
                'list_type': list_type,
                'is_admin': is_admin,
                'is_super': is_super,
                'admin_modalities': admin_modalities,
                'can_manage': can_manage,
                'metadata': metadata,
                'info_template': metadata.get('info_template') or {},
                'face_device_id': face_device,
                'face_image_device': face_image_device,
                'has_image': bool(face_image_device),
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
        subjects = _subjects_payload()
        search = (request.args.get('search_name') or '').strip().lower()
        group = (request.args.get('filter_group') or 'all').strip()
        list_type = (request.args.get('filter_list_type') or 'all').strip()
        device = (request.args.get('device_id') or 'all').strip()
        if search:
            subjects = [s for s in subjects if search in s['subject'].lower()]
        if group != 'all':
            subjects = [s for s in subjects
                        if s['groups'] == 'all' or group in s['groups'].split(',')]
        if list_type != 'all':
            subjects = [s for s in subjects if s['list_type'] == list_type]
        if device != 'all':
            subjects = [s for s in subjects if device in s['devices']]
        all_devices = sorted({_canonical_device(str(d.get('device_id'))) for d in (_db().get_all_devices() or [])
                              if d.get('device_id')})
        all_devices = ['admin'] + all_devices
        current_user = str(session.get('user') or '')
        return render_template('features.html', subjects=subjects, specs=_specs(),
                               all_devices=all_devices,
                               current_user=current_user,
                               is_super_admin=(current_user == 'admin'),
                               search_name=request.args.get('search_name', ''),
                               filter_group=group, filter_list_type=list_type,
                               selected_device=device)

    @bp.get('/feature_compare')
    def compare_page():
        return render_template('feature_compare.html', specs=_specs())

    @bp.get('/modality_availability')
    def availability_page():
        """只回答“这台部署的模型引擎能不能用”；采集硬件属于具体设备，见设备详情。"""
        return render_template('modality_availability.html', modalities=_specs())

    @bp.get('/api/features/subjects')
    def api_subjects():
        guard = _login_required()
        if guard:
            return guard
        return jsonify({'ok': True, 'data': _subjects_payload()})

    def _update_face_metadata(name: str, is_admin: bool, admin_modalities: List[str],
                              info_template: Optional[dict] = None) -> None:
        """把角色/信息模板写回已有 face 记录；没有底图时保留原图，只改 metadata。"""
        db = _db()
        for face in list((db.database or {}).get(name, []) or []):
            meta = face.get('metadata') or {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except Exception:
                    meta = {}
            meta = dict(meta)
            meta['is_admin'] = bool(is_admin)
            meta['admin_modalities'] = list(admin_modalities or []) if is_admin else []
            if info_template:
                meta['info_template'] = info_template
            try:
                db.add_face(name, face.get('embedding'), face_image=None,
                            groups=face.get('groups') or 'all',
                            list_type=face.get('list_type') or 'white',
                            metadata=meta, device_id=face.get('device_id') or 'admin',
                            proxy=False)
            except Exception:
                continue

    def _existing_modalities(name: str) -> set:
        out = set()
        try:
            out.update(store.modalities_of(name) or [])
        except Exception:
            pass
        for face in ((_db().database or {}).get(name) or []):
            out.add('face')
        return out

    def _delete_subject_modalities(name: str, modality: Optional[str] = None) -> int:
        """删除主体/某个模态；同一台机器的 Kiosk/Sync 两个设备号一起清掉。"""
        aliases = set(_device_alias_map().keys()) | set(_device_alias_map().values())
        aliases = aliases or {''}
        # 同一个人的特征可能散落在多台设备/多个历史设备号上；删一个模态要全清
        for face in (((_db().database or {}).get(name)) or []):
            if face.get('device_id'):
                aliases.add(str(face['device_id']))
        try:
            for mod in (store.modalities_of(name) or []):
                entry = store.get_entry(name, mod)
                if entry is not None and entry.device_id:
                    aliases.add(str(entry.device_id))
        except Exception:
            pass
        deleted = 0
        targets = [modality] if modality else [None]
        for dev in aliases:
            for mod in targets:
                try:
                    deleted += store.delete(name, mod, dev or None) or 0
                except Exception:
                    pass
                if mod in (None, 'face'):
                    try:
                        deleted += 1 if _db().delete_face(name, dev or None) else 0
                    except Exception:
                        pass
        if not modality:
            try:
                remove_role(str(base), name)
            except Exception:
                pass
        return deleted

    def _parse_json_field(field: str, default):
        raw = request.form.get(field)
        if raw is None or str(raw).strip() == '':
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    def _is_admin_name(name: str) -> bool:
        if name == 'admin' or get_role(str(base), name):
            return True
        for face in ((_db().database or {}).get(name) or []):
            meta = face.get('metadata') or {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except Exception:
                    meta = {}
            if isinstance(meta, dict) and meta.get('is_admin'):
                return True
        return False

    @bp.post('/api/features/enroll')
    def api_enroll():
        guard = _login_required()
        if guard:
            return guard
        name = str(request.form.get('name') or '').strip()
        raw_modalities = request.form.get('modalities') or '[]'
        try:
            modalities = [str(m).strip() for m in json.loads(raw_modalities) if str(m).strip()]
        except Exception:
            return jsonify({'ok': False, 'message': '模态列表格式错误'}), 400
        if not name:
            return jsonify({'ok': False, 'message': '姓名不能为空'}), 400
        if not modalities:
            return jsonify({'ok': False, 'message': '至少选择一个模态'}), 400

        raw_devices = request.form.get('device_ids') or request.form.get('device_id') or ''
        try:
            if str(raw_devices).strip().startswith('['):
                device_ids = [str(d).strip() for d in json.loads(raw_devices) if str(d).strip()]
            else:
                device_ids = [d.strip() for d in str(raw_devices).split(',') if d.strip()]
        except Exception:
            device_ids = []
        if not device_ids or 'admin' in device_ids:
            device_ids = ['admin']
        device_ids = list(dict.fromkeys(_canonical_device(d) for d in device_ids))

        raw_groups = request.form.get('groups') or '[]'
        try:
            groups = [str(g).strip() for g in json.loads(raw_groups) if str(g).strip()] \
                if str(raw_groups).strip().startswith('[') else \
                [g.strip() for g in str(raw_groups).split(',') if g.strip()]
        except Exception:
            groups = []
        groups_str = ','.join(groups) if groups else 'all'
        list_type = str(request.form.get('list_type') or 'white').strip() or 'white'
        is_admin = str(request.form.get('is_admin') or '').lower() in ('1', 'true', 'on', 'yes')
        admin_modalities = [m for m in _parse_json_field('admin_modalities', [])
                            if m in DEFAULT_ADMIN_MODALITIES]
        info_template = _parse_json_field('info_template', {})
        if not isinstance(info_template, dict):
            info_template = {}
        overwrite = str(request.form.get('overwrite') or '').lower() in ('1', 'true', 'on', 'yes')
        current_user = str(session.get('user') or '')
        is_super = current_user == 'admin'

        if list_type == 'black' and is_admin:
            return jsonify({'ok': False, 'message': '黑名单人员不能设为云端管理员'}), 400
        if is_admin and not is_super:
            return jsonify({'ok': False, 'message': '只有超级管理员 admin 可以设置管理员'}), 403
        target_is_admin = _is_admin_name(name)
        if target_is_admin and not is_super:
            return jsonify({'ok': False, 'message': '管理员不能修改同级管理员或超级管理员'}), 403
        if name == 'admin' and not is_super:
            return jsonify({'ok': False, 'message': '不能修改超级管理员'}), 403

        # 黑名单本身就是“禁止后台登录”，必须同时撤掉旧角色，避免只改名单但钥匙还在
        if list_type == 'black':
            try:
                remove_role(str(base), name)
            except Exception:
                pass

        exists = bool(((_db().database or {}).get(name)) or _existing_modalities(name))
        if exists and not overwrite:
            return jsonify({
                'ok': False, 'code': 'exists', 'exists': True,
                'message': f'{name} 已存在同名的特征记录。继续会覆盖所选模态的旧记录，其他特征保留。'
            }), 409

        available = set(modalities) | _existing_modalities(name)
        if is_admin:
            if not admin_modalities:
                admin_modalities = [m for m in DEFAULT_ADMIN_MODALITIES if m in available]
            unavailable = [m for m in admin_modalities if m not in available]
            if unavailable:
                return jsonify({
                    'ok': False,
                    'message': '登录钥匙未注册：' + '、'.join(unavailable) + '，请先录入对应特征'
                }), 400
            if not admin_modalities:
                return jsonify({'ok': False, 'message': '至少选择一种可用于后台登录的特征'}), 400

        # 覆盖只替换本次选中的模态，不会把此人的其他模态一起删掉
        if exists and overwrite:
            for modality in modalities:
                _delete_subject_modalities(name, modality)

        saved: List[dict] = []
        failed: List[dict] = []
        metadata = {
            'is_admin': bool(is_admin),
            'admin_modalities': admin_modalities if is_admin else [],
            'info_template': info_template,
        }
        for device_id in device_ids:
            for modality in modalities:
                upload = request.files.get(f'file_{modality}')
                if upload is None or not upload.filename:
                    failed.append({'modality': modality, 'device_id': device_id,
                                   'reason': '未选择样本文件'})
                    continue
                upload.seek(0)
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
                        sample = BioSample.strokes(json.loads(strokes) if strokes else [],
                                                   image=_decode_image(raw))
                    else:
                        image = _decode_image(raw)
                        if image is None:
                            raise ValueError('图片解析失败')
                        image_for_face = image
                        sample = BioSample.image(image)
                except Exception as exc:  # noqa: BLE001
                    failed.append({'modality': modality, 'device_id': device_id,
                                   'reason': f'样本无法解析：{exc}'})
                    continue

                try:
                    result = service.enroll(name, modality, [sample], device_id=device_id,
                                            min_samples=1, min_quality=0.35 if modality != 'face' else 0.3,
                                            use_liveness=False)
                    # 证件照/自拍常见“脸占满整幅”，检测器会漏；补一圈边再试一次
                    if not result.ok and modality == 'face' and image_for_face is not None:
                        import cv2
                        padded = cv2.copyMakeBorder(image_for_face, 200, 200, 200, 200,
                                                    cv2.BORDER_REPLICATE)
                        result = service.enroll(name, modality, [BioSample.image(padded)],
                                                device_id=device_id, min_samples=1,
                                                min_quality=0.3, use_liveness=False)
                except Exception as exc:  # noqa: BLE001
                    failed.append({'modality': modality, 'device_id': device_id,
                                   'reason': f'注册异常：{exc}'})
                    continue
                if not result.ok:
                    failed.append({'modality': modality, 'device_id': device_id,
                                   'reason': '；'.join(result.issues) or '未通过校验'})
                    continue
                saved.append({'modality': modality, 'device_id': device_id,
                              'quality': round(float(result.quality or 0), 3)})
                if modality in FACE_MODALITIES and image_for_face is not None:
                    try:
                        entry = store.get_entry(name, 'face', device_id)
                        embedding = None
                        if entry is not None:
                            embedding = entry.template.arrays.get('embedding')
                        if embedding is not None:
                            _db().add_face(name, np.asarray(embedding, dtype=np.float32),
                                           face_image=image_for_face, device_id=device_id,
                                           groups=groups_str, list_type=list_type,
                                           metadata=metadata, proxy=False)
                    except Exception as exc:  # noqa: BLE001
                        failed.append({'modality': 'face(镜像)', 'device_id': device_id,
                                       'reason': str(exc)})
                try:
                    captures.save_capture(name, modality, raw,
                                          store.get_entry(name, modality, device_id).template,
                                          device_id=device_id,
                                          meta={'source': 'web_features', 'groups': groups_str,
                                                'list_type': list_type})
                except Exception:
                    pass

        # 角色单独落盘；即使没有录入人脸，声纹/签名管理员也能登记
        if is_admin:
            try:
                set_role(str(base), name, admin_modalities,
                         extra={'groups': groups_str, 'list_type': list_type,
                                'info_template': info_template})
                _update_face_metadata(name, True, admin_modalities, info_template)
            except Exception as exc:  # noqa: BLE001
                failed.append({'modality': 'admin', 'device_id': '', 'reason': str(exc)})
        elif target_is_admin and is_super:
            try:
                remove_role(str(base), name)
                _update_face_metadata(name, False, [], info_template)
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
        current_user = str(session.get('user') or '')
        target_admin = _is_admin_name(subject)
        if subject == 'admin' or subject == current_user:
            return jsonify({'ok': False, 'message': '不能删除超级管理员或当前登录的自己'}), 403
        if target_admin and current_user != 'admin':
            return jsonify({'ok': False, 'message': '管理员不能删除同级管理员或超级管理员'}), 403
        deleted = _delete_subject_modalities(subject, modality or None)
        if not modality:
            try:
                _db().database.pop(subject, None)
            except Exception:
                pass
        return jsonify({'ok': True, 'deleted': deleted})

    @bp.get('/api/features/template.zip')
    def download_template():
        guard = _login_required()
        if guard:
            return guard
        readme = """CaosBioGuard 多模态批量导入模板

一、目录结构
  多模态导入模板/
    说明.txt
    业务总模板.csv                 可选：所有人的公共字段
    张三/
      信息.json                    可选：覆盖业务总模板里的字段
      face.jpg                     人脸（文件名固定）
      voiceprint.wav               声纹
      fingerprint.png              指纹
      palmprint.png                掌纹
      vein.png                     指静脉
      iris.png                     虹膜
      retina.png                   视网膜
      gait.mp4                     步态
      signature.png                签名

二、最少需要什么
  每个人一个文件夹，文件夹名就是姓名；文件夹里至少放一个特征文件。
  不用的模态直接不放文件，不会报错。

三、信息.json 字段
  {
    "name": "张三",
    "device_ids": ["admin"],       // admin=全局；也可填具体设备号
    "groups": ["attendance", "access"],
    "list_type": "white",         // white 白名单 / black 黑名单
    "is_admin": false,
    "admin_modalities": ["face"], // 仅 face/voiceprint/signature
    "info_template": {"employee_no": "E001", "department": "生产部", "shift": "白班"}
  }

四、业务总模板.csv
  表头：姓名,所属设备,业务分组,名单类型,是否管理员,登录特征,工号,部门,班次,有效期,通行区域
  每行一个人；文件夹里的信息.json 优先级更高。

五、样本要求
  人脸：正脸、无口罩墨镜、光线均匀，JPG/PNG。
  声纹：安静环境朗读 3-8 秒，建议念“1、2、3、4、5，今天天气很好”，WAV。
  指纹/掌纹/静脉/虹膜/视网膜：对应采集器导出的图，不要手机拍屏幕。
  步态：正面走向镜头 3-5 秒，全身入镜，MP4。
  签名：白纸黑字完整签名后拍照/扫描，PNG/JPG。

六、导入规则
  同名人员默认跳过并提示，不会无感覆盖；需要覆盖时在页面勾选覆盖或先删除旧记录。
  黑名单人员不能设为管理员；只有超级管理员可以导入管理员。
"""
        csv_text = (
            '姓名,所属设备,业务分组,名单类型,是否管理员,登录特征,工号,部门,班次,有效期,通行区域\n'
            '张三,admin,attendance|access,white,否,face,E001,生产部,白班,2027-12-31,A区\n'
            '李四,admin,attendance,white,否,face,E002,质检部,白班,2027-12-31,-\n'
        )
        info_zhang = json.dumps({
            'name': '张三', 'device_ids': ['admin'],
            'groups': ['attendance', 'access'], 'list_type': 'white',
            'is_admin': False, 'admin_modalities': ['face'],
            'info_template': {'employee_no': 'E001', 'department': '生产部',
                              'shift': '白班', 'valid_until': '2027-12-31', 'area': 'A区'}
        }, ensure_ascii=False, indent=2)
        info_li = json.dumps({
            'name': '李四', 'device_ids': ['admin'],
            'groups': ['attendance'], 'list_type': 'white',
            'is_admin': False, 'admin_modalities': ['face'],
            'info_template': {'employee_no': 'E002', 'department': '质检部', 'shift': '白班'}
        }, ensure_ascii=False, indent=2)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('说明.txt', readme)
            z.writestr('业务总模板.csv', '\ufeff' + csv_text)
            z.writestr('张三/信息.json', info_zhang)
            z.writestr('李四/信息.json', info_li)
        buf.seek(0)
        return send_file(buf, mimetype='application/zip', as_attachment=True,
                         download_name='CaosBioGuard_多模态导入模板.zip')

    @bp.post('/api/features/import')
    def api_import():
        guard = _login_required()
        if guard:
            return guard
        upload = request.files.get('file')
        if upload is None or not upload.filename:
            return jsonify({'ok': False, 'message': '请选择 zip 压缩包'}), 400
        raw_zip = upload.read()
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw_zip))
        except Exception as exc:
            return jsonify({'ok': False, 'message': f'无法读取 zip：{exc}'}), 400

        # 防止 zip slip；只接受正常的相对路径
        names = []
        for name in zf.namelist():
            norm = name.replace('\\', '/')
            if norm.startswith('/') or '..' in Path(norm).parts:
                continue
            names.append(norm)
        file_set = set(names)

        # 根目录业务总模板（可选）
        defaults = {}
        root_csv = next((n for n in names if n.lower().endswith('业务总模板.csv')), None)
        if root_csv:
            try:
                text = zf.read(root_csv).decode('utf-8-sig', errors='ignore')
                for row in csv.DictReader(io.StringIO(text)):
                    key = str(row.get('姓名') or '').strip()
                    if key:
                        defaults[key] = row
            except Exception:
                pass

        modality_files = {
            'face': 'face.jpg', 'voiceprint': 'voiceprint.wav',
            'fingerprint': 'fingerprint.png', 'palmprint': 'palmprint.png',
            'vein': 'vein.png', 'iris': 'iris.png', 'retina': 'retina.png',
            'gait': 'gait.mp4', 'signature': 'signature.png',
        }
        known = set(modality_files.values()) | {'信息.json', 'info.json', '业务信息.csv'}
        folders = []
        for n in names:
            parts = Path(n).parts
            if len(parts) == 1 and n.endswith('/'):
                folders.append(parts[0])
            elif len(parts) >= 2 and not n.startswith('__MACOSX/'):
                folders.append(parts[0])
        folders = sorted({f for f in folders if f and not f.startswith('.')})

        saved, failed = [], []
        current_user = str(session.get('user') or '')
        is_super = current_user == 'admin'
        for folder in folders:
            folder_files = [n for n in names if n.startswith(folder + '/')]
            media = {n.split('/')[-1]: n for n in folder_files
                     if n.split('/')[-1] in modality_files.values()}
            if not media:
                continue
            info = {}
            for meta_name in ('信息.json', 'info.json'):
                meta_path = f'{folder}/{meta_name}'
                if meta_path in file_set:
                    try:
                        info = json.loads(zf.read(meta_path).decode('utf-8-sig'))
                    except Exception as exc:
                        failed.append({'name': folder, 'modality': '信息', 'reason': f'JSON 解析失败: {exc}'})
                    break
            csv_path = f'{folder}/业务信息.csv'
            if not info and csv_path in file_set:
                try:
                    rows = list(csv.DictReader(io.StringIO(zf.read(csv_path).decode('utf-8-sig', errors='ignore'))))
                    info = {str(r.get('字段') or r.get('key') or '').strip(): str(r.get('值') or r.get('value') or '').strip()
                            for r in rows if (r.get('字段') or r.get('key'))}
                except Exception:
                    pass
            default = defaults.get(folder, {})
            name = str(info.get('name') or default.get('姓名') or folder).strip()
            if not name:
                failed.append({'name': folder, 'modality': '姓名', 'reason': '姓名为空'})
                continue
            raw_devices = info.get('device_ids') or default.get('所属设备') or 'admin'
            if isinstance(raw_devices, str):
                devices = [d.strip() for d in raw_devices.replace('|', ',').split(',') if d.strip()]
            else:
                devices = [str(d).strip() for d in raw_devices if str(d).strip()]
            if not devices or 'admin' in devices:
                devices = ['admin']
            devices = list(dict.fromkeys(_canonical_device(d) for d in devices))
            raw_groups = info.get('groups') or default.get('业务分组') or []
            if isinstance(raw_groups, str):
                groups = [g.strip() for g in raw_groups.replace('|', ',').split(',') if g.strip()]
            else:
                groups = [str(g).strip() for g in raw_groups if str(g).strip()]
            groups_str = ','.join(groups) if groups else 'all'
            list_type = str(info.get('list_type') or default.get('名单类型') or 'white').strip().lower()
            if list_type in ('白名单', 'white'):
                list_type = 'white'
            elif list_type in ('黑名单', 'black'):
                list_type = 'black'
            else:
                list_type = 'white'
            is_admin = info.get('is_admin')
            if is_admin is None:
                is_admin = str(default.get('是否管理员') or '').lower() in ('1', 'true', 'yes', '是')
            is_admin = bool(is_admin)
            admin_modalities = info.get('admin_modalities')
            if admin_modalities is None:
                admin_modalities = [m.strip() for m in str(default.get('登录特征') or '').replace('|', ',').split(',') if m.strip()]
            admin_modalities = [m for m in admin_modalities if m in DEFAULT_ADMIN_MODALITIES]
            if is_admin and (not is_super or list_type == 'black'):
                failed.append({'name': name, 'modality': '管理员', 'reason': '黑名单或当前账号无权设置管理员'})
                is_admin = False
                admin_modalities = []
            info_template = info.get('info_template') or {}
            if not isinstance(info_template, dict):
                info_template = {}
            for key in ('工号', '部门', '班次', '有效期', '通行区域'):
                if default.get(key):
                    info_template.setdefault(key, default[key])
            metadata = {'is_admin': is_admin,
                        'admin_modalities': admin_modalities if is_admin else [],
                        'info_template': info_template}
            existing = bool((_db().database or {}).get(name)) or bool(_existing_modalities(name))
            if existing:
                failed.append({'name': name, 'modality': '同名', 'reason': '已存在，已跳过（不覆盖）'})
                continue
            for modality, filename in modality_files.items():
                path = f'{folder}/{filename}'
                if path not in file_set:
                    continue
                raw = zf.read(path)
                sample = None
                image_for_face = None
                try:
                    if modality == 'voiceprint':
                        wav = _read_wav(raw)
                        if wav is None:
                            raise ValueError('WAV 解析失败')
                        sample = BioSample.audio(*wav)
                    elif modality == 'gait':
                        tmp = os.path.join(str(base), 'dd', f'_gait_import_{int(time.time() * 1000)}.mp4')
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
                        sample = BioSample.strokes([], image=_decode_image(raw))
                    else:
                        image = _decode_image(raw)
                        if image is None:
                            raise ValueError('图片解析失败')
                        image_for_face = image
                        sample = BioSample.image(image)
                except Exception as exc:
                    failed.append({'name': name, 'modality': modality, 'reason': f'无法解析：{exc}'})
                    continue
                for device_id in devices:
                    try:
                        result = service.enroll(name, modality, [sample], device_id=device_id,
                                                min_samples=1, min_quality=0.35 if modality != 'face' else 0.3,
                                                use_liveness=False)
                        # 批量导入的人脸常是证件照/大头照，检测器会漏；补边再试一次
                        if not result.ok and modality == 'face' and image_for_face is not None:
                            import cv2
                            padded = cv2.copyMakeBorder(image_for_face, 200, 200, 200, 200,
                                                        cv2.BORDER_REPLICATE)
                            result = service.enroll(name, modality, [BioSample.image(padded)],
                                                    device_id=device_id, min_samples=1,
                                                    min_quality=0.3, use_liveness=False)
                    except Exception as exc:
                        failed.append({'name': name, 'modality': modality, 'reason': str(exc)})
                        continue
                    if not result.ok:
                        failed.append({'name': name, 'modality': modality,
                                       'reason': '；'.join(result.issues) or '未通过校验'})
                        continue
                    saved.append({'name': name, 'modality': modality, 'device_id': device_id,
                                  'quality': round(float(result.quality or 0), 3)})
                    if modality == 'face' and image_for_face is not None:
                        try:
                            entry = store.get_entry(name, 'face', device_id)
                            emb = entry.template.arrays.get('embedding') if entry else None
                            if emb is not None:
                                _db().add_face(name, np.asarray(emb, dtype=np.float32),
                                               face_image=image_for_face, device_id=device_id,
                                               groups=groups_str, list_type=list_type,
                                               metadata=metadata, proxy=False)
                        except Exception as exc:
                            failed.append({'name': name, 'modality': 'face(镜像)', 'reason': str(exc)})
            if is_admin:
                try:
                    set_role(str(base), name, admin_modalities,
                             extra={'groups': groups_str, 'list_type': list_type,
                                    'info_template': info_template})
                    _update_face_metadata(name, True, admin_modalities, info_template)
                except Exception as exc:
                    failed.append({'name': name, 'modality': '管理员', 'reason': str(exc)})

        return jsonify({'ok': bool(saved), 'saved': saved, 'failed': failed,
                        'message': f'导入完成：{len({s["name"] for s in saved})} 人，{len(saved)} 项；'
                                   f'{len(failed)} 条未导入'})

    @bp.get('/api/device_hardware/<device_id>')
    def api_device_hardware_get(device_id):
        guard = _login_required()
        if guard:
            return guard
        db = _db()
        canonical = _canonical_device(device_id)
        details = db.get_device_details(canonical) or db.get_device_details(device_id) or {}
        hardware = db.get_device_hardware(canonical) or db.get_device_hardware(device_id) or {}
        local = _is_local_device(canonical)
        probe = _probe_with_live() if local else None
        return jsonify({
            'ok': True,
            'device_id': canonical,
            'local': local,
            'hardware': hardware,
            'ip_address': details.get('ip_address'),
            'last_seen': details.get('last_seen'),
            'probe': probe,
            'profile': (probe or {}).get('platform') if probe else None,
        })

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
        device_id = _canonical_device(device_id)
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
