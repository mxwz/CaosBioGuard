"""多模态管理：特征管理 / 特征比对 / 模态可用性。

复用 biometrics 下的模板库、引擎注册器与硬件探测；人脸仍与既有
``db_manager`` 双向兼容（新注册的人脸会镜像进人脸库，旧人脸也能在特征列表里看到）。
"""
from __future__ import annotations

import json
import logging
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
from biometrics.engines.signature import canonical_input_type
from biometrics.fingerprint_slots import (
    DEFAULT_FINGER_SLOT,
    FINGER_SLOT_LABELS,
    finger_backend,
    finger_slot_label,
    normalize_finger_slot,
)
from biometrics.signature_workflow import (
    sample_from_signature_dict,
    signature_calibration_settings,
    validate_and_build_signature_bundle,
)
from web_admin.admin_roles import (DEFAULT_ADMIN_MODALITIES, get_role, load_roles,
                                   normalize_login_modalities, remove_role, set_role)
from web_admin import admin_security, identity

try:
    from pypinyin import Style, lazy_pinyin
except Exception:  # 拼音库缺失时搜索自动退回中文子串
    Style = None
    lazy_pinyin = None

logger = logging.getLogger(__name__)

FACE_MODALITIES = {'face'}

# ZIP 导入解压上限（防止小压缩包膨胀为数 GB 数据撑爆内存/CPU）
IMPORT_ZIP_MAX_JSON_BYTES = 256 * 1024
IMPORT_ZIP_MAX_IMAGE_BYTES = 20 * 1024 * 1024
IMPORT_ZIP_MAX_MEDIA_BYTES = 60 * 1024 * 1024
IMPORT_ZIP_MAX_TOTAL_BYTES = 1024 * 1024 * 1024
IMPORT_ZIP_MAX_FOLDERS = 1000


def _read_zip_capped(zf: zipfile.ZipFile, path: str, max_bytes: int) -> bytes:
    """分块流式解压并按真实读出的字节数截停（不信任 zip 头自报的 file_size）。"""
    out = bytearray()
    with zf.open(path, 'r') as fh:
        while True:
            chunk = fh.read(min(1024 * 1024, int(max_bytes) + 1))
            if not chunk:
                break
            out.extend(chunk)
            if len(out) > int(max_bytes):
                raise ValueError(f'文件解压后超过大小上限（{int(max_bytes) // 1024} KB）')
    return bytes(out)

# 产品支持的 9 种模态；即使当前这台机器某个引擎没装起来，也要在下拉框里
# 显示出来并标注“暂不可用”，不能因为注册器只成功构造了 4 个引擎就少显示。
CANONICAL_MODALITIES = [
    ('face', '人脸', '正脸照片，1:1 / 1:N 识别'),
    ('voiceprint', '声纹口令', '朗读动态数字口令，仅限声纹口令核验（不支持自由朗读登录）'),
    ('fingerprint', '指纹', '指纹采集器导出图'),
    ('palmprint', '掌纹', '掌纹/掌静脉采集图'),
    ('vein', '指静脉', '近红外指静脉图'),
    ('iris', '虹膜', '虹膜特写，需 IR 摄像头'),
    ('retina', '视网膜', '眼底相机图'),
    ('gait', '步态', '正面行走 3-5 秒视频'),
    ('signature', '签名', '米字格直接手写（鼠标/触摸屏/触控板），数位笔可选'),
]
_MODALITY_LABELS = {name: label for name, label, _ in CANONICAL_MODALITIES}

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
    'company': {'label': '公司考勤信息', 'group': 'attendance', 'group_label': '考勤', 'builtin': True},
    'community': {'label': '社区门禁信息', 'group': 'access', 'group_label': '门禁', 'builtin': True},
}

# 业务模板自定义：每个业务分组保留一套内置模板（只读）+ 一套自定义模板。
# 自定义模板保存在 web_admin/data/business_templates.json，不写 cloud.ini，
# 避免把字段定义和站点配置混在一起，也方便单独备份。
BUSINESS_GROUP_BASE = {'attendance': 'company', 'access': 'community'}
BUSINESS_BASE_GROUP = {'company': 'attendance', 'community': 'access'}
BUSINESS_CUSTOM_SUFFIX = '_custom'
BUSINESS_FIELD_TYPES = {
    'text', 'textarea', 'number', 'tel', 'email', 'url', 'date', 'datetime',
    'enum', 'multiselect', 'checkbox', 'id_card',
}
BUSINESS_OPTION_TYPES = {'enum', 'multiselect'}


def _business_template_store_path() -> Path:
    return Path(__file__).resolve().parent / 'data' / 'business_templates.json'


def _clean_template_fields(raw_fields: Any) -> List[dict]:
    """校验并清洗自定义模板字段；非法字段直接报错，避免写入半成品。"""
    if not isinstance(raw_fields, list):
        raise ValueError('字段列表必须是数组')
    if len(raw_fields) > 60:
        raise ValueError('单个模板最多 60 个字段')
    out: List[dict] = []
    seen = set()
    for index, raw in enumerate(raw_fields, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f'第 {index} 个字段不是对象')
        name = str(raw.get('name') or '').strip()
        if not name:
            raise ValueError(f'第 {index} 个字段缺少字段名')
        if (not name or any(not (ch.isascii() and (ch.isalnum() or ch == '_')) for ch in name)
                or name[0].isdigit()):
            raise ValueError(f'字段名「{name}」只能用英文、数字、下划线，且不能以数字开头')
        if name in seen:
            raise ValueError(f'字段名「{name}」重复')
        seen.add(name)
        label = str(raw.get('label') or '').strip()
        if not label:
            raise ValueError(f'字段「{name}」缺少显示名称')
        if len(label) > 40:
            raise ValueError(f'字段「{name}」的显示名称不能超过 40 字')
        ftype = str(raw.get('type') or 'text').strip().lower()
        if ftype not in BUSINESS_FIELD_TYPES:
            raise ValueError(f'字段「{name}」类型不支持：{ftype}')
        options = raw.get('options') or []
        if isinstance(options, str):
            options = [line.strip() for line in options.splitlines() if line.strip()]
        if ftype in BUSINESS_OPTION_TYPES:
            options = [str(x).strip() for x in options if str(x).strip()]
            options = list(dict.fromkeys(options))
            if not options:
                raise ValueError(f'字段「{name}」是单选/多选，至少需要一个选项')
            if len(options) > 100:
                raise ValueError(f'字段「{name}」选项不能超过 100 个')
        else:
            options = []
        item = {
            'name': name,
            'label': label,
            'type': ftype,
            'required': bool(raw.get('required')),
            'placeholder': str(raw.get('placeholder') or '').strip()[:100],
            'help': str(raw.get('help') or '').strip()[:200],
        }
        if options:
            item['options'] = options
        out.append(item)
    if not any(f['name'] == 'name' for f in out):
        out.insert(0, {'name': 'name', 'label': '姓名', 'type': 'text',
                       'required': True, 'placeholder': '', 'help': ''})
    # name 固定放第一行，其它字段保持用户顺序
    out.sort(key=lambda f: 0 if f['name'] == 'name' else 1)
    return out


def load_custom_business_templates() -> Dict[str, dict]:
    path = _business_template_store_path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}
    templates = payload.get('templates') if isinstance(payload, dict) else None
    if not isinstance(templates, dict):
        return {}
    out = {}
    for base in BUSINESS_BASE_GROUP:
        item = templates.get(base)
        if not isinstance(item, dict):
            continue
        try:
            fields = _clean_template_fields(item.get('fields') or [])
        except Exception:
            continue
        out[base] = {
            'label': str(item.get('label') or '').strip()[:40] or
                     ('公司考勤（自定义）' if base == 'company' else '社区门禁（自定义）'),
            'fields': fields,
        }
    return out


def save_custom_business_template(group: str, label: str, fields: Any) -> dict:
    base = BUSINESS_GROUP_BASE.get(group, group)
    if base not in BUSINESS_BASE_GROUP:
        raise ValueError('业务分组只能是 attendance 或 access')
    clean_fields = _clean_template_fields(fields)
    custom = load_custom_business_templates()
    custom[base] = {
        'label': str(label or '').strip()[:40] or
                 ('公司考勤（自定义）' if base == 'company' else '社区门禁（自定义）'),
        'fields': clean_fields,
    }
    path = _business_template_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps({'version': 1, 'templates': custom},
                              ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)
    return custom[base]


def delete_custom_business_template(group: str) -> None:
    base = BUSINESS_GROUP_BASE.get(group, group)
    custom = load_custom_business_templates()
    custom.pop(base, None)
    path = _business_template_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps({'version': 1, 'templates': custom},
                              ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def business_template_defs() -> Dict[str, List[dict]]:
    defs = {key: [dict(f) for f in fields]
            for key, fields in DEFAULT_BUSINESS_TEMPLATES.items()}
    for base, item in load_custom_business_templates().items():
        defs[f'{base}{BUSINESS_CUSTOM_SUFFIX}'] = [dict(f) for f in item['fields']]
    return defs


def business_template_meta() -> Dict[str, dict]:
    meta = {key: dict(value) for key, value in TEMPLATE_META.items()}
    for base, item in load_custom_business_templates().items():
        group = BUSINESS_BASE_GROUP[base]
        meta[f'{base}{BUSINESS_CUSTOM_SUFFIX}'] = {
            'label': item['label'],
            'group': group,
            'group_label': '考勤' if group == 'attendance' else '门禁',
            'builtin': False,
        }
    return meta


def _import_log_path() -> Path:
    return Path(__file__).resolve().parent / 'data' / 'import_logs.json'


def load_import_logs(limit: int = 50) -> List[dict]:
    path = _import_log_path()
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return []
    logs = payload.get('logs') if isinstance(payload, dict) else payload
    if not isinstance(logs, list):
        return []
    return logs[:max(1, int(limit))]


def append_import_log(record: dict) -> None:
    logs = load_import_logs(limit=49)
    logs.insert(0, record)
    path = _import_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps({'version': 1, 'logs': logs[:50]},
                              ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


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


def _required_template_errors(normalized: Dict[str, dict],
                              defs: Dict[str, List[dict]], subject: str = '') -> List[str]:
    """检查自定义模板里的必填字段；姓名字段用主体姓名兜底。"""
    errors: List[str] = []
    for key, data in (normalized or {}).items():
        fields = defs.get(key) or []
        if not fields:
            continue
        values = {k: v for k, v in (data or {}).items() if k != 'enabled'}
        for field in fields:
            if not field.get('required'):
                continue
            name = field.get('name')
            value = subject if name == 'name' else values.get(name)
            if value in (None, '', [], {}):
                errors.append(f'{field.get("label") or name}必填')
    return errors


def _info_sections(raw: Any, defs: Dict[str, List[dict]], groups: str = 'all',
                   subject: str = '', metas: Optional[Dict[str, dict]] = None) -> List[dict]:
    """把模板值渲染成详情弹窗可直接展示的分组字段。

    每个业务分组只展示一套模板：优先展示该人员实际填写的那套，
    没填写时回落到内置模板；不再把同分组的默认模板和自定义模板并排重复。
    """
    normalized = _normalize_info_template(raw, defs)
    meta_map = metas or business_template_meta()
    wanted_groups = {'all'} if not groups or groups == 'all' else set(groups.split(','))

    chosen: List[str] = []
    group_order = ['attendance', 'access']
    for group in group_order:
        if wanted_groups != {'all'} and group not in wanted_groups:
            continue
        keys = [key for key in normalized
                if (meta_map.get(key) or {}).get('group') == group]
        # 自定义模板优先于内置模板，避免旧数据里两套都写时重复展示
        keys.sort(key=lambda key: 1 if (meta_map.get(key) or {}).get('builtin') else 0)
        if keys:
            chosen.append(keys[0])
        else:
            default_key = next((key for key, meta in meta_map.items()
                                if meta.get('group') == group and meta.get('builtin')), None)
            if default_key:
                chosen.append(default_key)
    # 未归组的自定义模板 / 旧格式 other 字段仍然展示
    for key in normalized:
        if key not in chosen and key not in meta_map:
            chosen.append(key)

    sections = []
    for key in chosen:
        fields = defs.get(key) or []
        meta = meta_map.get(key, {'label': key, 'group': '', 'group_label': ''})
        data = normalized.get(key) or {}
        values = {k: v for k, v in data.items() if k != 'enabled'}
        if not fields and values:
            # 自定义模板被删除后，旧数据仍要能显示，而不是变成空白“other”
            fields = [{'name': k, 'label': k, 'type': 'text'}
                      for k in values if k != 'enabled']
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
            'label': meta.get('label') or key,
            'group': meta.get('group') or '',
            'group_label': meta.get('group_label') or '',
            'builtin': bool(meta.get('builtin')),
            'status': '已填写' if values else '未填写',
            'fields': rendered,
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
    need_live = bool(modality == 'signature' and sample.kind == 'strokes')
    if modality == 'signature' and sample.kind != 'strokes':
        from biometrics.types import MatchResult
        return MatchResult('signature', 0.0, float(threshold or 0.6), False,
                           details={'reason': '后台签名登录须现场手写动态笔迹，不支持静态签名图片'})
    if modality == 'voiceprint' and threshold is None:
        try:
            from biometrics.mfa import voice_settings
            threshold = float(voice_settings(config_manager)['voice_threshold'])
        except Exception:
            threshold = None
    return service.match_one(modality, sample, device_id=None, threshold=threshold,
                             require_liveness=need_live, for_device='WEB')


def verify_signature_login(config_manager, base_dir: str, strokes_raw=None, image_data=None,
                           input_type=None, t_unit: str = 's',
                           threshold: Optional[float] = None,
                           canvas_w: float = 1000, canvas_h: float = 400):
    """后台登录签名核验入口：仅接受现场动态手写笔迹 strokes（防重放，纯静态 PNG 图片提交一律拒绝）。"""
    from biometrics.types import MatchResult

    settings = signature_calibration_settings(config_manager)
    th = float(threshold) if threshold is not None else float(settings['threshold'])
    strokes_list = None
    if strokes_raw not in (None, ''):
        try:
            strokes_list = json.loads(strokes_raw) if isinstance(strokes_raw, str) else strokes_raw
        except Exception:
            return MatchResult('signature', 0.0, th, False, details={'reason': '签名轨迹数据格式错误'})
        if not isinstance(strokes_list, list):
            return MatchResult('signature', 0.0, th, False, details={'reason': '签名轨迹格式错误'})
    if not strokes_list:
        return MatchResult('signature', 0.0, th, False,
                           details={'reason': '后台签名登录须现场手写动态笔迹，不支持静态签名图片'})

    detected_input = canonical_input_type(input_type)
    if not detected_input and isinstance(strokes_list, list) and strokes_list:
        first = strokes_list[0]
        if isinstance(first, dict):
            detected_input = canonical_input_type(first.get('input_type') or first.get('pointerType'))
    if not detected_input:
        detected_input = 'default' if not strokes_list else 'mouse'

    payload = {
        'strokes': strokes_list or [],
        'image_base64': image_data if image_data else None,
        'input_type': detected_input,
        't_unit': t_unit or 's',
        'canvas_w': canvas_w,
        'canvas_h': canvas_h,
    }
    try:
        sample = sample_from_signature_dict(payload)
    except ValueError as exc:
        return MatchResult('signature', 0.0, th, False, details={'reason': str(exc)})
    return match_login_modality(config_manager, base_dir, 'signature', sample, threshold=th)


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

    def _fctx():
        from web_admin.feature_ops import FeatureContext
        return FeatureContext(str(base), config_manager, store=store, captures=captures,
                              canonical_fn=_canonical_device, ip=str(request.remote_addr or ''))

    def _run_write(action: str, payload: dict):
        from web_admin import feature_ops
        ctx = _fctx()
        actor = str(session.get('user') or '').strip()
        code, res = feature_ops.run_action(ctx, action, payload, actor, proxy_if_edge=True)
        return jsonify(res), int(code)

    def _ensure_cloud_reachable_for_local_write():
        """边缘代理模式下，录入等本地直接写库的动作必须先确认云端在线可达（离线拒绝写、本地零写入），
        写入后立即推 outbox 并拉取云端最新状态完成收敛。"""
        from web_admin import feature_sync
        if not feature_sync.should_proxy_write(_db(), config_manager):
            return None
        ok_p, st_p, d_p = feature_sync.pull_bio_changes_once(
            store, str(base), config_manager, capture_repo=captures, db_manager_obj=_db()), None, None
        if not ok_p.get('ok'):
            return jsonify({'ok': False, 'message': f"未连接云端权威节点，离线禁止修改（本地未写入）：{ok_p.get('message') or ''}"}), 503
        return None

    def _db():
        try:
            from web_admin.feature_ops import _active_web_app_module
            return getattr(_active_web_app_module(), 'db_manager', None)
        except Exception:
            from web_admin import app as app_module
            return app_module.db_manager

    def _business_templates() -> Dict[str, List[dict]]:
        """内置模板 + 设置页保存的自定义模板。"""
        return business_template_defs()

    def _business_enums() -> Dict[str, List[str]]:
        try:
            enums = config_manager.get_enums() or {}
        except Exception:
            enums = {}
        return {**DEFAULT_BUSINESS_ENUMS, **enums}

    def _template_payload() -> List[dict]:
        enums = _business_enums()
        metas = business_template_meta()
        out = []
        for key, fields in _business_templates().items():
            meta = metas.get(key, {'label': key, 'group': '', 'group_label': ''})
            payload_fields = []
            for field in fields:
                item = {**field}
                if item.get('type') in BUSINESS_OPTION_TYPES and not item.get('options'):
                    item['options'] = enums.get(field.get('name'), [])
                payload_fields.append(item)
            out.append({
                'key': key,
                'label': meta['label'],
                'group': meta.get('group') or '',
                'group_label': meta.get('group_label') or '',
                'builtin': bool(meta.get('builtin')),
                'fields': payload_fields,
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

    def _modality_options() -> List[dict]:
        spec_map = {item.get('name'): item for item in _specs()}
        out = []
        for name, label, description in CANONICAL_MODALITIES:
            spec = spec_map.get(name) or {}
            out.append({
                'name': name,
                'label': spec.get('label') or label,
                'description': spec.get('description') or description,
                'available': bool(spec.get('available')),
                'unavailable_reason': spec.get('unavailable_reason') or '当前设备未安装该模态引擎',
            })
        return out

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
        try:
            extra = set((db.database or {}).keys()) | set((load_roles(str(base)) or {}).keys())
            mig = identity.migrate_identity(store, extra_subjects=extra)
            # 首次迁移或补齐历史人员身份字段时，补偿写 outbox 并推送云端，避免云端副本缺注册编号/模式
            if mig and (mig.get('subjects') or mig.get('mode')):
                from web_admin import feature_sync
                items = []
                with store._lock, store._conn() as _mc:
                    for _s in (mig.get('subjects') or []):
                        _r = _mc.execute(
                            'SELECT groups, list_type FROM bio_subject_meta WHERE subject=?', (_s,)).fetchone()
                        _groups = str(_r[0] or 'all') if _r else 'all'
                        _lt = str(_r[1] or 'white') if _r else 'white'
                        _payload = {'subject': _s, 'groups': _groups, 'list_type': _lt,
                                    **identity.subject_meta_fields_conn(_mc, _s)}
                        items.append(feature_sync.make_item(
                            f'subj_meta:{_s}', 'subject_meta', 'set', _s, _payload))
                    if mig.get('mode'):
                        _mode = _mc.execute(
                            'SELECT login_mode FROM bio_subject_meta WHERE subject=?',
                            (identity.MODE_SUBJECT,)).fetchone()
                        items.append(feature_sync.make_item(
                            f'subj_meta:{identity.MODE_SUBJECT}', 'subject_meta', 'set',
                            identity.MODE_SUBJECT,
                            {'subject': identity.MODE_SUBJECT, 'groups': 'all', 'list_type': 'white',
                             'login_mode': str((_mode[0] if _mode else '') or 'reg_no')}))
                if items:
                    feature_sync.record_items(store, items)
                    try:
                        feature_sync.push_bio_outbox_once(store, str(base), config_manager)
                    except Exception:
                        pass
        except Exception as _ide:
            logger.warning('身份注册表检查失败: %s', _ide)
        template_defs = _business_templates()
        template_metas = business_template_meta()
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

            # 角色以独立角色文件为准；旧数据从人脸 metadata 兜底；无脸主体分组/名单类型也从 bio_subject_meta 读取
            subj_meta_groups = ''
            subj_meta_lt = ''
            try:
                with store._lock, store._conn() as _c:
                    _r = _c.execute('SELECT groups, list_type FROM bio_subject_meta WHERE subject=?', (name,)).fetchone()
                    if _r:
                        subj_meta_groups = str(_r[0] or '').strip()
                        subj_meta_lt = str(_r[1] or '').strip().lower()
            except Exception:
                pass
            if subj_meta_groups and subj_meta_groups != 'all':
                for _g in subj_meta_groups.split(','):
                    if _g.strip():
                        groups.add(_g.strip())
            if subj_meta_lt == 'black':
                list_type = 'black'

            role = get_role(str(base), name)
            if role:
                is_admin = True
                raw_lm = role.get('login_modalities')
                admin_modalities = normalize_login_modalities(raw_lm if raw_lm is not None else ['face'])
                if not faces:
                    raw_role_groups = str(role.get('groups') or '').strip()
                    if raw_role_groups and raw_role_groups != 'all':
                        groups.update(g.strip() for g in raw_role_groups.split(',') if g.strip())
                    list_type = str(role.get('list_type') or list_type or subj_meta_lt or 'white')
                    if role.get('info_template'):
                        metadata = {**metadata, 'info_template': role['info_template']}
            else:
                is_admin = bool(metadata.get('is_admin'))
                admin_modalities = metadata.get('admin_modalities') or (['face'] if is_admin else [])
            admin_modalities = list(normalize_login_modalities(admin_modalities))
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
            # 是否允许在列表中勾选进批量操作（本人允许勾选修本人模态；整人删按钮会按权限再拦截）
            is_actor_admin = current_user == 'admin'
            if not is_actor_admin:
                try:
                    is_actor_admin = get_role(str(base), current_user) is not None
                except Exception:
                    is_actor_admin = False
            can_select = bool(current_user == 'admin' or name == current_user
                              or (is_actor_admin and not is_admin and name != 'admin'))
            nfc_cards_count = 0
            try:
                from biometrics.nfc import list_nfc_cards
                nfc_cards_count = len(list_nfc_cards(store, name))
            except Exception:
                pass
            group_text = ','.join(sorted(groups)) if groups else 'all'
            info_raw = metadata.get('info_template') or {}
            try:
                if name == 'admin':
                    person = {'subject': 'admin', 'display_name': 'admin', 'reg_no': '', 'login_account': ''}
                else:
                    person = identity.get_person(store, name)
            except Exception:
                person = {'subject': name, 'display_name': name, 'reg_no': '', 'login_account': ''}
            display_name = str(person.get('display_name') or name)
            pinyin_full, pinyin_initials = _pinyin_hints(display_name)
            out.append({
                'subject': name,
                'name': display_name,
                'display_name': display_name,
                'reg_no': str(person.get('reg_no') or ''),
                'login_account': str(person.get('login_account') or ''),
                'modalities': sorted(item['modalities'], key=lambda x: x['modality']),
                'modality_keys': modalities,
                'devices': sorted(d for d in item['devices'] if d),
                'groups': group_text,
                'list_type': list_type,
                'is_admin': is_admin,
                'is_super': is_super,
                'admin_modalities': admin_modalities,
                'can_manage': can_manage,
                'can_select': can_select,
                'nfc_count': nfc_cards_count,
                'has_password': bool(admin_security.has_password(str(base), name, config_manager)) if is_admin else False,
                'metadata': metadata,
                'info_template': info_raw,
                'info_sections': _info_sections(info_raw, template_defs, group_text, str(name),
                                                 metas=template_metas),
                'pinyin': pinyin_full,
                'pinyin_initials': pinyin_initials,
                'face_device_id': face_device,
                'face_image_device': face_image_device,
                'has_image': bool(face_image_device),
            })
        return sorted(out, key=lambda x: (x.get('display_name') or x['subject'], x.get('reg_no') or x['subject']))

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
                               modality_options=_modality_options(),
                               all_devices=all_devices,
                               business_templates=_template_payload(),
                               current_user=current_user,
                               identity_mode=identity.get_login_mode(store),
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

    @bp.get('/api/features/identity')
    def api_identity_get():
        guard = _login_required()
        if guard:
            return guard
        try:
            identity.migrate_identity(
                store,
                extra_subjects=set((_db().database or {}).keys()) | set((load_roles(str(base)) or {}).keys()))
            mode = identity.get_login_mode(store)
        except Exception as exc:
            return jsonify({'ok': False, 'message': f'身份配置读取失败：{exc}'}), 500
        return jsonify({'ok': True, 'login_mode': mode, 'people': identity.list_people(store)})

    @bp.post('/api/features/identity/mode')
    def api_identity_set_mode():
        guard = _login_required()
        if guard:
            return guard
        if str(session.get('user') or '') != 'admin':
            return jsonify({'ok': False, 'message': '只有内置超级管理员 admin 可以切换全局登录模式'}), 403
        body = request.get_json(silent=True) or request.form or {}
        try:
            mode = identity.set_login_mode(store, str(body.get('login_mode') or body.get('mode') or ''))
            from web_admin import feature_sync
            item = feature_sync.make_item(
                f'subj_meta:{identity.MODE_SUBJECT}', 'subject_meta', 'set', identity.MODE_SUBJECT,
                identity.mode_meta_fields(store))
            feature_sync.record_items(store, [item])
            try:
                feature_sync.push_bio_outbox_once(store, str(base), config_manager)
            except Exception:
                pass
        except identity.IdentityError as exc:
            return jsonify({'ok': False, 'message': str(exc)}), 400
        except Exception as exc:
            return jsonify({'ok': False, 'message': f'切换失败：{exc}'}), 500
        return jsonify({'ok': True, 'login_mode': mode,
                        'message': '已切换为注册编号登录' if mode == identity.MODE_REG_NO else '已切换为随机登录账号登录'})

    @bp.post('/api/features/identity/account')
    def api_identity_set_account():
        guard = _login_required()
        if guard:
            return guard
        if str(session.get('user') or '') != 'admin':
            return jsonify({'ok': False, 'message': '只有内置超级管理员 admin 可以修改登录账号'}), 403
        body = request.get_json(silent=True) or request.form or {}
        subject = str(body.get('subject') or '').strip()
        account = str(body.get('login_account') or '').strip()
        if not subject:
            return jsonify({'ok': False, 'message': '缺少人员标识'}), 400
        try:
            identity.migrate_identity(
                store,
                extra_subjects=set((_db().database or {}).keys()) | set((load_roles(str(base)) or {}).keys()))
            ref = identity.resolve_ref(store, subject, allow_name=True)
            if not ref or ref == 'admin':
                return jsonify({'ok': False, 'message': '人员不存在或不可修改'}), 404
            person = identity.update_login_account(store, ref, account)
            from web_admin import feature_sync
            with store._lock, store._conn() as conn:
                r = conn.execute('SELECT groups, list_type FROM bio_subject_meta WHERE subject=?', (ref,)).fetchone()
                groups_v = str((r['groups'] if r else None) or 'all')
                lt_v = str((r['list_type'] if r else None) or 'white')
            payload = {'subject': ref, 'groups': groups_v, 'list_type': lt_v,
                       **identity.subject_meta_fields(store, ref)}
            item = feature_sync.make_item(f'subj_meta:{ref}', 'subject_meta', 'set', ref, payload)
            feature_sync.record_items(store, [item])
            try:
                feature_sync.push_bio_outbox_once(store, str(base), config_manager)
            except Exception:
                pass
            _db().add_admin_log(str(session.get('user') or ''), 'identity_account_set', 'features',
                                 f'{ref} 登录账号已由超管改为 {person["login_account"]}', 'high')
        except identity.IdentityError as exc:
            return jsonify({'ok': False, 'message': str(exc)}), 400
        except Exception as exc:
            return jsonify({'ok': False, 'message': f'修改失败：{exc}'}), 500
        return jsonify({'ok': True, 'person': person, 'message': '登录账号已修改并加入云边同步'})

    @bp.post('/api/features/enroll')
    def api_enroll():
        guard = _login_required()
        if guard:
            return guard
        raw_name = str(request.form.get('name') or '').strip()
        raw_modalities = request.form.get('modalities') or '[]'
        try:
            modalities = [str(m).strip() for m in json.loads(raw_modalities) if str(m).strip()]
        except Exception:
            return jsonify({'ok': False, 'message': '模态列表格式错误'}), 400
        if not raw_name:
            return jsonify({'ok': False, 'message': '姓名不能为空'}), 400
        if not modalities:
            return jsonify({'ok': False, 'message': '至少选择一个模态'}), 400
        # 指纹手指槽位：显式指定左右手 + 手指，缺省为右手拇指；非法值直接 400，避免错存槽位
        finger_slot = ''
        if 'fingerprint' in modalities:
            try:
                finger_slot = normalize_finger_slot(request.form.get('finger_slot'), default=DEFAULT_FINGER_SLOT)
            except ValueError as exc:
                return jsonify({'ok': False, 'message': str(exc)}), 400
        # 唯一身份：姓名可重名，内部键一律解析/创建为注册编号（历史人员保持原键）
        name = raw_name
        created_subject = ''
        if raw_name != 'admin':
            try:
                identity.migrate_identity(
                    store,
                    extra_subjects=set((_db().database or {}).keys()) | set((load_roles(str(base)) or {}).keys()))
                subject_in = str(request.form.get('subject') or request.form.get('subject_id') or '').strip()
                create_new = str(request.form.get('create_new') or '').lower() in ('1', 'true', 'on', 'yes')
                if subject_in:
                    resolved = identity.resolve_ref(store, subject_in, allow_name=True)
                    if not resolved:
                        return jsonify({'ok': False, 'message': '未找到指定的人员标识'}), 404
                    name = resolved
                elif create_new:
                    name = identity.create_person(store, raw_name)['subject']
                    created_subject = name
                else:
                    resolved = identity.resolve_ref(store, raw_name, allow_name=True)
                    if resolved:
                        name = resolved
                    else:
                        name = identity.create_person(store, raw_name)['subject']
                        created_subject = name
            except identity.AmbiguousIdentityError as exc:
                return jsonify({
                    'ok': False, 'code': 'ambiguous_name', 'message': str(exc),
                    'candidates': exc.candidates,
                }), 409
            except identity.IdentityError as exc:
                return jsonify({'ok': False, 'message': str(exc)}), 400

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
        admin_modalities = list(normalize_login_modalities(_parse_json_field('admin_modalities', [])))
        info_template = _parse_json_field('info_template', {})
        if not isinstance(info_template, dict):
            info_template = {}
        info_template = _normalize_info_template(info_template, _business_templates())
        required_errors = _required_template_errors(info_template, _business_templates(), name)
        if required_errors:
            return jsonify({'ok': False, 'message': '信息模板必填项未填写：' + '、'.join(required_errors)}), 400
        overwrite = str(request.form.get('overwrite') or '').lower() in ('1', 'true', 'on', 'yes')
        current_user = str(session.get('user') or '')
        is_super = current_user == 'admin'
        target_is_admin = _is_admin_name(name)
        # 本人维护本人的生物特征属于个人信息维护而非越权（可增改本人、不可改同级/超管他人、不可删自己）
        is_self_edit = bool(current_user) and name == current_user
        if list_type == 'black' and is_admin and not (is_self_edit and not is_super):
            return jsonify({'ok': False, 'message': '黑名单人员不能设为云端管理员'}), 400
        if is_admin and not is_super and not is_self_edit:
            return jsonify({'ok': False, 'message': '只有超级管理员 admin 可以设置管理员'}), 403
        if target_is_admin and not is_super and not is_self_edit:
            return jsonify({
                'ok': False,
                'message': '普通管理员可维护本人的生物特征；修改其他同级管理员或超级管理员需由超级管理员 admin 操作'
            }), 403
        if name == 'admin' and not is_super:
            return jsonify({'ok': False, 'message': '不能修改超级管理员'}), 403
        if is_self_edit and not is_super:
            # 锁定安全相关字段：只给自己增加/更新特征，不能借表单篡改管理员身份、登录钥匙范围、门禁分组或黑名单
            existing_role = get_role(str(base), name) or {}
            prev_meta: dict = {}
            try:
                rows = (_db().database or {}).get(name) or []
                if rows and isinstance(rows[0], dict):
                    prev_meta = rows[0]
            except Exception:
                prev_meta = {}
            admin_modalities = [
                m for m in (existing_role.get('login_modalities') or []) if m in DEFAULT_ADMIN_MODALITIES
            ]
            groups_str = str(existing_role.get('groups') or prev_meta.get('groups') or 'all')
            if not groups_str or groups_str in ('[]', 'null', 'None'):
                groups_str = 'all'
            list_type = 'white'
            is_admin = True

        # 黑名单本身就是“禁止后台登录”，必须同时撤掉旧角色、清空密码与撤销所有会话
        if list_type == 'black' and not (is_self_edit and not is_super):
            try:
                remove_role(str(base), name)
                admin_security.clear_password(str(base), name, bump=False)
                admin_security.mark_revoked(str(base), name, reason='blacklist')
            except Exception:
                pass

        # 不同模态彼此独立：已有「人脸」不冲突于新增「签名」，纯新增其他模态直接放行不告警。
        # 只有本次勾选的模态中，确有该姓名已录入过的同名模态、存在覆盖旧模板风险时才需要确认。
        # 指纹进一步按「手指槽位」判断：同一人新增另一根手指互不覆盖，只有同一根手指已录入才提示覆盖。
        existing_modalities = _existing_modalities(name)
        conflict_modalities: List[str] = []
        conflict_labels: List[str] = []
        for m in modalities:
            if m == 'fingerprint':
                try:
                    existing_fp_slots = {str(x.get('slot') or '') for x in store.finger_slots(name)}
                except Exception:
                    existing_fp_slots = set()
                if finger_slot and finger_slot in existing_fp_slots:
                    conflict_modalities.append('fingerprint')
                    conflict_labels.append(f'指纹（{finger_slot_label(finger_slot)}）')
            elif m in existing_modalities:
                conflict_modalities.append(m)
                conflict_labels.append(_MODALITY_LABELS.get(m, m))
        if conflict_modalities and not overwrite:
            conflict_label = '、'.join(conflict_labels)
            return jsonify({
                'ok': False, 'code': 'exists', 'exists': True,
                'conflict_modalities': conflict_modalities,
                'finger_slot': finger_slot or None,
                'message': (f'{name} 已录入过「{conflict_label}」，继续将覆盖这部分同名模态的旧记录；'
                            f'其他未选中的模态特征不受影响。确定继续吗？')
            }), 409

        available = set(normalize_login_modalities(list(set(modalities) | set(existing_modalities))))
        if is_admin:
            if is_self_edit and not is_super:
                # 本人维护时只把原登录钥匙透传给 metadata 供样本记录参考，绝不做可用性替换或重写角色
                if not admin_modalities:
                    admin_modalities = [m for m in DEFAULT_ADMIN_MODALITIES if m in available]
            if not admin_modalities:
                admin_modalities = [m for m in DEFAULT_ADMIN_MODALITIES if m in available]
            unavailable = [m for m in admin_modalities if m not in available]
            if unavailable and not (is_self_edit and not is_super):
                return jsonify({
                    'ok': False,
                    'message': '登录钥匙未注册：' + '、'.join(unavailable) + '，请先录入对应特征'
                }), 400
            if not admin_modalities:
                return jsonify({'ok': False, 'message': '至少选择一种可用于后台登录的特征'}), 400

        # 签名分通道校准 bundle 先在任何覆盖/删库动作前完整校验，失败直接 400，旧模板原样保留
        signature_bundle_samples = None
        if 'signature' in modalities:
            raw_bundle = request.form.get('signature_bundle')
            f_sig = request.files.get('file_signature')
            if not raw_bundle and f_sig is not None and (f_sig.filename or '').lower().endswith('.json'):
                f_sig.seek(0)
                raw_bundle = f_sig.read().decode('utf-8', 'ignore')
                f_sig.seek(0)
            if raw_bundle:
                try:
                    signature_bundle_samples, _ = validate_and_build_signature_bundle(
                        raw_bundle, config_manager)
                except ValueError as exc:
                    return jsonify({'ok': False, 'message': f'签名校准数据未通过：{exc}'}), 400

        # 边缘代理模式：离线禁止录入/覆盖修改（本地零写入），在线录入完成后立刻同步到云端
        reach_guard = _ensure_cloud_reachable_for_local_write()
        if reach_guard is not None:
            if created_subject:
                try:
                    with store._lock, store._conn() as conn:
                        conn.execute('DELETE FROM bio_subject_meta WHERE subject=?', (created_subject,))
                except Exception:
                    pass
            return reach_guard

        # 覆盖只替换本次选中的同名冲突模态，不会把此人的其他模态一起删掉。
        # 签名不预先删除：service.enroll 成功后原子覆盖，失败时保留旧签名基准。
        # 指纹也不预先删除：多手指模板按 backend=model:<slot> 分行存放，只由 service.enroll
        # 按当前槽位 upsert 覆盖，绝不能把此人其余手指一并删掉。
        if overwrite and conflict_modalities:
            for modality in conflict_modalities:
                if modality in ('signature', 'fingerprint'):
                    continue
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
                signature_samples = None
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
                        if signature_bundle_samples is not None:
                            signature_samples = signature_bundle_samples
                            sample = signature_samples[0]
                        else:
                            strokes = request.form.get('strokes') or ''
                            st_list = json.loads(strokes) if strokes else []
                            sig_img = _decode_image(raw)
                            if not st_list and sig_img is None:
                                raise ValueError('签名图片或轨迹为空')
                            inp = canonical_input_type(request.form.get('input_type')) or 'default'
                            t_unit = request.form.get('t_unit') or 's'
                            if st_list:
                                sample = BioSample.strokes(st_list, image=sig_img, input_type=inp, t_unit=t_unit)
                            else:
                                sample = BioSample.image(sig_img, input_type='default')
                            signature_samples = [sample]
                    else:
                        image = _decode_image(raw)
                        if image is None:
                            raise ValueError('图片解析失败')
                        image_for_face = image
                        if modality == 'fingerprint' and finger_slot:
                            sample = BioSample.image(image, finger_slot=finger_slot)
                        else:
                            sample = BioSample.image(image)
                except Exception as exc:  # noqa: BLE001
                    failed.append({'modality': modality, 'device_id': device_id,
                                   'reason': f'样本无法解析：{exc}'})
                    continue

                try:
                    enroll_list = signature_samples if modality == 'signature' else [sample]
                    min_q = 0.35 if modality != 'face' else 0.3
                    if modality == 'signature':
                        min_q = 0.45
                    # 用户已明确确认覆盖（overwrite=1）时不再用「已有更高质量模板」拦截本次替换；
                    # 非覆盖新增仍保留质量保护，避免低分模板挤掉高分旧模板。
                    result = service.enroll(name, modality, enroll_list, device_id=device_id,
                                            min_samples=1, min_quality=min_q,
                                            use_liveness=False, replace_lower_quality=not overwrite)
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
                saved_item = {'modality': modality, 'device_id': device_id,
                              'quality': round(float(result.quality or 0), 3)}
                if modality == 'fingerprint' and finger_slot:
                    saved_item['finger_slot'] = finger_slot
                    saved_item['finger_slot_label'] = FINGER_SLOT_LABELS.get(finger_slot, finger_slot)
                saved.append(saved_item)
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
                    if modality == 'fingerprint' and finger_slot:
                        entry_saved = store.get_entry(name, modality, device_id,
                                                      backend=finger_backend(finger_slot))
                    else:
                        entry_saved = store.get_entry(name, modality, device_id)
                    if entry_saved is not None:
                        cap_meta = {'source': 'web_features', 'groups': groups_str,
                                    'list_type': list_type}
                        if modality == 'fingerprint' and finger_slot:
                            cap_meta['finger_slot'] = finger_slot
                        captures.save_capture(name, modality, raw,
                                              entry_saved.template,
                                              device_id=device_id,
                                              meta=cap_meta)
                except Exception:
                    pass

        # 角色单独落盘；即使没有录入人脸，声纹/签名管理员也能登记。
        # 本人自助维护非超管账号时跳过角色落盘与人脸角色元数据重写：角色表保持原封不动，
        # 只更新本人生物特征与已保存样本（角色只能由超管 admin 显式变更）。
        role_sync_extra: List[dict] = []
        if is_self_edit and not is_super:
            pass
        elif is_admin:
            try:
                if not target_is_admin and name != 'admin':
                    # 首次授予/撤销后重新授予管理员：绝不继承任何历史密码（旧密码立即物理销毁）
                    admin_security.clear_password(str(base), name, bump=True)
                admin_security.clear_revoked(str(base), name)
                set_role(str(base), name, admin_modalities,
                         extra={'groups': groups_str, 'list_type': list_type,
                                'info_template': info_template}, allow_empty=True)
                _update_face_metadata(name, True, admin_modalities, info_template)
                role_now = get_role(str(base), name) or {}
                role_sync_extra.append({
                    'entity_key': f'role:{name}', 'entity': 'role', 'op': 'set', 'subject': name,
                    'payload': {'login_modalities': list(role_now.get('login_modalities') or admin_modalities),
                                'extra': {'groups': groups_str, 'list_type': list_type,
                                          'info_template': info_template},
                                'epoch': admin_security.get_auth_epoch(str(base), name)},
                })
                if not target_is_admin and name != 'admin':
                    role_sync_extra.append({
                        'entity_key': f'pass:{name}', 'entity': 'password', 'op': 'clear', 'subject': name,
                        'payload': {'epoch': admin_security.get_auth_epoch(str(base), name)}})
            except Exception as exc:  # noqa: BLE001
                failed.append({'modality': 'admin', 'device_id': '', 'reason': str(exc)})
        elif target_is_admin and is_super:
            try:
                # 管理员变非管理员：密码即刻物理删除、epoch 递增、撤权标记登记，所有登录途径即刻失效
                admin_security.clear_password(str(base), name, bump=False)
                admin_security.mark_revoked(str(base), name, reason='demote_admin')
                remove_role(str(base), name)
                _update_face_metadata(name, False, [], info_template)
                role_sync_extra.append({
                    'entity_key': f'role:{name}', 'entity': 'role', 'op': 'revoke', 'subject': name,
                    'payload': {'epoch': admin_security.get_auth_epoch(str(base), name)}})
                role_sync_extra.append({
                    'entity_key': f'pass:{name}', 'entity': 'password', 'op': 'clear', 'subject': name,
                    'payload': {'epoch': admin_security.get_auth_epoch(str(base), name)}})
            except Exception:
                pass
        if list_type == 'black' and not (is_self_edit and not is_super):
            id_payload = {}
            try:
                id_payload = identity.subject_meta_fields(store, name)
            except Exception:
                id_payload = {}
            role_sync_extra.append({
                'entity_key': f'subj_meta:{name}', 'entity': 'subject_meta', 'op': 'set', 'subject': name,
                'payload': {'subject': name, 'groups': groups_str, 'list_type': 'black', **id_payload}})

        # 录入/角色/分组变更统一写入同步队列并（边缘模式）立即尝试推云，保证边缘与云端不错乱
        if saved or role_sync_extra:
            try:
                from web_admin import feature_ops, feature_sync
                fctx = _fctx()
                if saved and not (list_type == 'black' and not (is_self_edit and not is_super)):
                    mods_ok = sorted({str(s.get('modality') or '') for s in saved if isinstance(s, dict) and s.get('modality')})
                    feature_ops.sync_after_enroll(fctx, name, mods_ok)
                if role_sync_extra:
                    feature_sync.record_items(store, role_sync_extra)
                feature_sync.push_bio_outbox_once(store, str(base), config_manager)
            except Exception as exc:
                logger.debug('录入后同步队列记录忽略（不影响本地已提交结果）：%s', exc)

        message = f'已保存 {len(saved)} 项' + (f'；{len(failed)} 项未通过' if failed else '')
        if is_self_edit and not is_super and saved:
            message += '（本人特征已更新，管理员角色、登录钥匙与分组配置保持原样）'
            try:
                _db().add_admin_log(current_user, 'self_feature_update', 'features',
                                    f'自助维护本人特征: {",".join(modalities)}（角色与登录钥匙未变）', 'medium')
            except Exception:
                pass
        if (not saved) and created_subject and not role_sync_extra:
            try:
                with store._lock, store._conn() as conn:
                    conn.execute('DELETE FROM bio_subject_meta WHERE subject=?', (created_subject,))
            except Exception:
                pass
        id_out = {}
        if name != 'admin' and (saved or role_sync_extra):
            try:
                id_out = identity.get_person(store, name)
            except Exception:
                id_out = {}
        return jsonify({'ok': bool(saved), 'saved': saved, 'failed': failed,
                        'subject': name,
                        'name': id_out.get('display_name') or raw_name,
                        'display_name': id_out.get('display_name') or raw_name,
                        'reg_no': id_out.get('reg_no') or '',
                        'login_account': id_out.get('login_account') or '',
                        'self_service': bool(is_self_edit and not is_super),
                        'message': message}), (200 if saved else 422)

    @bp.post('/api/features/delete')
    def api_delete():
        guard = _login_required()
        if guard:
            return guard
        payload = request.get_json(silent=True) or request.form.to_dict() or {}
        return _run_write('delete_feature', payload)

    # ------------------------------------------------------------------
    # 统一特征详情 / 单项与通道删除 / 范围归属 / 回滚 / 密码 / 批量 / NFC / 导出 / 同步
    # ------------------------------------------------------------------
    @bp.route('/api/features/detail', methods=['GET', 'POST'])
    def api_feature_detail():
        guard = _login_required()
        if guard:
            return guard
        p = request.get_json(silent=True) if request.method == 'POST' else None
        subj = str((p or {}).get('subject') or request.args.get('subject') or '').strip()
        from web_admin import feature_ops
        ctx = _fctx()
        actor = str(session.get('user') or '').strip()
        try:
            return jsonify(feature_ops.subject_detail(ctx, actor, subj))
        except feature_ops.OpError as exc:
            return jsonify({'ok': False, 'message': exc.message}), exc.status
        except Exception as exc:
            logger.exception('获取特征详情失败 %s', subj)
            return jsonify({'ok': False, 'message': f'获取详情失败：{exc}'}), 500

    @bp.post('/api/features/scope')
    def api_feature_scope():
        guard = _login_required()
        if guard:
            return guard
        return _run_write('scope', request.get_json(silent=True) or {})

    @bp.post('/api/features/rollback')
    def api_feature_rollback():
        guard = _login_required()
        if guard:
            return guard
        return _run_write('rollback_capture', request.get_json(silent=True) or {})

    @bp.post('/api/features/captures/rollback')
    def api_feature_captures_rollback():
        guard = _login_required()
        if guard:
            return guard
        return _run_write('rollback_capture', request.get_json(silent=True) or {})

    @bp.post('/api/features/captures/delete_version')
    def api_feature_captures_delete_version():
        guard = _login_required()
        if guard:
            return guard
        return _run_write('delete_capture_version', request.get_json(silent=True) or {})

    @bp.post('/api/features/nfc/unbind')
    def api_feature_nfc_unbind():
        guard = _login_required()
        if guard:
            return guard
        return _run_write('nfc_unbind', request.get_json(silent=True) or {})

    @bp.post('/api/features/nfc/bind')
    def api_feature_nfc_bind():
        guard = _login_required()
        if guard:
            return guard
        # 透传完整卡号按 UID 绑定（加密卡请在读卡器现场用 /api/biometrics/nfc/sector/bind）
        return _run_write('nfc_bind', request.get_json(silent=True) or {})

    @bp.post('/api/features/password')
    def api_feature_password():
        guard = _login_required()
        if guard:
            return guard
        from web_admin import feature_ops
        p = request.get_json(silent=True) or {}
        act = 'clear_password' if p.get('clear') else 'set_password'
        code, res = feature_ops.run_action(_fctx(), act, p, str(session.get('user') or ''), proxy_if_edge=True)
        if code == 200 and isinstance(res, dict) and res.get('ok') and act == 'set_password':
            cur_u = str(session.get('user') or '')
            if cur_u and cur_u == str(p.get('subject') or '').strip():
                session['auth_epoch'] = int(res.get('epoch') or 0)
                session.modified = True
        return jsonify(res), code

    @bp.post('/api/features/batch')
    def api_feature_batch():
        guard = _login_required()
        if guard:
            return guard
        p = request.get_json(silent=True) or {}
        inner_action = str(p.get('action') or p.get('op') or '')
        inner_payload = {k: v for k, v in p.items() if k not in ('action', 'op')}
        inner_payload['action'] = inner_action
        # 批量导出若也走前端，单独走 export 接口；其余批量走 batch
        return _run_write('batch', p)

    @bp.post('/api/features/export')
    def api_feature_export():
        guard = _login_required()
        if guard:
            return guard
        from web_admin import feature_ops
        p = request.get_json(silent=True) or {}
        subjects = p.get('subjects') or request.form.getlist('subjects')
        actor = str(session.get('user') or '').strip()
        ctx = _fctx()
        try:
            if actor != 'admin':
                # 批量导出包含生物模板密文与个人信息：非超管只能导出普通员工（不可导出其他管理员或超管）
                for s in subjects:
                    s_s = str(s or '').strip()
                    if s_s == 'admin' or (s_s != actor and feature_ops.is_admin_subject(ctx, s_s)):
                        return jsonify({'ok': False, 'message': '权限不足：普通管理员不可导出超级管理员或其他管理员的特征包'}), 403
                    if s_s != actor and not feature_ops.is_admin_subject(ctx, actor):
                        return jsonify({'ok': False, 'message': '权限不足：仅管理员可批量导出他人特征'}), 403
            raw_zip = feature_ops.export_subjects_zip(ctx, subjects)
            from flask import send_file
            bio = io.BytesIO(raw_zip)
            bio.seek(0)
            fname = f'features_export_{time.strftime("%Y%m%d_%H%M%S")}.zip'
            ctx.audit(actor, 'feature_export', ', '.join(str(x) for x in list(subjects)[:20]),
                      f'导出 {len(subjects)} 人特征包（不含 NFC 密钥与密码）')
            return send_file(bio, mimetype='application/zip', as_attachment=True, download_name=fname)
        except feature_ops.OpError as exc:
            return jsonify({'ok': False, 'message': exc.message}), exc.status
        except Exception as exc:
            logger.exception('导出特征包失败')
            return jsonify({'ok': False, 'message': f'导出失败：{exc}'}), 500

    @bp.route('/api/features/sync_status', methods=['GET'])
    def api_feature_sync_status():
        guard = _login_required()
        if guard:
            return guard
        from web_admin import feature_sync
        st = feature_sync.get_sync_status(store)
        st['proxy_mode'] = bool(feature_sync.should_proxy_write(_db(), config_manager))
        return jsonify({'ok': True, 'status': st})

    @bp.post('/api/features/sync_now')
    def api_feature_sync_now():
        guard = _login_required()
        if guard:
            return guard
        from web_admin import feature_ops, feature_sync
        actor = str(session.get('user') or '').strip()
        if actor != 'admin' and not feature_ops.is_admin_subject(_fctx(), actor):
            return jsonify({'ok': False, 'message': '仅管理员可手动触发云边同步'}), 403
        res = feature_sync.pull_bio_changes_once(
            store, str(base), config_manager, capture_repo=captures, db_manager_obj=_db())
        return jsonify(res), (200 if res.get('ok') else 503)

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
            if field.get('type') in BUSINESS_OPTION_TYPES:
                options = field.get('options') or enums.get(name) or []
                return options[0] if options else ''
            return mapping.get(name, '')

        readme = """CaosBioGuard 多模态批量导入模板（每人一个文件夹）

一、目录结构
  CaosBioGuard_多模态导入模板/
    说明.txt
    模板/
      公司考勤模板.json          可直接复制成某个人的 信息.json（考勤）
      社区门禁模板.json          可直接复制成某个人的 信息.json（门禁）
      [公司考勤-自定义模板.json] 如果云端设置里保存了自定义模板，会多这一份
      [社区门禁-自定义模板.json]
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

二、模板/ 里的 JSON 有什么用
  它不是“总表”，也不会被当成人员导入。它是给你复制用的信息.json 骨架：
  打开后把姓名、工号、房号等示例值换成真实值，连同本人样本一起放进
  「姓名/」文件夹，改名为「信息.json」即可。
  文件里的 "_说明" 和 "_字段说明" 以下划线开头，导入时自动忽略，只用来
  告诉你每个字段叫什么、该填什么、是否必填、是单选还是多选。
  每个字段的键名与 信息.json 里的键名完全一致，不会再出现“模板和人员信息对不上”。

三、分组与模板启用
  勾选哪个业务分组，就使用哪个分组的模板；不需要额外的 enabled 开关。
  - 信息.json 里 groups 写 ["attendance"]，就使用考勤模板。
  - groups 写 ["access"]，就使用门禁模板。
  - 两个都写，就两套都用。
  如果 groups 里写了某个分组，但 templates 里没有对应模板，系统会按默认模板
  显示空字段，不会报错；建议直接用「模板/」里的骨架填写。
  自定义模板保存在「系统设置 → 业务模板」，默认模板只读，自定义模板可以
  增删字段、设置必填、单选/多选、占位提示和帮助说明。

四、信息.json 示例
  {
    "name": "张三",
    "device_ids": ["admin"],
    "groups": ["attendance"],
    "list_type": "white",
    "is_admin": false,
    "admin_modalities": ["face"],
    "templates": {
      "company": {
        "employee_id": "E001",
        "department": "生产部",
        "position": "操作员"
      }
    }
  }
  company   = 公司考勤默认模板，对应 attendance 分组。
  community = 社区门禁默认模板，对应 access 分组。
  company_custom / community_custom = 设置页保存的自定义模板。
  只写你需要填的字段即可，空字段可以省略；但 name 必须填写。

五、样本要求
  人脸：正脸、无口罩墨镜、光线均匀，人脸占画面 1/3 以上，JPG/PNG。
  声纹：安静环境自然朗读 3-8 秒，建议念“1、2、3、4、5，今天天气很好”，WAV。
  指纹/掌纹/静脉/虹膜/视网膜：对应采集器导出的原图，不要手机拍屏幕。
  步态：正面走向镜头 3-5 秒，全身入镜，MP4。
  签名：白纸黑字完整手写签名后拍照/扫描，PNG/JPG；不要打印体，不要只写一个字。
  「样本示例/」里的文件是合成样例，只用来看格式，不要当真实人员入库；
  正式导入前请替换成本人的真实样本。

六、导入规则
  只读取每个人文件夹里的「信息.json」。没有 信息.json 的文件夹、模板/、
  样本示例/、隐藏文件、__MACOSX 等不符合规范的内容会直接忽略。
  同名人员默认跳过并提示，不会无感覆盖；需要覆盖时先在页面删除旧记录。
  黑名单人员不能设为管理员；只有内置管理员 admin 可以导入管理员。
  管理员登录钥匙只允许 face / signature（声纹禁止用于后台登录，仅作现场数字口令认证因子）。
  一个模态文件可以不放；不放就不会注册该模态，不会报错。
  一个人至少要有一个特征文件通过校验才会入库；全部失败的人不会创建。
  每次导入都会生成日志：成功人数、成功名单、失败人员和失败原因。
"""
        template_schema = {}
        metas = business_template_meta()
        for key, fields in defs.items():
            meta = metas.get(key, {'label': key, 'group': '', 'group_label': ''})
            values = {field.get('name'): example_value(field)
                      for field in fields if field.get('name') != 'name'}
            field_help = {
                field.get('name'): {
                    '名称': field.get('label') or field.get('name'),
                    '类型': field.get('type') or 'text',
                    '必填': bool(field.get('required')),
                    **({'选项': field.get('options')} if field.get('options') else {}),
                }
                for field in fields
            }
            schema = {
                '_说明': '这是可直接复制为 信息.json 的骨架；下划线开头的键导入时会忽略。'
                          '把示例值换成真实值，和本人样本放在同一个「姓名/」文件夹。',
                '_字段说明': field_help,
                'name': '张三',
                'device_ids': ['admin'],
                'groups': [meta.get('group')] if meta.get('group') else [],
                'list_type': 'white',
                'is_admin': False,
                'admin_modalities': ['face'],
                'templates': {key: values},
            }
            label = meta.get('label') or key
            # 默认模板文件沿用「公司考勤模板.json」；自定义模板加“-自定义”
            if meta.get('builtin'):
                file_label = '公司考勤' if meta.get('group') == 'attendance' else '社区门禁'
            else:
                base_label = '公司考勤' if meta.get('group') == 'attendance' else '社区门禁'
                file_label = f'{base_label}-自定义'
            template_schema[f'模板/{file_label}模板.json'] = json.dumps(
                schema, ensure_ascii=False, indent=2)

        def person_info(name, groups, template_keys):
            templates = {}
            for key in template_keys:
                fields = defs.get(key) or []
                templates[key] = {field.get('name'): example_value(field)
                                  for field in fields if field.get('name') != 'name'}
            return json.dumps({
                'name': name, 'device_ids': ['admin'],
                'groups': groups, 'list_type': 'white',
                'is_admin': False, 'admin_modalities': ['face'],
                'templates': templates,
            }, ensure_ascii=False, indent=2)

        info_zhang = person_info('张三', ['attendance', 'access'],
                                 ['company', 'community'])
        info_li = person_info('李四', ['access'], ['community'])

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
        ignored_dirs = {'模板', '样本示例', '__MACOSX'}
        all_folders = sorted({f for f in folders if f and not f.startswith('.')})
        folders = [f for f in all_folders if f not in ignored_dirs]
        ignored_items = []
        for folder in all_folders:
            if folder in ignored_dirs:
                ignored_items.append({'name': folder, 'reason': '模板/样本目录，不建人'})
            elif not any(f'{folder}/{meta_name}' in file_set
                         for meta_name in ('信息.json', 'info.json')):
                ignored_items.append({'name': folder, 'reason': '缺少 信息.json'})

        overwrite = str(request.form.get('overwrite') or request.args.get('overwrite') or '').lower() in ('1', 'true', 'on', 'yes')
        # 边缘代理模式：导入属于写操作，离线禁止导入（本地零写入）
        reach_guard = _ensure_cloud_reachable_for_local_write()
        if reach_guard is not None:
            return reach_guard
        saved, failed = [], []
        if len(folders) > IMPORT_ZIP_MAX_FOLDERS:
            for extra_f in folders[IMPORT_ZIP_MAX_FOLDERS:]:
                failed.append({'name': extra_f, 'modality': '信息', 'reason': '超出单次导入人数上限'})
            folders = folders[:IMPORT_ZIP_MAX_FOLDERS]
        total_unpacked = 0
        success_names = []
        current_user = str(session.get('user') or '')
        is_super = current_user == 'admin'
        started_at = time.strftime('%Y-%m-%d %H:%M:%S')
        for folder in folders:
            meta_path = next((f'{folder}/{meta_name}' for meta_name in ('信息.json', 'info.json')
                              if f'{folder}/{meta_name}' in file_set), None)
            if not meta_path:
                continue
            try:
                meta_bytes = _read_zip_capped(zf, meta_path, IMPORT_ZIP_MAX_JSON_BYTES)
                total_unpacked += len(meta_bytes)
                if total_unpacked > IMPORT_ZIP_MAX_TOTAL_BYTES:
                    failed.append({'name': folder, 'modality': '信息', 'reason': '累计解压字节超出单次导入上限'})
                    continue
                info = json.loads(meta_bytes.decode('utf-8-sig'))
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
            groups = [g for g in groups if g in ('attendance', 'access')]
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
            if name == 'admin':
                # 内置超管角色/钥匙不可由 zip 导入篡改
                is_admin = False
                admin_modalities = []
            elif is_admin and (not is_super or list_type == 'black'):
                failed.append({'name': name, 'modality': '管理员', 'reason': '黑名单或当前账号无权设置管理员'})
                is_admin = False
                admin_modalities = []

            # 目标设备范围：优先用信息.json 显式 device_scope/bound_devices，否则由 device_ids 推导
            from biometrics.device_scope import (
                normalize_scope as _nsc, normalize_bound_devices as _nbd,
                apply_scope_to_meta as _asc, DEVICES_SCOPE as _DS_IMP, GLOBAL_SCOPE as _GS_IMP,
            )

            def _fops_dev_norm(v):
                s = str(v or '').strip()
                return 'WEB' if s.upper() == 'WEB' else _canonical_device(s)

            if info.get('device_scope') is not None:
                sc_use = _nsc(info.get('device_scope'))
                bd_use = [_fops_dev_norm(b) for b in _nbd(info.get('bound_devices') or [])] if sc_use == _DS_IMP else []
            elif devices == ['admin']:
                sc_use, bd_use = _GS_IMP, []
            else:
                sc_use = _DS_IMP
                bd_use = [_fops_dev_norm(d) for d in devices if str(d).strip().lower() != 'admin']
            if sc_use == _DS_IMP and not bd_use:
                failed.append({'name': name, 'modality': '范围', 'reason': '指定设备范围为空（请至少选择一个设备或 WEB）'})
                continue

            from web_admin import admin_roles as _ar_imp
            was_admin_role = bool(_ar_imp.get_role(str(base), name)) or name == 'admin'
            eff_is_admin_meta = bool(name == 'admin' or ((was_admin_role or is_admin) and list_type != 'black'))
            eff_lm_meta = list(admin_modalities)
            if not is_admin and was_admin_role:
                _r_exist = _ar_imp.get_role(str(base), name) or {}
                eff_lm_meta = list(_r_exist.get('login_modalities') or [])

            info_template = {}
            legacy = info.get('info_template')
            if isinstance(legacy, dict):
                info_template.update(_normalize_info_template(legacy, _business_templates()))
            templates_raw = info.get('templates')
            if isinstance(templates_raw, dict):
                info_template.update(_normalize_info_template(templates_raw, _business_templates()))
            # 分组是权威开关；旧数据只写了模板没写 groups 时，按模板自动补分组。
            metas = business_template_meta()
            for key, data in info_template.items():
                group = (metas.get(key) or {}).get('group')
                if group and group not in groups and any(k != 'enabled' for k in data):
                    groups.append(group)
            groups_str = ','.join(dict.fromkeys(groups)) if groups else 'all'
            required_errors = _required_template_errors(info_template, _business_templates(), name)
            if required_errors:
                failed.append({'name': name, 'modality': '信息模板',
                               'reason': '必填项未填写：' + '、'.join(required_errors)})
                continue
            metadata = {'is_admin': eff_is_admin_meta,
                        'admin_modalities': eff_lm_meta if eff_is_admin_meta else [],
                        'info_template': info_template,
                        'device_scope': sc_use}
            if sc_use == _DS_IMP:
                metadata['bound_devices'] = list(bd_use)
            existing = bool((_db().database or {}).get(name)) or bool(_existing_modalities(name))
            if existing and not overwrite:
                failed.append({'name': name, 'modality': '同名', 'reason': '已存在，已跳过（不覆盖；如需覆盖请勾选覆盖导入）'})
                continue
            if existing and overwrite:
                # 覆盖导入权限校验：非超管不可覆盖管理员/超管，普通员工会话不可覆盖他人
                from web_admin import feature_ops as _fo_imp
                try:
                    if name != current_user:
                        _fo_imp.can_manage_target(_fctx(), current_user, name, allow_self=False,
                                                  action_label='覆盖导入')
                    else:
                        _fo_imp.can_manage_target(_fctx(), current_user, name, allow_self=True,
                                                  action_label='覆盖本人')
                except _fo_imp.OpError as exc:
                    failed.append({'name': name, 'modality': '权限', 'reason': exc.message})
                    continue
            person_saved = False

            # 优先恢复导出包携带的无损模板副本（templates/<modality>__<device_id>.b64），完整保留多通道签名与声纹口令特征
            from biometrics.types import BioTemplate as _BioT
            import base64 as _b64
            from web_admin import feature_ops as _fops_b64
            from biometrics.engines.voiceprint import is_v2_voice_template as _is_v2_vp
            restored_mods: set = set()
            b64_prefix = f'{folder}/templates/'
            b64_files = sorted(p for p in file_set if p.startswith(b64_prefix) and p.endswith('.b64'))
            for b64_path in b64_files:
                base_part = b64_path[len(b64_prefix):-4]
                mod_part = base_part.split('__', 1)[0].strip().lower()
                dev_part = base_part.split('__', 1)[1].strip() if '__' in base_part else ''
                if not mod_part or mod_part not in ('face', 'voiceprint', 'signature', 'nfc', 'fingerprint', 'palmprint', 'vein', 'iris', 'gait'):
                    continue
                if mod_part == 'nfc':
                    # 安全红线：NFC 卡不随导出包恢复（防止卡号克隆），导入后需现场重绑
                    continue
                try:
                    b_raw = _read_zip_capped(zf, b64_path, 16 * 1024 * 1024)
                    total_unpacked += len(b_raw)
                    raw_blob = _b64.b64decode(b_raw.decode('ascii').strip(), validate=True)
                    tmpl_obj = _BioT.decode(raw_blob)
                    if str(tmpl_obj.modality or mod_part) != mod_part:
                        raise ValueError(f'模板模态不匹配（期望 {mod_part}）')
                    if mod_part == 'voiceprint' and not _is_v2_vp(tmpl_obj):
                        raise ValueError('声纹模板不是 mfcc-vp2 新版格式（旧版声纹禁止导入参与核验，请重新录入）')
                    emb_arr = (tmpl_obj.arrays or {}).get('embedding')
                    if mod_part in ('face', 'voiceprint') and (emb_arr is None or getattr(emb_arr, 'size', 0) == 0):
                        raise ValueError(f'{mod_part} 模板缺少有效特征向量')
                    # 角色属性只由真实角色库决定，绝不从模板内嵌元数据隐式提权；设备范围统一按本次导入目标写入
                    m_clean = dict(tmpl_obj.meta or {})
                    m_clean = _asc(m_clean, sc_use, bd_use)
                    m_clean['groups'] = groups_str
                    m_clean['list_type'] = list_type
                    m_clean['is_admin'] = eff_is_admin_meta
                    if info_template:
                        m_clean['info_template'] = info_template
                    tmpl_obj.meta = m_clean
                    if mod_part == 'face':
                        use_dev = 'admin'
                    else:
                        dp_raw = dev_part.strip()
                        use_dev = (('WEB' if dp_raw.upper() == 'WEB' else _canonical_device(dp_raw))
                                   if dp_raw else (devices[0] if devices else 'admin'))
                    store.save(name, tmpl_obj, device_id=use_dev,
                               replace_lower_quality=False, backend='model')
                    saved.append({'name': name, 'modality': mod_part, 'device_id': use_dev,
                                  'quality': round(float(tmpl_obj.quality or 0), 3)})
                    person_saved = True
                    restored_mods.add(mod_part)
                except Exception as exc:
                    failed.append({'name': name, 'modality': mod_part or '模板', 'reason': f'模板副本恢复失败：{exc}'})

            # 若存在无损恢复的人脸模板，先按设备范围对齐 faces 镜像行（随后统一 update_scope 还会复核一次）
            if 'face' in restored_mods:
                try:
                    from biometrics.device_scope import scope_from_meta, DEVICES_SCOPE as _DS
                    fe_row = store.get_entry(name, 'face', device_id='admin') or store.get_entry(name, 'face')
                    ft = fe_row.template if fe_row else None
                    sc_f, bd_f = scope_from_meta(ft.meta if ft else {})
                    if sc_f != _DS:
                        mirror_devs = ['admin']
                    else:
                        mirror_devs = sorted(_fops_b64._desired_face_mirror_devices(_fctx(), sc_f, bd_f))
                    for f_old in list(((_db().database or {}).get(name) or [])):
                        d_old = str(f_old.get('device_id') or 'admin')
                        if d_old not in mirror_devs:
                            _fops_b64._delete_face_device_mirror(_fctx(), name, d_old)
                    if ft is not None and (ft.arrays or {}).get('embedding') is not None:
                        for md_ev in mirror_devs:
                            _fops_b64._mirror_face_from_template(
                                _fctx(), name, ft, md_ev, groups_str, list_type,
                                {**metadata, 'device_scope': sc_f, **({'bound_devices': list(bd_f)} if sc_f == _DS else {})})
                except Exception as exc:
                    logger.warning('导入人脸镜像对齐异常 %s: %s', name, exc)
            if 'face' not in restored_mods and overwrite and existing:
                # 媒体方式覆盖导入前清理旧 face 行，避免残留多个同名重复镜像
                pass

            for modality, filename in modality_files.items():
                if modality in restored_mods:
                    continue
                path = f'{folder}/{filename}'
                if path not in file_set:
                    continue
                cap_bytes = (IMPORT_ZIP_MAX_MEDIA_BYTES if modality in ('voiceprint', 'gait')
                             else IMPORT_ZIP_MAX_IMAGE_BYTES)
                try:
                    raw = _read_zip_capped(zf, path, cap_bytes)
                except Exception as exc:
                    failed.append({'name': name, 'modality': modality, 'reason': f'样本读取失败: {exc}'})
                    continue
                total_unpacked += len(raw)
                if total_unpacked > IMPORT_ZIP_MAX_TOTAL_BYTES:
                    failed.append({'name': name, 'modality': modality, 'reason': '累计解压字节超出单次导入总上限'})
                    break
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
                    person_saved = True
                    restored_mods.add(modality)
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
            if not person_saved:
                failed.append({'name': name, 'modality': '人员',
                               'reason': '没有任何特征通过校验，未创建该人员'})
                continue
            success_names.append(name)
            from web_admin import feature_ops as _fo_end
            ctx_imp = _fctx()
            # 1) 先统一对齐全部 bio_templates 行的范围/分组/名单、bio_subject_meta、faces 镜像与 outbox
            try:
                _fo_end.update_scope(ctx_imp, 'admin', name, device_scope=sc_use,
                                     bound_devices=bd_use, groups=groups_str, list_type=list_type)
            except _fo_end.OpError as exc:
                failed.append({'name': name, 'modality': '范围/名单', 'reason': exc.message})
            except Exception as exc:
                failed.append({'name': name, 'modality': '范围/名单', 'reason': str(exc)})

            # 2) 角色处理：新建授予走统一 update_scope（校验可用钥匙 + 清历史密码 + outbox）；
            #    已是在职管理员但 zip 的 is_admin=False（导出默认 False）时保留其角色与密码不动。
            if name != 'admin':
                if is_admin and is_super and list_type != 'black':
                    try:
                        _lm_arg = list(normalize_login_modalities(admin_modalities)) if admin_modalities else None
                        try:
                            _fo_end.update_scope(ctx_imp, 'admin', name, make_admin=True,
                                                 login_modalities=_lm_arg, groups=groups_str,
                                                 list_type=list_type)
                        except _fo_end.OpError:
                            # 若指定钥匙里有尚未录入的模态，回退自动挑选已录入且可用的钥匙
                            _fo_end.update_scope(ctx_imp, 'admin', name, make_admin=True,
                                                 login_modalities=None, groups=groups_str,
                                                 list_type=list_type)
                        _r_now = _ar_imp.get_role(str(base), name) or {}
                        _lm_now = list(_r_now.get('login_modalities') or [])
                        _update_face_metadata(name, True, _lm_now, info_template)
                    except Exception as exc:
                        failed.append({'name': name, 'modality': '管理员', 'reason': str(exc)})
                elif was_admin_role and list_type != 'black':
                    try:
                        _update_face_metadata(name, True, eff_lm_meta, info_template)
                    except Exception:
                        pass

            # 3) 写入分组/名单元数据并补写 outbox（本地事务提交，网络统一在本批循环结束后推一次）
            try:
                with store._lock, store._conn() as _mc:
                    _mc.execute(
                        'INSERT INTO bio_subject_meta (subject, groups, list_type, updated_at) VALUES (?,?,?,?) '
                        'ON CONFLICT(subject) DO UPDATE SET groups=excluded.groups, list_type=excluded.list_type, updated_at=excluded.updated_at',
                        (name, groups_str, list_type, time.time()))
                    _mc.commit()
                _fo_end.sync_after_enroll(ctx_imp, name, sorted(restored_mods))
            except Exception as exc:
                logger.debug('导入后同步元数据写入忽略：%s', exc)

        # 整批只向云端推送一次 outbox（避免 500 人循环内每人发一次 HTTP 请求造成导入卡顿）
        sync_push_res = None
        try:
            from web_admin import feature_sync as _fs_imp
            if _fs_imp.should_proxy_write(_db(), config_manager):
                sync_push_res = _fs_imp.pull_bio_changes_once(
                    store, str(base), config_manager,
                    capture_repo=captures, db_manager_obj=_db(), max_pages=5)
            else:
                sync_push_res = _fs_imp.push_bio_outbox_once(store, str(base), config_manager)
        except Exception as exc:
            sync_push_res = {'ok': False, 'message': str(exc)}

        log_record = {
            'time': started_at,
            'filename': upload.filename,
            'total_folders': len(all_folders),
            'success_count': len(success_names),
            'success_names': success_names,
            'saved_count': len(saved),
            'failed': failed,
            'ignored': ignored_items,
            'operator': current_user,
        }
        try:
            append_import_log(log_record)
        except Exception:
            pass
        return jsonify({'ok': bool(saved), 'saved': saved, 'failed': failed,
                        'success_names': success_names,
                        'ignored': ignored_items,
                        'sync_push': sync_push_res,
                        'log': log_record,
                        'message': f'导入完成：成功 {len(success_names)} 人，{len(saved)} 项；'
                                   f'{len(failed)} 条未导入，{len(ignored_items)} 个内容被忽略'})

    @bp.get('/api/features/import_logs')
    def api_import_logs():
        guard = _login_required()
        if guard:
            return guard
        return jsonify({'ok': True, 'logs': load_import_logs(limit=50)})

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

    @bp.get('/api/hardware/edge-capabilities')
    def api_edge_hardware_capabilities():
        """边缘端（本机服务器）硬件与模态实时录入/核验支持矩阵。

        非侵入式探测：只枚举视频节点、声卡、输入设备与读卡器，不打开摄像头取流，
        因此不会干扰正在运行的人脸识别画面。``?refresh=1`` 清空探测缓存重新扫描。
        """
        guard = _login_required()
        if guard:
            return guard
        try:
            from biometrics.hardware import clear_probe_cache, edge_hardware_capability_bundle
            if str(request.args.get('refresh') or '').lower() in ('1', 'true', 'yes'):
                clear_probe_cache()
            bundle = edge_hardware_capability_bundle(config_manager, registry)
            bundle['camera_live_streaming'] = _live_snapshot() is not None
            bundle['browser_subject_hint'] = (
                '本接口探测的是运行本 Web 后台的服务器/边缘终端（如树莓派）硬件；'
                '浏览器摄像头与麦克风属于访问网页的电脑/手机，需另行由浏览器 API 探测'
            )
            return jsonify({'ok': True, 'data': bundle})
        except Exception as exc:
            return jsonify({'ok': False, 'message': f'读取边缘端硬件状态失败：{exc}'}), 500

    @bp.post('/api/hardware/test/speaker')
    def api_test_speaker():
        """在服务器/边缘端本机扬声器播放测试音（不是浏览器播放）。"""
        guard = _login_required()
        if guard:
            return guard
        try:
            from biometrics.hardware import play_test_tone
            res = play_test_tone()
            return jsonify({'ok': bool(res.get('ok')), 'data': res,
                            'message': res.get('detail', '')})
        except Exception as exc:
            return jsonify({'ok': False, 'data': {'ok': False, 'detail': f'扬声器测试异常：{exc}'},
                            'message': f'扬声器测试异常：{exc}'})

    return bp
