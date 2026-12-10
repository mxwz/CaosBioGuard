"""多模态管理：特征管理 / 特征比对 / 模态可用性。

复用 biometrics 下的模板库、引擎注册器与硬件探测；人脸仍与既有
``db_manager`` 双向兼容（新注册的人脸会镜像进人脸库，旧人脸也能在特征列表里看到）。
"""
from __future__ import annotations

import json
import io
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

try:
    from pypinyin import Style, lazy_pinyin
except Exception:  # 拼音库缺失时搜索自动退回中文子串
    Style = None
    lazy_pinyin = None

FACE_MODALITIES = {'face'}

# 云端配置缺失时的兜底模板，字段与现场 cloud.ini 保持一致。
DEFAULT_BUSINESS_TEMPLATES = {
    'company': [
        {'name': 'name', 'type': 'text', 'label': '姓名', 'required': False},
        {'name': 'gender', 'type': 'enum', 'label': '性别', 'required': False},
        {'name': 'id_card', 'type': 'text', 'label': '身份证号', 'required': False},
        {'name': 'phone', 'type': 'text', 'label': '联系电话', 'required': False},
        {'name': 'email', 'type': 'text', 'label': '电子邮箱', 'required': False},
        {'name': 'employee_id', 'type': 'text', 'label': '工号', 'required': False},
        {'name': 'department', 'type': 'text', 'label': '部门', 'required': False},
        {'name': 'position', 'type': 'text', 'label': '职位', 'required': False},
        {'name': 'hire_date', 'type': 'date', 'label': '入职日期', 'required': False},
        {'name': 'status', 'type': 'enum', 'label': '员工状态', 'required': False},
        {'name': 'access_level', 'type': 'enum', 'label': '门禁权限级别', 'required': False},
        {'name': 'validity_period', 'type': 'datetime', 'label': '有效期', 'required': False},
        {'name': 'note', 'type': 'text', 'label': '备注', 'required': False},
    ],
    'community': [
        {'name': 'name', 'type': 'text', 'label': '姓名', 'required': False},
        {'name': 'gender', 'type': 'enum', 'label': '性别', 'required': False},
        {'name': 'id_card', 'type': 'text', 'label': '身份证号', 'required': False},
        {'name': 'phone', 'type': 'text', 'label': '联系电话', 'required': False},
        {'name': 'email', 'type': 'text', 'label': '电子邮箱', 'required': False},
        {'name': 'building_no', 'type': 'text', 'label': '楼栋号', 'required': False},
        {'name': 'unit_no', 'type': 'text', 'label': '单元号', 'required': False},
        {'name': 'room_no', 'type': 'text', 'label': '房号', 'required': False},
        {'name': 'property_type', 'type': 'enum', 'label': '房产性质', 'required': False},
        {'name': 'owner_name', 'type': 'text', 'label': '业主姓名', 'required': False},
        {'name': 'resident_type', 'type': 'enum', 'label': '人员类型', 'required': False},
        {'name': 'access_areas', 'type': 'multiselect', 'label': '通行区域', 'required': False},
        {'name': 'validity_period', 'type': 'datetime', 'label': '有效期', 'required': False},
        {'name': 'note', 'type': 'text', 'label': '备注', 'required': False},
    ],
}

DEFAULT_BUSINESS_ENUMS = {
    'gender': ['男', '女', '其他'],
    'status': ['在职', '离职', '休假', '调岗', '实习', '待入职', '停薪留职', '退休'],
    'access_level': ['1-普通员工', '2-管理层', '3-受限区域', '4-临时员工',
                     '5-承包商', '6-访客', '7-实习生', '8-其他'],
    'property_type': ['自有', '租赁', '国有', '集体所有', '联营企业', '股份制企业',
                      '港澳台投资', '涉外房产', '其他'],
    'resident_type': ['业主', '家属', '租客', '访客', '物业', '施工', '其他'],
    'access_areas': ['大门', '单元门', '地下室'],
}

TEMPLATE_META = {
    'company': {'label': '公司考勤信息', 'group': 'attendance', 'group_label': '考勤'},
    'community': {'label': '社区门禁信息', 'group': 'access', 'group_label': '门禁'},
}


def _pinyin_hints(text: str) -> Tuple[str, str]:
    if lazy_pinyin is None or not text:
        return '', ''
    try:
        full = ''.join(lazy_pinyin(text)).lower()
        initials = ''.join(lazy_pinyin(text, style=Style.FIRST_LETTER)).lower()
        return full, initials
    except Exception:
        return '', ''


def _normalize_info_template(raw: Any, defs: Dict[str, List[dict]]) -> Dict[str, dict]:
    """把新旧两种信息模板统一成 {模板键: {enabled: bool, 字段: 值}}。

    新格式（推荐）::

        {"company": {"enabled": true, "employee_id": "E001"},
         "community": {"enabled": false}}

    旧格式是扁平字典，会按字段名自动归到 company/community。
    """
    if not isinstance(raw, dict) or not raw:
        return {}
    structured = any(isinstance(v, dict) and (k in defs or 'enabled' in v)
                     for k, v in raw.items())
    out: Dict[str, dict] = {}
    if structured:
        for key, value in raw.items():
            if not isinstance(value, dict):
                continue
            payload = value.get('fields') if isinstance(value.get('fields'), dict) else value
            clean = {k: v for k, v in payload.items()
                     if k not in ('enabled', 'fields') and v not in (None, '', [])}
            out[str(key)] = {'enabled': bool(value.get('enabled', True)), **clean}
        return out

    aliases = {'employee_no': 'employee_id', 'valid_until': 'validity_period',
               'area': 'access_areas'}
    flat = {aliases.get(k, k): v for k, v in raw.items() if v not in (None, '', [])}
    matched_keys = set()
    for key, fields in defs.items():
        names = {f.get('name') for f in fields}
        matched = {k: v for k, v in flat.items() if k in names}
        if matched:
            matched_keys |= set(matched)
            out[key] = {'enabled': True, **matched}
    rest = {k: v for k, v in flat.items() if k not in matched_keys}
    if rest:
        out['other'] = {'enabled': True, **rest}
    return out


def _info_sections(raw: Any, defs: Dict[str, List[dict]], groups: str = 'all',
                   subject: str = '') -> List[dict]:
    """把模板值渲染成详情弹窗可直接展示的分组字段。"""
    normalized = _normalize_info_template(raw, defs)
    wanted_groups = {'all'} if not groups or groups == 'all' else set(groups.split(','))
    sections = []
    for key, fields in defs.items():
        meta = TEMPLATE_META.get(key, {'label': key, 'group': '', 'group_label': ''})
        if wanted_groups != {'all'} and meta.get('group') and meta['group'] not in wanted_groups:
            continue
        data = normalized.get(key) or {}
        enabled = bool(data.get('enabled'))
        values = {k: v for k, v in data.items() if k != 'enabled'}
        rendered = []
        for field in fields:
            value = values.get(field.get('name'))
            if field.get('name') == 'name' and not value:
                value = subject
            if isinstance(value, (list, tuple)):
                value = '、'.join(str(v) for v in value if str(v).strip())
            rendered.append({
                'key': field.get('name'),
                'label': field.get('label') or field.get('name'),
                'type': field.get('type') or 'text',
                'value': '' if value is None else str(value),
            })
        sections.append({
            'key': key,
            'label': meta['label'],
            'group': meta.get('group') or '',
            'group_label': meta.get('group_label') or '',
            'enabled': enabled,
            'status': ('已启用' if enabled else '未启用') if values else '未填写',
            'fields': rendered,
        })
    # 配置里没有定义、但导入时保留的自定义模板也展示出来
    for key, data in normalized.items():
        if key in defs:
            continue
        values = {k: v for k, v in data.items() if k != 'enabled'}
        sections.append({
            'key': key, 'label': key, 'group': '', 'group_label': '',
            'enabled': bool(data.get('enabled')),
            'status': '已启用' if data.get('enabled') else '未启用',
            'fields': [{'key': k, 'label': k, 'type': 'text', 'value': str(v)}
                       for k, v in values.items()],
        })
    return sections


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

    def _business_templates() -> Dict[str, List[dict]]:
        """读取 cloud.ini 的两套业务模板；配置为空时用内置兜底。"""
        defs: Dict[str, List[dict]] = {}
        try:
            raw = config_manager.get_templates() or {}
        except Exception:
            raw = {}
        if not raw:
            raw = DEFAULT_BUSINESS_TEMPLATES
        for key, fields in raw.items():
            if isinstance(fields, list) and fields:
                defs[str(key)] = fields
        if not defs:
            defs = DEFAULT_BUSINESS_TEMPLATES
        return defs

    def _business_enums() -> Dict[str, List[str]]:
        try:
            enums = config_manager.get_enums() or {}
        except Exception:
            enums = {}
        return {**DEFAULT_BUSINESS_ENUMS, **enums}

    def _template_payload() -> List[dict]:
        enums = _business_enums()
        out = []
        for key, fields in _business_templates().items():
            meta = TEMPLATE_META.get(key, {'label': key, 'group': '', 'group_label': ''})
            out.append({
                'key': key,
                'label': meta['label'],
                'group': meta.get('group') or '',
                'group_label': meta.get('group_label') or '',
                'fields': [{**field, 'options': enums.get(field.get('name'), [])}
                           for field in fields],
            })
        return out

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
            group_text = ','.join(sorted(groups)) if groups else 'all'
            info_raw = metadata.get('info_template') or {}
            pinyin_full, pinyin_initials = _pinyin_hints(str(name))
            out.append({
                'subject': name,
                'modalities': sorted(item['modalities'], key=lambda x: x['modality']),
                'modality_keys': modalities,
                'devices': sorted(d for d in item['devices'] if d),
                'groups': group_text,
                'list_type': list_type,
                'is_admin': is_admin,
                'is_super': is_super,
                'admin_modalities': admin_modalities,
                'can_manage': can_manage,
                'metadata': metadata,
                'info_template': info_raw,
                'info_sections': _info_sections(info_raw, _business_templates(), group_text, str(name)),
                'pinyin': pinyin_full,
                'pinyin_initials': pinyin_initials,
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
        # 筛选全部交给前端多选下拉，服务端一次返回全量，避免旧 URL 参数把选项裁掉。
        subjects = _subjects_payload()
        all_devices = sorted({_canonical_device(str(d.get('device_id'))) for d in (_db().get_all_devices() or [])
                              if d.get('device_id')})
        all_devices = ['admin'] + all_devices
        current_user = str(session.get('user') or '')
        return render_template('features.html', subjects=subjects, specs=_specs(),
                               all_devices=all_devices,
                               business_templates=_template_payload(),
                               current_user=current_user,
                               is_super_admin=(current_user == 'admin'))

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
        info_template = _normalize_info_template(info_template, _business_templates())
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

        defs = _business_templates()
        enums = _business_enums()

        def example_value(field):
            name = field.get('name') or ''
            mapping = {
                'name': '张三', 'gender': '男', 'id_card': '440300199001011234',
                'phone': '13800138000', 'email': 'zhangsan@example.com',
                'employee_id': 'E001', 'department': '生产部', 'position': '操作员',
                'hire_date': '2024-03-01', 'status': '在职',
                'access_level': '1-普通员工', 'validity_period': '2027-12-31T23:59',
                'note': '模板示例，可留空', 'building_no': '3栋', 'unit_no': '2单元',
                'room_no': '501', 'property_type': '租赁', 'owner_name': '李业主',
                'resident_type': '租客',
            }
            if name == 'access_areas':
                return ['大门', '单元门']
            if field.get('type') == 'enum':
                options = enums.get(name) or []
                return options[0] if options else ''
            return mapping.get(name, '')

        readme = """CaosBioGuard 多模态批量导入模板（每人一个文件夹，不再使用业务总模板）

一、目录结构
  CaosBioGuard_多模态导入模板/
    说明.txt
    模板/
      公司考勤模板.json          仅作字段参考，不参与导入
      社区门禁模板.json          仅作字段参考，不参与导入
    样本示例/
      face_sample.jpg            人脸样例（合成图，仅示意格式）
      voiceprint_sample.wav      声纹样例（合成语音，仅示意格式）
      signature_sample.png       签名样例（合成签名，仅示意格式）
      fingerprint_sample.png     指纹示意图
      palmprint_sample.png       掌纹示意图
      vein_sample.png            指静脉示意图
      iris_sample.png            虹膜示意图
      retina_sample.png          视网膜示意图
      gait_sample.mp4            步态示意图
      说明.txt                   样本说明
    张三/
      信息.json                  必需，这个人的全部业务信息
      face.jpg                   人脸（文件名固定）
      voiceprint.wav             声纹
      fingerprint.png            指纹
      palmprint.png              掌纹
      vein.png                   指静脉
      iris.png                   虹膜
      retina.png                 视网膜
      gait.mp4                   步态
      signature.png              签名
    李四/
      信息.json
      ...

二、导入以什么为准
  只读取每个人文件夹里的「信息.json」。根目录没有业务总模板，
  也不需要 CSV/XLSX；文件夹名就是姓名，信息.json 里的 name 可覆盖它。
  没有「信息.json」的文件夹（例如 模板/、样本示例/）会被直接忽略，不会建人。

三、信息.json 的两套业务模板
  {
    "name": "张三",
    "device_ids": ["admin"],
    "groups": ["attendance", "access"],
    "list_type": "white",
    "is_admin": false,
    "admin_modalities": ["face"],
    "templates": {
      "company": {
        "enabled": true,
        "employee_id": "E001",
        "department": "生产部"
      },
      "community": {
        "enabled": false,
        "building_no": "3栋",
        "room_no": "501"
      }
    }
  }

  company   = 公司考勤信息，对应“考勤”分组。
  community = 社区门禁信息，对应“门禁”分组。
  两个模板可以同时 enabled=true，也可以只启用其中一个。
  enabled 为 true 才导入并显示该模板；为 false 时字段留空即可。
  启用 company 会自动补上 attendance 分组，启用 community 会自动补上 access 分组；
  也可以在 groups 里显式写全。模板字段名、类型、枚举值见「模板/」下的两个 JSON。

四、样本要求
  人脸：正脸、无口罩墨镜、光线均匀，人脸占画面 1/3 以上，JPG/PNG。
  声纹：安静环境自然朗读 3-8 秒，建议念“1、2、3、4、5，今天天气很好”，WAV。
  指纹/掌纹/静脉/虹膜/视网膜：对应采集器导出的原图，不要手机拍屏幕。
  步态：正面走向镜头 3-5 秒，全身入镜，MP4。
  签名：白纸黑字完整手写签名后拍照/扫描，PNG/JPG；不要打印体，不要只写一个字。
  「样本示例/」里的文件是合成样例，只用来看格式，不要当真实人员入库；
  正式导入前请替换成本人的真实样本。

五、导入规则
  同名人员默认跳过并提示，不会无感覆盖；需要覆盖时先在页面删除旧记录。
  黑名单人员不能设为管理员；只有超级管理员 admin 可以导入管理员。
  管理员登录钥匙只允许 face / voiceprint / signature。
  一个模态文件可以不放；不放就不会注册该模态，不会报错。
"""
        template_schema = {}
        file_labels = {'company': '公司考勤', 'community': '社区门禁'}
        for key, fields in defs.items():
            meta = TEMPLATE_META.get(key, {'label': key, 'group': '', 'group_label': ''})
            schema = {'template': key, 'label': meta['label'],
                      'group': meta.get('group') or '', 'enabled': True}
            for field in fields:
                schema[field.get('name')] = example_value(field)
            file_label = file_labels.get(key, meta['label'])
            template_schema[f'模板/{file_label}模板.json'] = json.dumps(
                schema, ensure_ascii=False, indent=2)

        company_values = {f['name']: example_value(f) for f in defs.get('company', [])}
        community_values = {f['name']: example_value(f) for f in defs.get('community', [])}
        info_zhang = json.dumps({
            'name': '张三', 'device_ids': ['admin'],
            'groups': ['attendance', 'access'], 'list_type': 'white',
            'is_admin': False, 'admin_modalities': ['face'],
            'templates': {
                'company': {'enabled': True, **company_values},
                'community': {'enabled': True, **community_values},
            },
        }, ensure_ascii=False, indent=2)
        info_li = json.dumps({
            'name': '李四', 'device_ids': ['admin'],
            'groups': ['access'], 'list_type': 'white',
            'is_admin': False, 'admin_modalities': ['face'],
            'templates': {
                'company': {'enabled': False},
                'community': {'enabled': True, **community_values},
            },
        }, ensure_ascii=False, indent=2)

        sample_dir = Path(__file__).resolve().parent / 'static' / 'import_samples'
        sample_map = {
            '样本示例/face_sample.jpg': 'face_sample.jpg',
            '样本示例/voiceprint_sample.wav': 'voiceprint_sample.wav',
            '样本示例/signature_sample.png': 'signature_sample.png',
            '样本示例/fingerprint_sample.png': 'fingerprint_sample.png',
            '样本示例/palmprint_sample.png': 'palmprint_sample.png',
            '样本示例/vein_sample.png': 'vein_sample.png',
            '样本示例/iris_sample.png': 'iris_sample.png',
            '样本示例/retina_sample.png': 'retina_sample.png',
            '样本示例/gait_sample.mp4': 'gait_sample.mp4',
        }
        sample_readme = (
            '样本示例说明\n'
            '============\n'
            '这些文件是合成样例，只用于说明“应该提交什么格式”，不是真实人员生物特征。\n'
            '正式导入时，请把每个人文件夹里的固定文件名替换成本人的真实样本。\n\n'
            'face_sample.jpg        对应 face.jpg，正脸证件照式构图。\n'
            'voiceprint_sample.wav  对应 voiceprint.wav，朗读“1、2、3、4、5，今天天气很好”。\n'
            'signature_sample.png   对应 signature.png，白纸黑字完整签名。\n'
            'fingerprint_sample.png 对应 fingerprint.png，指纹采集器导出图。\n'
            'palmprint_sample.png   对应 palmprint.png，掌纹采集图。\n'
            'vein_sample.png        对应 vein.png，近红外指静脉图。\n'
            'iris_sample.png        对应 iris.png，虹膜特写。\n'
            'retina_sample.png      对应 retina.png，眼底相机图。\n'
            'gait_sample.mp4        对应 gait.mp4，正面全身行走剪影。\n'
        )

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('说明.txt', readme)
            for path, text in template_schema.items():
                z.writestr(path, text)
            z.writestr('样本示例/说明.txt', sample_readme)
            for path, filename in sample_map.items():
                source = sample_dir / filename
                if source.exists():
                    z.write(source, path)
            z.writestr('张三/信息.json', info_zhang)
            z.writestr('李四/信息.json', info_li)
        buf.seek(0)
        return send_file(buf, mimetype='application/zip', as_attachment=True,
                         download_name='CaosBioGuard_多模态导入模板.zip')

    @bp.get('/api/features/samples.zip')
    def download_samples():
        """单独下载样本文件，方便用户不打开模板包也能看格式。"""
        guard = _login_required()
        if guard:
            return guard
        sample_dir = Path(__file__).resolve().parent / 'static' / 'import_samples'
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            for source in sorted(sample_dir.glob('*')):
                if source.is_file():
                    z.write(source, f'样本示例/{source.name}')
            z.writestr('样本示例/说明.txt', (
                '这些是合成样例，只说明格式；正式录入请使用本人真实样本。\n'
                'face_sample.jpg / voiceprint_sample.wav / signature_sample.png 是最常用的三个。\n'
            ))
        buf.seek(0)
        return send_file(buf, mimetype='application/zip', as_attachment=True,
                         download_name='CaosBioGuard_多模态样本示例.zip')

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

        # 只认每个人文件夹里的 信息.json；根目录不再有业务总模板。
        # 模板/ 和 样本示例/ 没有 信息.json，会被自然忽略。
        modality_files = {
            'face': 'face.jpg', 'voiceprint': 'voiceprint.wav',
            'fingerprint': 'fingerprint.png', 'palmprint': 'palmprint.png',
            'vein': 'vein.png', 'iris': 'iris.png', 'retina': 'retina.png',
            'gait': 'gait.mp4', 'signature': 'signature.png',
        }
        folders = []
        for n in names:
            parts = Path(n).parts
            if len(parts) == 1 and n.endswith('/'):
                folders.append(parts[0])
            elif len(parts) >= 2 and not n.startswith('__MACOSX/'):
                folders.append(parts[0])
        ignored = {'模板', '样本示例', '__MACOSX'}
        folders = sorted({f for f in folders
                          if f and not f.startswith('.') and f not in ignored})

        saved, failed = [], []
        current_user = str(session.get('user') or '')
        is_super = current_user == 'admin'
        for folder in folders:
            meta_path = next((f'{folder}/{meta_name}' for meta_name in ('信息.json', 'info.json')
                              if f'{folder}/{meta_name}' in file_set), None)
            if not meta_path:
                continue
            try:
                info = json.loads(zf.read(meta_path).decode('utf-8-sig'))
            except Exception as exc:
                failed.append({'name': folder, 'modality': '信息', 'reason': f'JSON 解析失败: {exc}'})
                continue
            if not isinstance(info, dict):
                failed.append({'name': folder, 'modality': '信息', 'reason': '信息.json 必须是对象'})
                continue
            name = str(info.get('name') or folder).strip()
            if not name:
                failed.append({'name': folder, 'modality': '姓名', 'reason': '姓名为空'})
                continue
            raw_devices = info.get('device_ids') or 'admin'
            if isinstance(raw_devices, str):
                devices = [d.strip() for d in raw_devices.replace('|', ',').split(',') if d.strip()]
            else:
                devices = [str(d).strip() for d in raw_devices if str(d).strip()]
            if not devices or 'admin' in devices:
                devices = ['admin']
            devices = list(dict.fromkeys(_canonical_device(d) for d in devices))
            raw_groups = info.get('groups') or []
            if isinstance(raw_groups, str):
                groups = [g.strip() for g in raw_groups.replace('|', ',').split(',') if g.strip()]
            else:
                groups = [str(g).strip() for g in raw_groups if str(g).strip()]
            list_type = str(info.get('list_type') or 'white').strip().lower()
            if list_type in ('白名单', 'white'):
                list_type = 'white'
            elif list_type in ('黑名单', 'black'):
                list_type = 'black'
            else:
                list_type = 'white'
            is_admin = bool(info.get('is_admin'))
            raw_admin_modalities = info.get('admin_modalities') or []
            if isinstance(raw_admin_modalities, str):
                raw_admin_modalities = [m.strip() for m in raw_admin_modalities.replace('|', ',').split(',') if m.strip()]
            admin_modalities = [m for m in raw_admin_modalities if m in DEFAULT_ADMIN_MODALITIES]
            if is_admin and (not is_super or list_type == 'black'):
                failed.append({'name': name, 'modality': '管理员', 'reason': '黑名单或当前账号无权设置管理员'})
                is_admin = False
                admin_modalities = []
            info_template = {}
            legacy = info.get('info_template')
            if isinstance(legacy, dict):
                info_template.update(_normalize_info_template(legacy, _business_templates()))
            templates_raw = info.get('templates')
            if isinstance(templates_raw, dict):
                info_template.update(_normalize_info_template(templates_raw, _business_templates()))
            # 启用哪个业务模板，就自动补上对应分组，避免“模板有了但分组没勾”
            if info_template.get('company', {}).get('enabled') and 'attendance' not in groups:
                groups.append('attendance')
            if info_template.get('community', {}).get('enabled') and 'access' not in groups:
                groups.append('access')
            groups_str = ','.join(dict.fromkeys(groups)) if groups else 'all'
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
