"""多生物特征 Web API（Flask Blueprint）。

供 Web 后台、手机 PWA、微信小程序共用：
- 模态清单 / 可用性
- 模板注册（图片 / WAV / 视频 / 签名轨迹）
- 1:N 验证
- 主体与统计

鉴权：管理员 session，或 ``Authorization: Bearer <WebAdmin token>``。
人脸模态仍由既有 ``/faces`` 体系管理，这里明确返回 409，避免双写。
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np
from flask import Blueprint, Response, jsonify, request, session

from biometrics import (BioSample, BioTemplateStore, BiometricService,
                        CaptureRepository, ConsentRepository, PluginManager,
                        build_aliyun_adapter, build_biometric_registry)
from biometrics.plugins import safe_extract_zip
from biometrics.plugins.template_import import import_template_package
from biometrics.engines.audio_utils import read_wav
from biometrics.signature_workflow import (
    CHANNEL_LABELS,
    evaluate_signature_candidate,
    reference_traces_for_match,
    sample_from_signature_dict,
    signature_calibration_settings,
    validate_and_build_signature_bundle,
)
from biometrics.engines.signature import canonical_input_type
from biometrics.fingerprint_slots import (
    DEFAULT_FINGER_SLOT,
    FINGER_SLOT_LABELS,
    normalize_finger_slot,
)
from biometrics.enroll_tx import enroll_with_capture
from biometrics import mfa as mfa_mod
from biometrics import voice_challenge as vc_mod
from biometrics import nfc as nfc_mod
from biometrics import nfc_reader
from biometrics import nfc_crypto
from biometrics import totp as totp_mod

FACE_MODALITIES = {'face'}
logger = logging.getLogger(__name__)


def create_biometric_blueprint(config_manager, base_dir: str, url_prefix: str = '/api/biometrics') -> Blueprint:
    bp = Blueprint('biometric_api', __name__, url_prefix=url_prefix)
    base = Path(base_dir)
    store = BioTemplateStore(str(base / 'dd' / 'biometrics.db'), config_manager=config_manager)
    capture_repo = CaptureRepository(
        str(base / 'dd' / 'capture_versions.db'), config_manager=config_manager
    )
    consent_repo = ConsentRepository(str(base / 'dd' / 'consent_records.db'))
    allow_unsigned = os.environ.get('CAOS_ALLOW_UNSIGNED_PLUGINS', 'false').lower() in {
        '1', 'true', 'yes', 'on'
    }
    plugin_manager = PluginManager(
        plugin_root=base / 'plugins' / 'installed',
        registry_db=base / 'dd' / 'plugin_registry.db',
        trusted_key_dir=base / 'plugins' / 'trusted_keys',
        allow_unsigned=allow_unsigned,
    )
    registry = build_biometric_registry(config_manager=config_manager)
    service = BiometricService(registry, store, config_manager=config_manager)
    fp_capture_lock = threading.Lock()

    def _token_ok() -> bool:
        if session.get('logged_in'):
            return True
        try:
            web = config_manager.get_web_admin_config() or {}
        except Exception:
            web = {}
        token = str(web.get('token') or '')
        auth = request.headers.get('Authorization', '')
        provided = auth.replace('Bearer ', '').strip() if auth else request.headers.get('X-Auth-Token', '')
        if not token or not provided:
            return False
        if token.startswith('pbkdf2_sha256$'):
            try:
                from web_admin import admin_security
                return bool(admin_security.verify_password(str(provided), token))
            except Exception:
                return False
        return bool(hmac.compare_digest(str(provided).encode('utf-8'), str(token).encode('utf-8')))

    def _guard():
        if not _token_ok():
            return jsonify({'status': 'error', 'error': 'unauthorized'}), 401
        return None

    def _err(message: str, code: int = 400):
        return jsonify({'status': 'error', 'error': message}), code

    def _actor_for_ops() -> str:
        if session.get('logged_in'):
            return str(session.get('user') or '').strip()
        return 'admin'  # 已通过 _token_ok 校验的 Bearer Token 属受信超管通道

    def _fctx_bio():
        from web_admin.feature_ops import FeatureContext
        return FeatureContext(str(base), config_manager, store=store, captures=capture_repo,
                              ip=str(request.remote_addr or ''))

    def _target_is_admin_account(subject: str) -> bool:
        name = str(subject or '').strip()
        if not name:
            return False
        if name == 'admin':
            return True
        try:
            from web_admin.admin_roles import get_role
            if get_role(str(base), name):
                return True
        except Exception:
            pass
        try:
            from web_admin import app as _web_app
            rows = (_web_app.db_manager.database or {}).get(name) or []
            if any(isinstance(r, dict) and r.get('is_admin') for r in rows):
                return True
        except Exception:
            pass
        return False

    def _subject_write_guard(subject: str, block_self: bool = False):
        """生物模板写/回滚/删的账号权限边界。

        biometrics.db 的声纹/签名模板直接用于后台登录比对，因此仅校验“已登录”会留下越权口子：
        普通管理员可绕过 features_api 覆盖或删除超管 admin 的模板再冒名登录。
        规则：API Bearer Token 为受信通道；超管会话可维护他人（block_self 时禁删自己防自锁）；
        普通登录会话只允许维护本人模板，不可碰其他管理员或超管模板，也不可删除自己。
        """
        if not session.get('logged_in'):
            return None
        current_user = str(session.get('user') or '').strip()
        subject_clean = str(subject or '').strip()
        if block_self and current_user and subject_clean == current_user:
            return _err('不能删除当前登录账号自身的模板，请由其他超级管理员操作', 403)
        if current_user == 'admin':
            return None
        if not subject_clean:
            return _err('缺少 subject', 400)
        if subject_clean == current_user and not block_self:
            return None
        if _target_is_admin_account(subject_clean):
            return _err('普通管理员仅可维护本人及普通员工的生物特征；修改、回滚或删除其他管理员、超级管理员的特征需超级管理员操作', 403)
        # 非管理员的普通登录会话仅允许维护本人模板，不能横向覆盖其他普通员工的生物特征
        is_mgr = False
        try:
            from web_admin.admin_roles import get_role as _get_role
            is_mgr = bool(_get_role(str(base), current_user))
        except Exception:
            is_mgr = False
        if not is_mgr:
            return _err('普通登录会话仅可维护本人的生物特征；维护他人特征需管理员权限', 403)
        return None

    def _decode_image(payload: Dict[str, Any]) -> Optional[np.ndarray]:
        import cv2
        raw = None
        f = request.files.get('file')
        if f is not None and f.filename:
            raw = f.read()
        if raw is None:
            b64 = payload.get('image_base64') or payload.get('image')
            if b64:
                if ',' in b64 and b64.strip().startswith('data:'):
                    b64 = b64.split(',', 1)[1]
                raw = base64.b64decode(b64)
        if not raw:
            return None
        img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        return img

    def _decode_audio(payload: Dict[str, Any]) -> Optional[BioSample]:
        f = request.files.get('file')
        raw = f.read() if (f is not None and f.filename) else None
        if raw is None:
            b64 = payload.get('audio_base64') or payload.get('audio')
            if b64:
                if ',' in b64 and b64.strip().startswith('data:'):
                    b64 = b64.split(',', 1)[1]
                raw = base64.b64decode(b64)
        if not raw:
            return None
        wav, sr = read_wav(raw)
        return BioSample.audio(wav, sr)

    def _decode_frames(payload: Dict[str, Any]) -> Optional[BioSample]:
        import cv2
        frames = []
        raw_list = payload.get('frames_base64') or []
        for b64 in raw_list:
            if ',' in b64 and b64.strip().startswith('data:'):
                b64 = b64.split(',', 1)[1]
            img = cv2.imdecode(np.frombuffer(base64.b64decode(b64), np.uint8), cv2.IMREAD_COLOR)
            if img is not None:
                frames.append(img)
        if frames:
            return BioSample.frames(frames)
        f = request.files.get('file')
        if f is not None and f.filename:
            suffix = Path(f.filename).suffix or '.mp4'
            tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
            try:
                f.save(tmp.name)
                cap = cv2.VideoCapture(tmp.name)
                total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                picks = np.linspace(0, max(total - 1, 0), min(36, max(total, 1))).astype(int) if total else []
                for idx in picks:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, int(idx))
                    ok, frame = cap.read()
                    if ok and frame is not None:
                        frames.append(frame)
                if total == 0:
                    while len(frames) < 36:
                        ok, frame = cap.read()
                        if not ok:
                            break
                        frames.append(frame)
                cap.release()
            finally:
                try:
                    os.unlink(tmp.name)
                except Exception:
                    pass
        return BioSample.frames(frames) if frames else None

    def _decode_signature_image_b64(b64: str) -> Optional[np.ndarray]:
        import cv2
        if not b64 or not isinstance(b64, str):
            return None
        if ',' in b64 and b64.strip().startswith('data:'):
            b64 = b64.split(',', 1)[1]
        try:
            raw = base64.b64decode(b64)
        except Exception:
            return None
        return cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)

    def _decode_strokes(payload: Dict[str, Any]) -> Optional[BioSample]:
        inner = payload.get('payload') if isinstance(payload.get('payload'), dict) else payload
        sp = dict(payload)
        sp.update(inner)
        try:
            if sp.get('strokes') or sp.get('image_base64') or sp.get('image'):
                return sample_from_signature_dict(sp)
        except ValueError:
            return None
        f = request.files.get('file')
        if f is not None and f.filename:
            import cv2
            f.seek(0)
            img = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_UNCHANGED)
            if img is not None:
                return BioSample.image(img, input_type='default')
        return None

    def _build_sample(modality: str, payload: Dict[str, Any]) -> Optional[BioSample]:
        if modality == 'nfc':
            return mfa_mod.sample_from_payload_for_factor('nfc', payload)
        if modality == 'voiceprint':
            return _decode_audio(payload)
        if modality == 'gait':
            return _decode_frames(payload)
        if modality == 'signature':
            return _decode_strokes(payload)
        img = _decode_image(payload)
        return BioSample.image(img) if img is not None else None

    def _payload() -> Dict[str, Any]:
        data = request.get_json(silent=True) if request.is_json else None
        if isinstance(data, dict):
            return data
        return {k: v for k, v in request.form.items()}

    def _raw_source_bytes(payload: Dict[str, Any]) -> Optional[bytes]:
        f = request.files.get('file')
        if f is not None and f.filename:
            f.seek(0)
            return f.read()
        for key in ('image_base64', 'image', 'audio_base64', 'audio'):
            value = payload.get(key)
            if value:
                if isinstance(value, str) and ',' in value and value.strip().startswith('data:'):
                    value = value.split(',', 1)[1]
                return base64.b64decode(value)
        if payload.get('strokes'):
            return json.dumps(payload['strokes'], ensure_ascii=False).encode('utf-8')
        if isinstance(payload.get('signature_list'), list) and payload['signature_list']:
            return json.dumps(payload['signature_list'][0], ensure_ascii=False).encode('utf-8')
        if payload.get('channels'):
            return json.dumps(payload, ensure_ascii=False).encode('utf-8')
        inner = payload.get('payload')
        if isinstance(inner, dict) and (inner.get('channels') or inner.get('strokes')):
            return json.dumps(inner, ensure_ascii=False).encode('utf-8')
        uid_val = payload.get('uid') or payload.get('uid_hex') or (
            inner.get('uid') if isinstance(inner, dict) else None)
        if uid_val:
            return json.dumps({'uid': str(uid_val), 'source': 'web_enroll'}, ensure_ascii=False).encode('utf-8')
        return None

    def _source_mime(payload: Dict[str, Any], modality: str) -> str:
        f = request.files.get('file')
        if f is not None and f.mimetype:
            return f.mimetype
        if modality == 'nfc':
            return 'application/json'
        if modality == 'voiceprint':
            return 'audio/wav'
        if modality == 'gait':
            return 'video/mp4'
        if modality == 'signature':
            b64_img = payload.get('image_base64') or payload.get('image')
            if isinstance(b64_img, str):
                try:
                    head = base64.b64decode((b64_img.split(',', 1)[-1])[:64])
                    return 'image/png' if head.startswith(b'\x89PNG') else 'image/jpeg'
                except Exception:
                    pass
            return 'application/json'
        if modality == 'fingerprint':
            # 边缘服务器现场采集统一返回 PNG；文件上传仍按 mimetype 分支处理
            b64_img = payload.get('image_base64') or payload.get('image')
            if isinstance(b64_img, str):
                try:
                    head = base64.b64decode((b64_img.split(',', 1)[-1])[:32])
                    if head.startswith(b'\x89PNG'):
                        return 'image/png'
                except Exception:
                    pass
            return 'image/png'
        return 'image/jpeg'

    @bp.get('/health')
    def health():
        guard = _guard()
        if guard:
            return guard
        available = 0
        try:
            available = len(registry.available_names())
        except Exception:
            pass
        return jsonify({'status': 'ok', 'data': {
            'engines': len(registry.specs(with_availability=False)),
            'available': available,
            'store': store.stats(),
            'version': '0.2.0',
        }})

    @bp.get('/modalities')
    def modalities():
        guard = _guard()
        if guard:
            return guard
        return jsonify({'status': 'ok', 'data': registry.specs(with_availability=True)})

    @bp.get('/subjects')
    def subjects():
        guard = _guard()
        if guard:
            return guard
        names = store.subjects()
        return jsonify({'status': 'ok', 'data': [
            {'subject': n, 'modalities': store.modalities_of(n)} for n in names
        ]})

    @bp.get('/captures/versions')
    def capture_versions():
        guard = _guard()
        if guard:
            return guard
        subject = str(request.args.get('subject') or '').strip()
        modality = str(request.args.get('modality') or '').strip()
        device_id = str(request.args.get('device_id') or 'WEB')
        if not subject or not modality:
            return _err('subject 和 modality 必填')
        return jsonify({'status': 'ok', 'data': [
            item.to_dict() for item in capture_repo.list_versions(subject, modality, device_id)
        ]})

    @bp.get('/captures/image')
    def capture_image():
        guard = _guard()
        if guard:
            return guard
        subject = str(request.args.get('subject') or '').strip()
        modality = str(request.args.get('modality') or '').strip()
        device_id = str(request.args.get('device_id') or 'WEB')
        version = request.args.get('version')
        if not subject or not modality:
            return _err('subject 和 modality 必填')
        item = (
            capture_repo.get_version(subject, modality, device_id, int(version))
            if version is not None else capture_repo.active_version(subject, modality, device_id)
        )
        if item is None:
            return _err('采集版本不存在', 404)
        return Response(item.image_bytes, mimetype=item.image_mime)

    @bp.post('/captures/rollback')
    def capture_rollback():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        modality = str(payload.get('modality') or '').strip()
        device_id = str(payload.get('device_id') or 'WEB')
        if not subject or not modality:
            return _err('subject 和 modality 必填')
        perm = _subject_write_guard(subject)
        if perm:
            return perm
        from web_admin import feature_ops
        code, res = feature_ops.run_action(
            _fctx_bio(), 'rollback_capture',
            {'subject': subject, 'modality': modality, 'device_id': device_id},
            _actor_for_ops(), proxy_if_edge=True)
        if code != 200 or not res.get('ok'):
            return _err(str(res.get('message') or '回滚失败'), int(code or 500))
        return jsonify({'status': 'ok', 'data': res.get('data')})

    @bp.get('/consent/latest')
    def consent_latest():
        guard = _guard()
        if guard:
            return guard
        subject = str(request.args.get('subject') or '').strip()
        modality = str(request.args.get('modality') or '').strip()
        device_id = str(request.args.get('device_id') or 'WEB')
        if not subject or not modality:
            return _err('subject 和 modality 必填')
        item = consent_repo.latest(subject, modality, device_id)
        if item is None:
            return _err('同意记录不存在', 404)
        return jsonify({'status': 'ok', 'data': item.to_dict()})

    @bp.get('/consent/list')
    def consent_list():
        guard = _guard()
        if guard:
            return guard
        subject = str(request.args.get('subject') or '').strip()
        if not subject:
            return _err('subject 必填')
        device_id = str(request.args.get('device_id') or '')
        return jsonify({'status': 'ok', 'data': [
            item.to_dict() for item in consent_repo.list_for(subject, device_id or None)
        ]})

    def _write_consent(withdraw_record: bool):
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        modality = str(payload.get('modality') or '').strip()
        consent_version = str(payload.get('consent_version') or '').strip()
        consent_hash = str(payload.get('consent_hash') or '').strip()
        device_id = str(payload.get('device_id') or 'WEB')
        storage_location = str(payload.get('storage_location') or 'local-encrypted')
        if not all([subject, modality, consent_version, consent_hash]):
            return _err('subject、modality、consent_version、consent_hash 必填')
        if withdraw_record:
            item = consent_repo.withdraw(
                subject, modality, consent_version, consent_hash,
                device_id=device_id, storage_location=storage_location,
                source_ip=request.remote_addr or ''
            )
        else:
            item = consent_repo.grant(
                subject, modality, consent_version, consent_hash,
                device_id=device_id, storage_location=storage_location,
                source_ip=request.remote_addr or ''
            )
        return jsonify({'status': 'ok', 'data': item.to_dict()})

    @bp.post('/consent/grant')
    def consent_grant():
        return _write_consent(False)

    @bp.post('/consent/withdraw')
    def consent_withdraw():
        return _write_consent(True)

    @bp.get('/plugins')
    def plugins():
        guard = _guard()
        if guard:
            return guard
        return jsonify({'status': 'ok', 'data': [
            item.to_dict() for item in plugin_manager.list_plugins()
        ]})

    @bp.post('/plugins/install')
    def install_plugin():
        guard = _admin_guard()
        if guard:
            return guard
        upload = request.files.get('plugin')
        if upload is None or not upload.filename:
            return _err('plugin 压缩包必填')
        import shutil
        from biometrics.plugins import archive as _archive
        tmp = None
        try:
            raw = upload.stream.read(_archive.MAX_ARCHIVE_BYTES + 1)
            if len(raw) > _archive.MAX_ARCHIVE_BYTES:
                return _err('压缩包超过允许的大小上限', 413)
            tmp, plugin_root = _archive.safe_extract_zip(raw, 'plugin.toml')
            item = plugin_manager.install(plugin_root)
        except Exception as exc:
            return _err(str(exc), 400)
        finally:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
        return jsonify({'status': 'ok', 'data': item.to_dict()})

    def _set_plugin_state(enabled: bool):
        guard = _admin_guard()
        if guard:
            return guard
        payload = _payload()
        plugin_id = str(payload.get('plugin_id') or '').strip()
        if not plugin_id:
            return _err('plugin_id 必填')
        try:
            item = plugin_manager.set_enabled(plugin_id, enabled)
        except Exception as exc:
            return _err(str(exc), 400)
        return jsonify({'status': 'ok', 'data': item.to_dict()})

    @bp.post('/plugins/enable')
    def enable_plugin():
        return _set_plugin_state(True)

    @bp.post('/plugins/disable')
    def disable_plugin():
        return _set_plugin_state(False)

    @bp.get('/plugins/health')
    def plugin_health():
        guard = _admin_guard()
        if guard:
            return guard
        plugin_id = str(request.args.get('plugin_id') or '').strip()
        if not plugin_id:
            return _err('plugin_id 必填')
        ok, reason = plugin_manager.health_check(plugin_id)
        return jsonify({'status': 'ok', 'data': {'ok': ok, 'message': reason}})

    def _aliyun_route_meta(route: str) -> Dict[str, Any]:
        names = {
            'facebody': 'VIAPI Facebody 通用云端人脸 1:1 比对',
            'imm': 'IMM 智能媒体管理，配合 OSS 做人脸相似度对比',
            'cloudauth': 'CloudAuth 金融级实人认证、活体、工单和风控',
            'android_aar': 'Android AAR 端侧 SDK，真机本地活体和认证',
        }
        requires = {
            'facebody': ['AccessKey ID/Secret', '地域/Endpoint', '图片 URL 或本地文件'],
            'imm': ['AccessKey ID/Secret', 'ProjectName', '同地域 OSS Bucket/URI'],
            'cloudauth': ['AccessKey ID/Secret', 'SceneId', 'ProductCode', '认证流程配置'],
            'android_aar': ['完整 AAR', '授权/License', '包名和签名', '原生 Capacitor 插件'],
        }
        return {'route': route, 'name': names[route], 'required': requires[route]}

    @bp.get('/cloud-vendors/catalog')
    def cloud_vendor_catalog():
        guard = _guard()
        if guard:
            return guard
        data = []
        for route in ('facebody', 'imm', 'cloudauth', 'android_aar'):
            item = _aliyun_route_meta(route)
            adapter = build_aliyun_adapter(route, {'mock': True})
            ok, message = adapter.check_available()
            item['mock_available'] = ok
            item['mock_message'] = message
            data.append(item)
        return jsonify({'status': 'ok', 'data': {'aliyun': data}})

    @bp.post('/cloud-vendors/aliyun/mock')
    def aliyun_mock_flow():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        route = str(payload.get('route') or 'facebody').strip().lower()
        valid_routes = {'facebody', 'imm', 'cloudauth', 'android_aar'}
        if route not in valid_routes:
            return _err(f'未知阿里云路线: {route}')
        adapter = build_aliyun_adapter(route, {
            'mock': True,
            'project_name': 'mock-project',
            'scene_id': 0,
            'native_bridge_ready': True,
        })
        ok, message = adapter.check_available()
        if not ok:
            return _err(message)
        sample_a = BioSample.image(np.zeros((32, 32, 3), dtype=np.uint8), subject='mock-a')
        sample_b = BioSample.image(np.ones((32, 32, 3), dtype=np.uint8) * 255, subject='mock-b')
        quality_a = adapter.quality(sample_a)
        template_a = adapter.extract(sample_a)
        template_b = adapter.extract(sample_b)
        liveness = adapter.liveness(sample_a)

        def summarize(template):
            return {
                'modality': template.modality,
                'quality': round(float(template.quality), 4),
                'arrays': sorted(template.arrays.keys()),
                'meta': template.meta,
            }

        return jsonify({'status': 'ok', 'data': {
            'route': route,
            'availability': {'ok': ok, 'message': message},
            'quality': quality_a.to_dict(),
            'template_a': summarize(template_a),
            'template_b': summarize(template_b),
            'same_score': round(float(adapter.compare(template_a, template_a)), 4),
            'different_score': round(float(adapter.compare(template_a, template_b)), 4),
            'liveness': liveness.to_dict(),
        }})

    @bp.post('/templates/import')
    def import_standard_template():
        guard = _admin_guard()
        if guard:
            return guard
        upload = request.files.get('template')
        if upload is None or not upload.filename:
            return _err('template 压缩包必填')
        import shutil
        from biometrics.plugins import archive as _archive
        tmp = None
        try:
            raw = upload.stream.read(_archive.MAX_ARCHIVE_BYTES + 1)
            if len(raw) > _archive.MAX_ARCHIVE_BYTES:
                return _err('压缩包超过允许的大小上限', 413)
            tmp, template_root = _archive.safe_extract_zip(raw, 'template.toml')
            result = import_template_package(template_root, store, capture_repo)
        except Exception as exc:
            return _err(str(exc), 400)
        finally:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
        return jsonify({'status': 'ok', 'data': result.to_dict()})

    @bp.delete('/subjects/<path:subject>')
    def delete_subject(subject: str):
        guard = _guard()
        if guard:
            return guard
        perm = _subject_write_guard(subject, block_self=True)
        if perm:
            return perm
        if subject == 'admin':
            return _err('禁止删除内置超级管理员 admin', 403)
        from web_admin import feature_ops
        code, res = feature_ops.run_action(
            _fctx_bio(), 'purge_subjects', {'subjects': [subject]},
            _actor_for_ops(), proxy_if_edge=True)
        if code != 200 or not res.get('ok'):
            return _err(str(res.get('message') or '删除失败'), int(code or 500))
        return jsonify({'status': 'ok', 'data': {'deleted': int(res.get('templates_deleted') or res.get('count') or 0)}})

    @bp.get('/stats')
    def stats():
        guard = _guard()
        if guard:
            return guard
        return jsonify({'status': 'ok', 'data': store.stats()})

    @bp.post('/quality')
    def quality():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        modality = str(payload.get('modality') or '').strip()
        if modality in FACE_MODALITIES:
            return _err('人脸质量由 /faces 体系评估', 409)
        if modality not in {s['name'] for s in registry.specs(with_availability=False)}:
            return _err(f'未知模态: {modality}')
        sample = _build_sample(modality, payload)
        if sample is None:
            return _err('缺少可解析的样本')
        try:
            report = registry.resolve(modality).quality(sample)
        except Exception as exc:
            return _err(f'质量评估失败: {exc}')
        return jsonify({'status': 'ok', 'data': report.to_dict()})

    @bp.post('/enroll')
    def enroll():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        modality = str(payload.get('modality') or '').strip()
        if not subject:
            return _err('缺少 subject')
        perm = _subject_write_guard(subject)
        if perm:
            return perm
        if modality in FACE_MODALITIES:
            return _err('人脸请在 Web「人脸管理」或边缘端注册', 409)
        if modality == 'nfc':
            # 防伪造加密绑定：普通 /enroll 只处理纯卡号（uid）模式；加密卡必须走读卡器现场读写的 /nfc/sector/bind。
            # 同时即使已有加密卡槽位，纯卡号绑定也会被 nfc.enroll_nfc_card 以 409 拒绝降级。
            req_mode = str(payload.get('security_mode') or 'uid').strip().lower()
            if req_mode != 'uid' or payload.get('_card_secret'):
                return _err('普通 /enroll 仅支持普通卡号绑定（security_mode="uid"）。扇区密钥加密卡绑定必须通过本机 PC/SC 或 PN532 读卡器现场写入卡内随机密钥，请使用「加密卡绑定」（/nfc/sector/bind）', 400)
            label = str(payload.get('card_label') or payload.get('label') or '').strip()[:40]
            sample = mfa_mod.sample_from_payload_for_factor('nfc', payload)
            if sample is None:
                return _err('缺少有效 NFC 卡号（uid 字段，需为非全零的 4~10 字节十六进制）', 400)
            raw_nfc = json.dumps({'uid': sample.data['uid'], 'source': 'web_enroll'},
                                 ensure_ascii=False).encode('utf-8')
            from web_admin import feature_ops as _fops_nfc
            out = _fops_nfc.bind_nfc_card_direct(
                _fctx_bio(), str(session.get('user') or 'admin'), subject, [sample], raw_nfc,
                card_label=label,
                capture_meta={'source': 'web_biometric_api', 'operator': str(session.get('user') or 'admin')},
                require_capture=True, security_mode='uid',
                device_scope=payload.get('device_scope'),
                bound_devices=payload.get('bound_devices'),
            )
            if not out['ok']:
                code = int(out['code'])
                if out.get('payload') is not None:
                    body = dict(out['payload'])
                    data_d = body.get('data') if isinstance(body.get('data'), dict) else {}
                    if 'error' not in body:
                        issues = data_d.get('issues') or []
                        body['error'] = out.get('error') or '；'.join(str(x) for x in issues if x) or '卡片绑定未通过'
                    elif not body.get('error') and out.get('error'):
                        body['error'] = out['error']
                    return jsonify(body), code
                return _err(out.get('error') or 'NFC 卡绑定失败', code)
            resp_payload = dict(out['payload'])
            data_part = dict(resp_payload.get('data') or {})
            det_d = out.get('detail') or {}
            data_part['replaced_count'] = int(det_d.get('replaced_count') or 0)
            data_part['one_card_per_subject'] = True
            data_part['nfc_cards'] = nfc_mod.list_nfc_cards(store, subject)
            resp_payload['data'] = data_part
            return jsonify(resp_payload), int(out['code'])
        if modality not in {s['name'] for s in registry.specs(with_availability=False)}:
            return _err(f'未知模态: {modality}')
        device_id = str(payload.get('device_id') or 'WEB')
        inner_payload = payload.get('payload') if isinstance(payload.get('payload'), dict) else payload
        samples_list = None
        if modality == 'signature' and isinstance(inner_payload.get('channels'), dict):
            # 先完整校验分通道校准 bundle，全部通过后再原子写入；失败绝不改动已有模板
            try:
                samples_list, _ = validate_and_build_signature_bundle(inner_payload, config_manager)
            except ValueError as exc:
                return _err(str(exc), 400)
            sample = samples_list[0]
        elif modality == 'voiceprint' and isinstance(payload.get('audio_list'), list) and payload['audio_list']:
            # 多段朗读一次聚合录入（声学统计更稳），原始加密样本保留第一段 WAV
            samples_list = []
            from biometrics.engines.audio_utils import read_wav as _rw
            for b64item in payload['audio_list'][:6]:
                s = str(b64item or '')
                if not s:
                    continue
                raw_w = base64.b64decode(s.split(',', 1)[-1])
                w, sr = _rw(raw_w)
                samples_list.append(BioSample.audio(w, sr))
            if not samples_list:
                return _err('audio_list 中没有可解码的 WAV 样本')
            sample = samples_list[0]
        elif modality == 'signature' and isinstance(payload.get('signature_list'), list) and payload['signature_list']:
            # 多次签名多样本聚合录入
            samples_list = []
            for sp_item in payload['signature_list'][:6]:
                if isinstance(sp_item, dict) and (sp_item.get('strokes') or sp_item.get('image_base64')):
                    try:
                        samples_list.append(sample_from_signature_dict(dict(sp_item)))
                    except ValueError as exc:
                        return _err(f'签名样本格式无效: {exc}')
            if not samples_list:
                return _err('signature_list 中没有有效签名样本')
            sample = samples_list[0]
        else:
            sample = _build_sample(modality, payload)
            if sample is None:
                return _err('缺少可解析的样本')
            samples_list = [sample]
        finger_slot = ''
        if modality == 'fingerprint':
            try:
                finger_slot = normalize_finger_slot(payload.get('finger_slot'), default=DEFAULT_FINGER_SLOT)
            except ValueError as exc:
                return _err(str(exc), 400)
            for smp in samples_list:
                smp.meta['finger_slot'] = finger_slot
        raw_source = _raw_source_bytes(inner_payload if isinstance(inner_payload, dict) else payload)
        if raw_source is None and modality == 'voiceprint' and payload.get('audio_list'):
            raw_source = base64.b64decode(str(payload['audio_list'][0]).split(',', 1)[-1])
        if raw_source is None:
            return _err('原始采集样本缺失，拒绝完成注册', 400)
        # 原子注册：模板入库与加密原始样本落盘任一步失败，均回滚到写入前状态（不留残留模板或脏版本）
        image_mime = _source_mime(payload, modality)
        if modality == 'signature' and payload.get('image_base64'):
            # 动态笔画签名以 JSON 提交时，原始样本优先保存可视化 PNG 快照，落盘 MIME 与之保持一致
            image_mime = 'image/png'
        try:
            min_q = max(0.45, float(payload.get('min_quality') or 0.45))
        except Exception:
            min_q = 0.45
        out = enroll_with_capture(
            service, store, capture_repo, subject, modality, samples_list, raw_source,
            device_id=device_id, image_mime=image_mime,
            min_quality=min_q,
            replace_lower_quality=bool(payload.get('replace_lower_quality', True)),
            capture_meta={'source': 'web_biometric_api', **({'finger_slot': finger_slot} if finger_slot else {})},
            require_capture=True,
        )
        if out['code'] in (500, 400) and out['payload'] is None:
            return _err(out['error'], int(out['code']))
        if not out['ok'] and out.get('payload') is not None:
            body = dict(out['payload'])
            if 'error' not in body:
                data_d = body.get('data') if isinstance(body.get('data'), dict) else {}
                issues = data_d.get('issues') or []
                body['error'] = out.get('error') or '；'.join(str(x) for x in issues if x) or str(
                    data_d.get('reason') or data_d.get('message') or '样本质量或模板校验未通过')
            return jsonify(body), int(out['code'])
        if out.get('ok'):
            # 与 /api/features/enroll 一致：录入成功写入 bio_sync_outbox，经后台双向同步下发/上报云端与边缘
            try:
                from web_admin import feature_ops as _fops_enr
                _fops_enr.sync_after_enroll(_fctx_bio(), subject, [modality])
            except Exception:
                pass
        return jsonify(out['payload']), int(out['code'])

    @bp.post('/verify')
    def verify():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        modality = str(payload.get('modality') or '').strip()
        if modality in FACE_MODALITIES:
            return _err('人脸 1:N 请使用现有 /face_compare 接口', 409)
        if modality not in {s['name'] for s in registry.specs(with_availability=False)}:
            return _err(f'未知模态: {modality}')
        sample = _build_sample(modality, payload)
        if sample is None:
            return _err('缺少可解析的样本')
        device_id = str(payload.get('device_id') or 'WEB')
        if _rate_limited('verify1n', modality, per_subject_limit=60, per_ip_limit=120):
            return _err('核验请求过于频繁，请稍后再试', 429)
        try:
            engine = registry.resolve(modality)
            server_th = float(getattr(engine, 'threshold', 0.5) or 0.5)
            if modality == 'signature':
                server_th = float(signature_calibration_settings(config_manager)['threshold'])
            elif modality == 'voiceprint':
                server_th = float(mfa_mod.voice_settings(config_manager)['voice_threshold'])
        except Exception:
            server_th = None
        try:
            client_th = float(payload['threshold']) if payload.get('threshold') not in (None, '') else None
        except Exception:
            return _err('threshold 必须为数值', 400)
        # 阈值不得低于服务端标定阈值，防客户端传极低阈值伪造“通过”
        eff_th = max(server_th, client_th) if (server_th is not None and client_th is not None) else (
            client_th if client_th is not None else None)
        live = bool(sample.kind == 'strokes') if modality == 'signature' else (
            bool(mfa_mod.voice_settings(config_manager)['voice_liveness']) if modality == 'voiceprint' else False)
        try:
            out = service.verify_1n(modality, sample, device_id=device_id,
                                    threshold=eff_th, require_liveness=live)
            if modality == 'signature':
                out['results'] = [out['match']] if isinstance(out.get('match'), dict) else []
        except Exception as exc:
            return _err(f'验证失败: {exc}', 500)
        resp = {'status': 'ok', 'data': out}
        if modality == 'signature':
            resp['passed'] = out.get('passed')
            resp['match'] = out.get('match')
        return jsonify(resp)

    @bp.post('/signature/calibrate')
    def signature_calibrate():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        channel = canonical_input_type(payload.get('channel'))
        settings = signature_calibration_settings(config_manager)
        try:
            raw_existing = payload.get('existing') or []
            if not isinstance(raw_existing, list) or len(raw_existing) > 3:
                raise ValueError('existing 为已有基准样本列表（最多 3 个）')
            existing = [sample_from_signature_dict(x) for x in raw_existing]
            cand_raw = payload.get('candidate')
            if cand_raw is None:
                raise ValueError('缺少待校准的 candidate 样本')
            candidate = sample_from_signature_dict(cand_raw)
        except ValueError as exc:
            return _err(str(exc), 400)
        policy = payload.get('policy') or settings['policy']
        out = evaluate_signature_candidate(
            service.registry.resolve('signature'), channel, existing, candidate,
            policy=policy, config_manager=config_manager)
        out['status'] = 'ok' if out.get('ok') else 'error'
        out['limits'] = {
            'max_per_channel': 3,
            'stable_score': settings['stable_score'],
            'single_quality': settings['single_quality'],
        }
        return jsonify(out), (200 if out.get('ok') else 400)

    @bp.post('/signature/style-check')
    def signature_style_check():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        session_user = str(session.get('user') or '') if session.get('logged_in') else ''
        has_session = bool(session.get('logged_in'))
        is_admin_caller = (session_user == 'admin') if has_session else True
        target_subject = str(payload.get('subject') or session_user).strip()
        if not target_subject:
            return _err('缺少 subject', 400)
        if has_session and not is_admin_caller and target_subject != session_user:
            return _err('普通会话只能校对本人的签名风格', 403)

        device_id = str(payload.get('device_id') or '').strip()
        entries = []
        try:
            rows = store.gallery('signature', device_id or None, backend='model')
            entries = [t for subj, t in rows if subj == target_subject]
            if not entries:
                rows_all = store.gallery('signature', None, backend='model')
                entries = [t for subj, t in rows_all if subj == target_subject]
        except Exception:
            entries = []
        if not entries:
            return _err(f'{target_subject} 尚未录入签名基准模板', 404)

        sample_payload = payload.get('sample') if isinstance(payload.get('sample'), dict) else payload
        try:
            sample = sample_from_signature_dict(sample_payload)
        except ValueError as exc:
            return _err(str(exc), 400)

        base_engine = service.registry.resolve('signature')
        seen_e = set()
        while hasattr(base_engine, 'model') and id(base_engine) not in seen_e:
            seen_e.add(id(base_engine))
            base_engine = base_engine.model
        qr = base_engine.quality(sample)
        settings = signature_calibration_settings(config_manager)
        threshold = float(payload['threshold']) if payload.get('threshold') else settings['threshold']
        ref_t = entries[0]
        try:
            comparison = base_engine.compare_detail(base_engine.extract(sample), ref_t)
        except Exception as exc:
            return _err(f'签名特征提取失败: {exc}', 400)
        score = float(comparison['score'])
        eff_th = float(threshold)
        if hasattr(base_engine, 'personal_threshold'):
            eff_th = float(base_engine.personal_threshold(
                ref_t, base_threshold=threshold,
                allow_relax=not comparison.get('cross_channel')))
        passed = bool(qr.passed and score >= eff_th)
        feedback = list(comparison.get('feedback') or [])
        if not qr.passed:
            feedback = list(qr.issues or []) + feedback
        reference = reference_traces_for_match(base_engine, ref_t, sample, comparison)
        return jsonify({
            'status': 'ok', 'ok': True, 'passed': passed,
            'subject': target_subject,
            'score': round(score, 4), 'threshold': round(eff_th, 4),
            'base_threshold': round(threshold, 4),
            'quality': qr.to_dict(),
            'comparison': comparison,
            'feedback': feedback,
            'reference': reference,
            'channel_label': CHANNEL_LABELS.get(comparison.get('matched_channel'), '跨通道 / 通用'),
            'disclaimer': '风格校对衡量与本人已录基准的字形、笔序与节奏一致性，不等同于司法笔迹鉴定；参考叠影来自已录入加密模板。',
        })

    # ------------------------------------------------------------------
    # 多因子认证（MFA）、声纹随机口令挑战与阈值校准
    # ------------------------------------------------------------------
    policy_store = mfa_mod.PolicyStore(store)
    import secrets
    import time

    _issued_challenges: Dict[str, Dict[str, Any]] = {}
    _challenge_lock = threading.Lock()
    # 加密 NFC 卡一次性挑战存储（蓝图闭包独立实例，TTL + 原子单次消费 + 上限淘汰）
    nfc_challenge_store = nfc_crypto.NfcChallengeStore(max_entries=2048)

    # 核验/口令申领接口进程内滑动窗口限流（闭包内独立实例，避免多测试或多蓝图共享污染）
    _rate_lock = threading.Lock()
    _rate_buckets: Dict[str, list] = {}

    def _rate_limited(scope: str, subject: str = '', per_subject_limit: int = 30,
                      per_ip_limit: int = 120, window: float = 60.0) -> bool:
        now = time.time()
        ip = str(request.remote_addr or 'unknown')
        subj = str(subject or '')[:80]
        checks = [
            (f'{scope}:s:{ip}:{subj}', int(per_subject_limit)),
            (f'{scope}:ip:{ip}', int(per_ip_limit)),
        ]
        with _rate_lock:
            if len(_rate_buckets) > 8000:
                stale = [k for k, v in _rate_buckets.items() if not v or now - v[-1] >= window]
                for k in stale[:2000]:
                    _rate_buckets.pop(k, None)
            lists = []
            limited = False
            for k, lim in checks:
                lst = [t for t in _rate_buckets.get(k, []) if now - t < window]
                if len(lst) >= lim:
                    limited = True
                lists.append((k, lst))
            if limited:
                for k, lst in lists:
                    _rate_buckets[k] = lst
                return True
            for k, lst in lists:
                lst.append(now)
                _rate_buckets[k] = lst
            return False

    def _is_admin_call() -> bool:
        if session.get('logged_in'):
            return str(session.get('user') or '') == 'admin'
        try:
            web = config_manager.get_web_admin_config() or {}
        except Exception:
            web = {}
        token = str(web.get('token') or '')
        auth = request.headers.get('Authorization', '')
        provided = auth.replace('Bearer ', '').strip() if auth else request.headers.get('X-Auth-Token', '')
        if not token or not provided:
            return False
        if token.startswith('pbkdf2_sha256$'):
            try:
                from web_admin import admin_security
                return bool(admin_security.verify_password(str(provided), token))
            except Exception:
                return False
        return bool(hmac.compare_digest(str(provided).encode('utf-8'), str(token).encode('utf-8')))

    def _admin_guard():
        guard = _guard()
        if guard:
            return guard
        if not _is_admin_call():
            return _err('仅管理员可修改认证因子策略或阈值参数', 403)
        return None

    def _policy_subject_guard(subject: str):
        """策略 / NFC 解绑权限：超管或 Bearer Token 全权；普通管理员可维护本人和普通员工；
        普通非管理员会话不能自行调整认证策略或解绑门禁卡（防自助降低认证等级）；
        非超管不能改超管 admin 或同级管理员。"""
        g = _guard()
        if g:
            return g
        if _is_admin_call():
            return None
        cur = str(session.get('user') or '').strip()
        is_mgr = False
        try:
            from web_admin.admin_roles import get_role as _get_role
            is_mgr = bool(_get_role(str(base), cur))
        except Exception:
            is_mgr = False
        if not is_mgr:
            return _err('仅管理员可配置认证策略或解绑 NFC 门禁卡', 403)
        return _subject_write_guard(str(subject or '').strip())

    def _consume_challenge(challenge_id: str, subject: str = '') -> Tuple[Optional[str], str]:
        cid = str(challenge_id or '').strip()
        if not cid:
            return None, '缺少 challenge_id（请先请求下发随机口令）'
        now = time.time()
        with _challenge_lock:
            for k in [k for k, v in _issued_challenges.items() if float(v['expires']) < now]:
                _issued_challenges.pop(k, None)
            rec = _issued_challenges.get(cid)
            if rec is None:
                return None, '随机口令不存在、已过期或已使用，请重新下发新口令'
            # 先校验主体归属、匹配后才 pop 消费：防止他人故意用错 subject 把受害者的有效口令提前烧掉；
            # 同时禁止空 subject 申领的口令消费给任意人员
            rec_subj = str(rec.get('subject') or '').strip()
            want_subj = str(subject or '').strip()
            if not rec_subj or not want_subj or rec_subj != want_subj:
                if rec_subj and want_subj and rec_subj != want_subj:
                    return None, '该随机口令绑定的是其他人员，请重新下发'
                return None, '随机口令未绑定当前人员，请重新下发后再试'
            _issued_challenges.pop(cid, None)
        return str(rec['digits']), ''

    @bp.get('/factors')
    def mfa_factors():
        guard = _guard()
        if guard:
            return guard
        subject = str(request.args.get('subject') or '').strip() or None
        context = str(request.args.get('context') or 'web').strip()
        if context not in ('web', 'edge'):
            context = 'web'
        try:
            cat = mfa_mod.factor_catalog(store, subject, context=context,
                                         registry=registry, config_manager=config_manager)
        except Exception as exc:
            return _err(f'读取因子可用性失败: {exc}', 500)
        # 同时给出「本机边缘端硬件」快照（节点枚举，不占摄像头），供 Web 端策略勾选徽标展示
        edge_hw = {}
        try:
            from biometrics.hardware import edge_hardware_capability_bundle
            eb = edge_hardware_capability_bundle(config_manager, registry, light=True)
            ehw = eb.get('hardware') or {}
            edge_cat = mfa_mod.factor_catalog(store, subject, context='edge',
                                              registry=registry, config_manager=config_manager)
            edge_hw = {
                'camera': bool((ehw.get('camera') or {}).get('ok')),
                'microphone': bool((ehw.get('microphone') or {}).get('ok')),
                'microphone_detail': str((ehw.get('microphone') or {}).get('detail') or ''),
                'speaker': bool((ehw.get('speaker') or {}).get('ok')),
                'touch_panel': bool((ehw.get('touch_panel') or {}).get('ok')),
                'nfc_auto_reader': bool((ehw.get('nfc') or {}).get('ok')),
                'fingerprint': bool((ehw.get('fingerprint') or {}).get('ok')),
                'fingerprint_detail': str((ehw.get('fingerprint') or {}).get('detail') or ''),
                'hostname': str((eb.get('host_info') or {}).get('hostname') or ''),
                'platform_model': str((eb.get('host_info') or {}).get('model') or ''),
                'host_info': eb.get('host_info') or {},
                'platform_system': str((eb.get('platform') or {}).get('system') or ''),
                'edge_selectable': {
                    x['key']: bool(x.get('selectable') and x.get('hardware_ok')) for x in edge_cat
                },
                'edge_notes': {
                    x['key']: str(x.get('hardware_detail') or x.get('note') or '') for x in edge_cat
                },
            }
        except Exception:
            edge_hw = {}
        pol = policy_store.get(subject) if subject else None
        return jsonify({
            'status': 'ok',
            'data': {
                'factors': cat,
                'policy': pol,
                'voice_settings': mfa_mod.voice_settings(config_manager),
                'context': context,
                'edge_hardware': edge_hw,
            },
        })

    @bp.get('/mfa/people')
    def mfa_people():
        guard = _guard()
        if guard:
            return guard
        subjects = set()
        try:
            subjects.update(str(s) for s in (store.subjects() or []))
        except Exception:
            pass
        pol_map = {}
        for p in policy_store.list_all():
            pol_map[p['subject']] = p
            subjects.add(p['subject'])
        # 补充人脸库中已有的人员（人脸存在 MySQL/SQLite db_manager，通过可选 provider 注入）
        face_people_fn = getattr(bp, 'face_subjects_provider', None)
        if callable(face_people_fn):
            try:
                subjects.update(str(s) for s in (face_people_fn() or []))
            except Exception:
                pass
        # Web 登录二次验证（TOTP）绑定对象是管理员登录账号：内置 admin + 管理员名单中的账号
        # 即使尚未录入任何生物模板/门禁策略，也必须能在选择列表中出现。
        admin_accounts = {'admin'}
        try:
            from web_admin.admin_roles import load_roles as _load_roles
            admin_accounts.update(str(n) for n in (_load_roles(str(base)).keys()))
        except Exception:
            pass
        subjects.update(admin_accounts)
        items = []
        for s in sorted(subjects):
            pol = pol_map.get(s)
            is_admin_acct = s in admin_accounts
            items.append({
                'subject': s,
                'policy': pol,
                'admin_account': bool(is_admin_acct),
                'mode_label': (('多因子：' + str(pol.get('expr_text') or '')) if pol.get('expr_text') else
                               f"多因子（{'全部通过' if pol['rule'] == 'all' else '任一通过'}）：{len(pol['factors'])} 项")
                               if pol and pol.get('enabled') and pol.get('factors') else
                               ('管理员登录账号' if is_admin_acct else '默认（人脸单因子）'),
            })
        return jsonify({'status': 'ok', 'data': items})

    @bp.get('/fingerprint/slots')
    def fingerprint_slots():
        guard = _guard()
        if guard:
            return guard
        subject = str(request.args.get('subject') or '').strip()
        if not subject:
            return _err('缺少 subject', 400)
        return jsonify({'status': 'ok', 'data': {
            'subject': subject,
            'slots': store.finger_slots(subject),
            'slot_labels': FINGER_SLOT_LABELS,
        }})

    @bp.get('/fingerprint/capability')
    def fingerprint_capability():
        """当前 Web 服务所在主机是否可现场采集指纹（供「添加特征」模态显示是否可用）。"""
        guard = _guard()
        if guard:
            return guard
        try:
            from biometrics.hardware import fingerprint_live_status
            live_ok, live_why = fingerprint_live_status(config_manager)
        except Exception as exc:
            live_ok, live_why = False, f'检测指纹采集器失败：{exc}'
        can_admin = _is_admin_call()
        if not live_ok:
            code, reason = 'no_hardware', str(live_why or '未检测到指纹采集器')
        elif not can_admin:
            code, reason = 'no_admin', '当前 Web 服务已连接指纹采集器，但仅内置管理员 admin 可调用现场采集'
        else:
            code, reason = 'ok', ''
        return jsonify({'status': 'ok', 'data': {
            'available': bool(live_ok and can_admin),
            'hardware_online': bool(live_ok),
            'code': code,
            'reason': reason,
        }})

    @bp.post('/fingerprint/live-capture')
    def fingerprint_live_capture():
        """Web 管理端触发「Web 服务所在主机」的指纹采集器现场采集一帧。

        浏览器无法直接访问 USB 采集器；当 Web 服务运行在接有 Live 20R（或拔插式注册表中
        其它指纹采集器）的边缘机/本机时，由服务端阻塞等待手指按压（最长 timeout_sec 秒），
        返回 PNG data URL 供前端预览，再走既有 /api/biometrics/enroll 原子入库。
        仅管理员可调用；同一时刻只允许一个采集请求，防并发抢占采集器。
        """
        guard = _admin_guard()
        if guard:
            return guard
        payload = _payload()
        raw_timeout = payload.get('timeout_sec', payload.get('timeout', 15))
        try:
            timeout_sec = float(raw_timeout)
        except (TypeError, ValueError):
            return _err('timeout_sec 必须为数值', 400)
        timeout_sec = max(5.0, min(30.0, timeout_sec))
        if _rate_limited('fp_live_capture', '', per_subject_limit=30, per_ip_limit=60):
            return _err('指纹采集请求过于频繁，请稍后再试', 429)
        from biometrics.hardware import fingerprint_live_status
        try:
            live_ok, live_why = fingerprint_live_status(config_manager)
        except Exception as exc:
            return _err(f'检测指纹采集器失败：{exc}', 500)
        if not live_ok:
            return _err(
                '当前 Web 服务所在主机没有可用的指纹采集器：' + str(live_why or '未检测到设备') +
                '。浏览器本身不能直接读取 USB 指纹仪；请到连接了采集器的树莓派/边缘终端的「人员与模板 → 录入指纹」，'
                '或打开树莓派本机 Web 管理端的「指纹现场录入」操作。', 409)
        if not fp_capture_lock.acquire(blocking=False):
            return _err('指纹采集器正被另一请求占用，请稍候再试', 409)
        try:
            from biometrics.fingerprint_capture import capture_fingerprint
            res = capture_fingerprint(timeout=timeout_sec)
        except Exception as exc:
            return _err(f'指纹采集异常：{exc}', 500)
        finally:
            fp_capture_lock.release()
        if not isinstance(res, dict) or not res.get('ok'):
            err = str((res or {}).get('error') or '指纹采集失败') if isinstance(res, dict) else '指纹采集失败'
            return _err(err, 400)
        img = res.get('image')
        if img is None:
            return _err('指纹采集结果缺少图像', 500)
        try:
            import cv2
            img_arr = np.asarray(img)
            ok_png, buf = cv2.imencode('.png', img_arr)
        except Exception as exc:
            return _err(f'指纹图像编码失败：{exc}', 500)
        if not ok_png:
            return _err('指纹图像编码失败', 500)
        b64 = 'data:image/png;base64,' + base64.b64encode(buf.tobytes()).decode('ascii')
        h, w = (int(img_arr.shape[0]), int(img_arr.shape[1])) if img_arr.ndim >= 2 else (0, 0)
        return jsonify({'status': 'ok', 'data': {
            'image_base64': b64,
            'width': int(res.get('width') or w),
            'height': int(res.get('height') or h),
            'quality': int(res.get('quality') or 0),
            'template_len': int(res.get('template_len') or 0),
            'timeout_sec': timeout_sec,
        }})

    @bp.get('/nfc/cards')
    def nfc_cards_list():
        guard = _guard()
        if guard:
            return guard
        subject = str(request.args.get('subject') or '').strip()
        if not subject:
            return _err('缺少 subject')
        return jsonify({'status': 'ok', 'data': nfc_mod.list_nfc_cards(store, subject)})

    @bp.post('/nfc/cards/delete')
    def nfc_card_delete():
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        guard = _policy_subject_guard(subject)
        if guard:
            return guard
        device_id = str(payload.get('device_id') or '').strip()
        if not subject or not device_id:
            return _err('缺少 subject 或 device_id')
        from web_admin import feature_ops
        code, res = feature_ops.run_action(
            _fctx_bio(), 'nfc_unbind',
            {'subject': subject, 'device_id': device_id},
            _actor_for_ops(), proxy_if_edge=True)
        if code != 200 or not res.get('ok'):
            return _err(str(res.get('message') or '未找到该人员的对应 NFC 卡绑定（或卡槽标识无效）'), int(code or 404))
        return jsonify({'status': 'ok', 'data': {
            'deleted': True, 'subject': subject,
            'nfc_cards': nfc_mod.list_nfc_cards(store, subject),
        }})

    def _is_admin_login_subject(subject: str) -> bool:
        """TOTP 仅用于云端 Web 管理后台登录二次验证，绑定对象必须是管理员登录账号。"""
        s = str(subject or '').strip()
        if not s:
            return False
        if s == 'admin':
            return True
        try:
            from web_admin.admin_roles import get_role
            return bool(get_role(str(base), s))
        except Exception:
            return False

    @bp.get('/totp/status')
    def totp_status():
        guard = _guard()
        if guard:
            return guard
        subject = str(request.args.get('subject') or '').strip()
        if not subject:
            return _err('缺少 subject')
        try:
            st = totp_mod.status(store, subject)
        except Exception as exc:
            return _err(f'读取动态码状态失败: {exc}', 500)
        return jsonify({'status': 'ok', 'data': st})

    @bp.post('/totp/begin')
    def totp_begin():
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        guard = _policy_subject_guard(subject)
        if guard:
            return guard
        if not subject:
            return _err('缺少 subject')
        if len(subject) > 64:
            return _err('subject 过长')
        if not _is_admin_login_subject(subject):
            return _err('动态码 2FA 仅用于云端 Web 管理后台登录，请选择管理员登录账号', 400)
        try:
            if _rate_limited('totp_begin', subject, per_subject_limit=20, per_ip_limit=60):
                return _err('动态码绑定请求过于频繁，请稍后再试', 429)
        except NameError:
            pass
        label = str(payload.get('label') or '').strip()[:64]
        try:
            data = totp_mod.begin_enroll(store, subject, label=label)
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception as exc:
            logger.warning('动态码绑定二维码生成失败: %s', exc)
            return _err(f'生成动态码绑定二维码失败（请确认服务端已安装 qrcode）: {exc}', 500)
        # 仅返回扫码/手动录入所需材料，绝不写日志或回传内部加密数据
        return jsonify({'status': 'ok', 'data': data})

    @bp.post('/totp/confirm')
    def totp_confirm():
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        guard = _policy_subject_guard(subject)
        if guard:
            return guard
        if not subject:
            return _err('缺少 subject')
        if not _is_admin_login_subject(subject):
            return _err('动态码 2FA 仅用于云端 Web 管理后台登录，请选择管理员登录账号', 400)
        code = str(payload.get('code') or '').strip()
        try:
            if _rate_limited('totp_confirm', subject, per_subject_limit=10, per_ip_limit=30):
                return _err('动态码确认过于频繁，请稍后再试', 429)
        except NameError:
            pass
        try:
            out = totp_mod.confirm_enroll(store, subject, code)
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception as exc:
            logger.warning('动态码确认失败: %s', exc)
            return _err('动态码确认失败，请稍后重试', 500)
        if not out.get('ok'):
            return jsonify({'status': 'error', 'error': out.get('reason') or '动态码验证失败',
                            'data': {k: v for k, v in out.items() if k not in ('ok', 'reason')}}), 400
        try:
            from web_admin import feature_ops as _fops_totp
            _fops_totp.sync_after_totp(_fctx_bio(), subject)
        except Exception as exc:  # noqa: BLE001
            logger.warning('动态码已绑定，但写入同步队列失败: %s', exc)
        try:
            _fctx_bio().audit(_actor_for_ops(), 'totp_bind', subject, '绑定动态码 2FA 身份验证器')
        except Exception:
            pass
        return jsonify({'status': 'ok', 'data': out.get('status') or totp_mod.status(store, subject)})

    @bp.post('/totp/delete')
    def totp_delete():
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        guard = _policy_subject_guard(subject)
        if guard:
            return guard
        if not subject:
            return _err('缺少 subject')
        try:
            removed = totp_mod.unbind(store, subject)
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception as exc:
            logger.warning('动态码解绑失败: %s', exc)
            return _err('解绑动态码失败，请稍后重试', 500)
        if removed:
            try:
                from web_admin import feature_ops as _fops_totp
                _fops_totp.sync_after_totp(_fctx_bio(), subject, deleted=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning('动态码已解绑，但写入同步队列失败: %s', exc)
            try:
                _fctx_bio().audit(_actor_for_ops(), 'totp_unbind', subject, '解绑动态码 2FA 身份验证器')
            except Exception:
                pass
        return jsonify({'status': 'ok', 'data': {'subject': subject, 'deleted': bool(removed),
                                                 'totp': totp_mod.status(store, subject)}})

    @bp.get('/nfc/readers')
    def nfc_readers_probe():
        guard = _admin_guard()
        if guard:
            return guard
        try:
            info = nfc_reader.probe_nfc(config_manager)
        except Exception as exc:
            return _err(f'NFC 硬件探测失败: {exc}', 500)
        return jsonify({'status': 'ok', 'data': info})

    @bp.post('/nfc/read')
    def nfc_read_card():
        guard = _admin_guard()
        if guard:
            return guard
        payload = _payload()
        try:
            timeout_sec = min(max(float(payload.get('timeout_sec', 8) or 8), 0.0), 20.0)
        except Exception:
            timeout_sec = 8.0
        backend = payload.get('backend')
        backend = str(backend).strip() if backend else None
        if backend and backend not in ('auto', 'pcsc', 'pn532_uart'):
            return _err('backend 只能是 auto / pcsc / pn532_uart')
        port = payload.get('port')
        port = str(port).strip()[:64] if port else None
        r = nfc_reader.read_card_once(timeout_sec=timeout_sec, config_manager=config_manager,
                                      backend=backend, port=port)
        data = dict(r or {})
        data.pop('ok', None)
        ok_flag = bool((r or {}).get('ok'))
        if data.get('uid'):
            data['masked_uid'] = nfc_reader.mask_uid(str(data['uid']))
        # 超时/未感应到卡片属于正常业务结果，返回 HTTP 200 由 data.ok 区分，避免前端弹通用请求错误
        return jsonify({'status': 'ok', 'data': dict(data, ok=ok_flag)})

    # ------------------------------------------------------------------
    # NFC 扇区密钥加密（卡内随机密钥 HMAC 挑战应答防复制/防重放）
    # 安全铁律：HTTP 请求体绝不接受客户端提交 card_secret / sector_key_hex 作为绑定或核验凭据；
    # sector_key_hex 只能由超管写入服务器配置（或运维写 ini/环境变量），且任何接口响应都不回显密钥本身。
    # ------------------------------------------------------------------
    def _nfc_reader_overrides(payload: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], float]:
        backend = payload.get('backend')
        backend = str(backend).strip() if backend else None
        if backend and backend not in ('auto', 'pcsc', 'pn532_uart'):
            raise ValueError('backend 只能是 auto / pcsc / pn532_uart')
        port = payload.get('port')
        port = str(port).strip()[:64] if port else None
        try:
            timeout_sec = min(max(float(payload.get('timeout_sec', 10) or 10), 1.0), 20.0)
        except Exception:
            timeout_sec = 10.0
        return backend, port, timeout_sec

    @bp.get('/nfc/sector/config')
    def nfc_sector_config_get():
        guard = _guard()
        if guard:
            return guard
        pub = nfc_crypto.public_sector_config(config_manager)
        try:
            info = nfc_reader.probe_nfc_cached(config_manager) or {}
        except Exception:
            info = {}
        pcsc_ok = bool((info.get('pcsc') or {}).get('ok'))
        uart_cfg = bool((info.get('uart') or {}).get('configured'))
        reader_pub = {
            'ok': bool(pcsc_ok or uart_cfg),
            'mode': str(info.get('default_backend') or 'auto'),
            'pcsc_ok': pcsc_ok,
            'uart_configured': uart_cfg,
            'supports_sector_auth': bool(pcsc_ok or uart_cfg),
            'detail': str(info.get('summary') or '')[:240],
        }
        pub['reader'] = reader_pub
        pub['note'] = '加密卡仍需与生物特征或声纹数字口令组成 all 辅助因子，禁止单独放行或进 any'
        return jsonify({'status': 'ok', 'data': pub})

    @bp.post('/nfc/sector/config')
    def nfc_sector_config_save():
        guard = _admin_guard()
        if guard:
            return guard
        if _rate_limited('nfc_cfg_save', '', per_subject_limit=30, per_ip_limit=60):
            return _err('保存扇区密钥配置过于频繁，请稍后再试', 429)
        payload = _payload()
        cur = nfc_crypto.sector_key_config(config_manager)
        values: Dict[str, str] = {}
        try:
            if payload.get('clear_key'):
                values['sector_key_hex'] = ''
            elif payload.get('sector_key_hex') is not None and str(payload.get('sector_key_hex')).strip() != '':
                key_hex = nfc_crypto.normalize_sector_key_hex(payload.get('sector_key_hex'), allow_default=False)
                values['sector_key_hex'] = key_hex
            sector = int(payload.get('sector', cur['sector']))
            block_val = payload.get('block', None)
            if block_val in (None, '') and sector != int(cur['sector']):
                block_val = None  # 换扇区时默认取该扇区 +1 数据块，避免沿用旧扇区块号越界
            sector, block = nfc_crypto.validate_sector_block(sector, block_val)
            values['sector'] = str(sector)
            values['block'] = str(block)
            values['auth_key_type'] = nfc_crypto.normalize_auth_key_type(
                payload.get('auth_key_type') if payload.get('auth_key_type') is not None else cur['auth_key_type'])
            ttl = min(max(float(payload.get('challenge_ttl_sec', cur['challenge_ttl_sec']) or 20), 5.0), 60.0)
            values['challenge_ttl_sec'] = str(int(round(ttl)))
        except Exception as exc:
            return _err(str(exc), 400)
        ok = mfa_mod.write_config_values(config_manager, 'NFC', values)
        if not ok:
            return _err('当前配置管理器不支持写入扇区配置', 500)
        pub = nfc_crypto.public_sector_config(config_manager)
        note = ''
        if pub['key_source'] == 'env':
            note = '注意：当前已设置环境变量 CAOS_NFC_SECTOR_KEY，环境变量优先生效，写入 ini 的 sector_key_hex 仅在环境变量取消后生效'
        return jsonify({'status': 'ok', 'data': dict(pub, saved=True, note=note)})

    @bp.post('/nfc/challenge')
    def nfc_challenge_issue():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()[:80]
        if not subject:
            return _err('申领加密卡挑战随机数必须指定具体人员 subject', 400)
        if _rate_limited('nfc_chal', subject, per_subject_limit=30, per_ip_limit=120):
            return _err('随机数申领过于频繁，请稍后再试', 429)
        cfg = nfc_crypto.sector_key_config(config_manager)
        issued = nfc_challenge_store.issue(subject, ttl_sec=cfg['challenge_ttl_sec'])
        return jsonify({'status': 'ok', 'data': dict(
            issued, sector=cfg['sector'], block=cfg['block'], auth_key_type=cfg['auth_key_type'])})
    # 兼容单独路由命名（远程客户端按卡领取一次性 HMAC 随机数）
    bp.add_url_rule('/nfc/sector/challenge', endpoint='nfc_sector_challenge_alias',
                    view_func=nfc_challenge_issue, methods=['POST'])

    @bp.post('/nfc/sector/bind')
    def nfc_sector_bind():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        if not subject:
            return _err('缺少 subject', 400)
        perm = _subject_write_guard(subject)
        if perm:
            return perm
        if _rate_limited('nfc_sector_bind', subject, per_subject_limit=12, per_ip_limit=40):
            return _err('加密卡绑定操作过于频繁，请稍后再试', 429)
        try:
            backend, port, timeout_sec = _nfc_reader_overrides(payload)
        except Exception as exc:
            return _err(str(exc), 400)
        label = str(payload.get('card_label') or payload.get('label') or '').strip()[:40]
        allow_overwrite = bool(payload.get('allow_overwrite'))
        init_blank_key = bool(payload.get('init_blank_key'))

        def _preflight_owner(uid_hex: str) -> Tuple[bool, str]:
            others = [s for s in nfc_mod.card_owner_subjects(store, uid_hex) if s != subject]
            if others:
                return False, f'该 NFC 卡已绑定给「{"、".join(others)}」，一张卡只能归属一名人员（写卡前已拦截，未改动卡内数据）'
            return True, ''

        prov = nfc_crypto.provision_card_secret_on_reader(
            config_manager,
            allow_overwrite=allow_overwrite,
            init_blank_key=init_blank_key,
            timeout_sec=timeout_sec,
            backend=backend,
            port=port,
            preflight_owner_check=_preflight_owner,
        )
        secret = prov.pop('card_secret', None) if isinstance(prov, dict) else None
        if not prov.get('ok'):
            code = int(prov.get('code') or 400)
            err = str(prov.get('error') or '加密卡初始化失败')
            return jsonify({'status': 'error', 'error': err, 'error_code': prov.get('error_code'),
                            'masked_uid': prov.get('masked_uid')}), code

        sample = mfa_mod.sample_from_payload_for_factor('nfc', {'uid': prov['uid'], 'label': label})
        raw_nfc = json.dumps({'uid': prov['uid'], 'source': 'nfc_sector_bind', 'security_mode': 'sector_hmac'},
                             ensure_ascii=False).encode('utf-8')
        try:
            from web_admin import feature_ops as _fops_sec
            out = _fops_sec.bind_nfc_card_direct(
                _fctx_bio(), str(session.get('user') or 'admin'), subject, [sample], raw_nfc, card_label=label,
                security_mode='sector_hmac', sector=int(prov['sector']), block=int(prov['block']),
                _card_secret=secret,
                capture_meta={'source': 'nfc_sector_bind', 'operator': str(session.get('user') or 'admin')},
                require_capture=True,
                device_scope=payload.get('device_scope'),
                bound_devices=payload.get('bound_devices'),
            )
        finally:
            secret = None  # 立即释放内存中的卡内密钥引用

        if not out['ok']:
            code = int(out.get('code') or 500)
            err = str(out.get('error') or '数据库绑定未成功')
            detail = ('卡内密钥已写入并通过回读校验，但数据库绑定未完成（已自动回滚未落库，'
                      '原有已绑定有效卡如存在已恢复原样、继续有效）。')
            if out.get('payload') and isinstance(out['payload'].get('error'), str):
                err = out['payload']['error']
            elif out.get('error'):
                err = str(out['error'])
            return jsonify({'status': 'error', 'error': f'{detail}原因：{err}'}), code

        rep_cnt = int(((out.get('detail') or {}).get('replaced_count')) or 0)
        ok_msg = ('已把卡内扇区密钥升级为私有密钥并完成防复制绑定'
                  if prov['sector_key_upgraded'] else '已写入卡内独立随机密钥并完成加密卡绑定')
        if rep_cnt > 0:
            ok_msg += f'；并已同步注销本人名下 {rep_cnt} 张旧卡（旧卡即刻失效，一人一卡）'

        return jsonify({'status': 'ok', 'data': {
            'subject': subject,
            'masked_uid': prov['masked_uid'],
            'card_kind': 'mifare_classic',
            'security_mode': 'sector_hmac',
            'sector': int(prov['sector']),
            'block': int(prov['block']),
            'sector_key_upgraded': bool(prov['sector_key_upgraded']),
            'backend': prov['backend'],
            'label': (out.get('detail') or {}).get('label'),
            'replaced_count': rep_cnt,
            'one_card_per_subject': True,
            'message': ok_msg,
            'nfc_cards': nfc_mod.list_nfc_cards(store, subject),
        }})

    @bp.post('/nfc/sector/verify')
    def nfc_sector_verify_live():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        if not subject:
            return _err('缺少 subject', 400)
        if _rate_limited('nfc_sector_verify', subject, per_subject_limit=30, per_ip_limit=120):
            return _err('加密卡核验过于频繁，请稍后再试', 429)
        try:
            backend, port, timeout_sec = _nfc_reader_overrides(payload)
            if timeout_sec > 15:
                timeout_sec = 15.0
        except Exception as exc:
            return _err(str(exc), 400)
        live = nfc_crypto.read_live_card_secret(
            config_manager, timeout_sec=timeout_sec, backend=backend, port=port)
        sec = live.pop('card_secret', None) if isinstance(live, dict) else None
        if not live.get('ok'):
            return jsonify({'status': 'ok', 'data': {
                'ok': False, 'subject': subject, 'passed': False,
                'reason': live.get('error') or '未读取到加密卡', 'error_code': live.get('error_code'),
                'masked_uid': live.get('masked_uid'),
            }})
        try:
            s = mfa_mod.sample_from_payload_for_factor('nfc', {'uid': live['uid']})
            r = nfc_mod.verify_nfc_for_subject(store, subject, s, _live_card_secret=sec)
        finally:
            sec = None
        return jsonify({'status': 'ok', 'data': dict(r, ok=bool(r.get('passed')), subject=subject)})

    @bp.get('/policy')
    def mfa_get_policy():
        guard = _guard()
        if guard:
            return guard
        subject = str(request.args.get('subject') or '').strip()
        if not subject:
            return _err('缺少 subject')
        return jsonify({'status': 'ok', 'data': {
            'policy': policy_store.get(subject),
            'effective': policy_store.effective(subject),
        }})

    @bp.post('/policy')
    def mfa_save_policy():
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        guard = _policy_subject_guard(subject)
        if guard:
            return guard
        if not subject:
            return _err('缺少 subject')
        rule = str(payload.get('rule') or 'all').strip().lower()
        factors = payload.get('factors') or []
        expr = payload.get('expr')
        if expr is not None:
            if not isinstance(expr, dict):
                return _err('expr 必须是组合表达式对象（叶节点 {"factor":"..."} 或组合节点 {"op":"and|or","children":[...]}）')
        else:
            if not isinstance(factors, list):
                return _err('factors 必须是数组')
        enabled = bool(payload.get('enabled', True))
        enforce_enrolled = bool(payload.get('enforce_enrolled', True))
        try:
            saved = policy_store.save(
                subject, factors, rule=rule, enabled=enabled,
                updated_by=str(session.get('user') or 'token_admin'),
                enforce_enrolled=enforce_enrolled, expr=expr,
            )
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception as exc:
            return _err(f'保存策略失败: {exc}', 500)
        try:
            from web_admin import feature_ops as _fops_pol
            _fops_pol.sync_after_policy(_fctx_bio(), subject, saved)
        except Exception as exc:  # noqa: BLE001
            logger.warning('策略已在本机保存，但写入同步队列失败: %s', exc)
        return jsonify({'status': 'ok', 'data': saved})

    @bp.route('/policy', methods=['DELETE'])
    @bp.post('/policy/delete')
    def mfa_delete_policy():
        payload = _payload()
        subject = str(payload.get('subject') or request.args.get('subject') or '').strip()
        guard = _policy_subject_guard(subject)
        if guard:
            return guard
        if not subject:
            return _err('缺少 subject')
        removed = policy_store.delete(subject)
        try:
            from web_admin import feature_ops as _fops_pol
            _fops_pol.sync_after_policy(_fctx_bio(), subject, None)
        except Exception as exc:  # noqa: BLE001
            logger.warning('策略已在本机删除，但写入同步队列失败: %s', exc)
        return jsonify({'status': 'ok', 'data': {'subject': subject, 'deleted': bool(removed)}})

    @bp.post('/voice/challenge')
    def voice_new_challenge():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        length = payload.get('length', mfa_mod.voice_settings(config_manager)['challenge_length'])
        try:
            length = int(length)
        except Exception:
            length = 6
        exclude = payload.get('exclude') or ''
        subject = str(payload.get('subject') or '').strip()[:80]
        if not subject:
            return _err('申领声纹口令必须指定目标人员 subject，禁止申领跨主体通用口令', 400)
        if _rate_limited('voice_chal', subject, per_subject_limit=30, per_ip_limit=120):
            return _err('口令申领过于频繁，请稍后再试', 429)
        digits = vc_mod.generate_challenge(length, exclude=[exclude])
        cid = secrets.token_urlsafe(16)
        ttl = 90
        with _challenge_lock:
            now = time.time()
            for k in [k for k, v in _issued_challenges.items() if float(v['expires']) < now]:
                _issued_challenges.pop(k, None)
            # 上限保护：防止认证客户端高频申领造成字典无限膨胀（超限时淘汰最早过期的一批）
            if len(_issued_challenges) >= 2000:
                for k, _ in sorted(_issued_challenges.items(), key=lambda kv: kv[1]['expires'])[:200]:
                    _issued_challenges.pop(k, None)
            _issued_challenges[cid] = {'digits': digits, 'subject': subject, 'expires': now + ttl}
        return jsonify({'status': 'ok', 'data': {
            'challenge_id': cid, 'digits': digits, 'length': len(digits), 'expires_in': ttl,
        }})

    @bp.post('/verify/mfa')
    def mfa_verify():
        guard = _guard()
        if guard:
            return guard
        payload = _payload()
        subject = str(payload.get('subject') or '').strip()
        if not subject:
            return _err('缺少 subject')
        if _rate_limited('verify_mfa', subject, per_subject_limit=30, per_ip_limit=120):
            return _err('核验请求过于频繁，请稍后再试', 429)
        pol = policy_store.effective(subject)
        override = payload.get('override_policy')
        if isinstance(override, dict) and (override.get('factors') or override.get('expr')):
            admin_guard = _admin_guard()
            if admin_guard:
                return admin_guard
            if override.get('expr') is not None:
                try:
                    oexpr = mfa_mod.normalize_expr(override.get('expr'))
                except ValueError as exc:
                    return _err(f'override_policy.expr 非法: {exc}')
                of = mfa_mod.flatten_factors(oexpr)
                orule = mfa_mod.expr_rule(oexpr)
            else:
                of = [str(x) for x in (override.get('factors') or []) if str(x) in mfa_mod.FACTOR_MAP]
                orule = str(override.get('rule') or 'all')
                oexpr = mfa_mod.expr_from_rule(of, orule)
            if not of:
                return _err('override_policy.factors 不能为空')
            pol = {'subject': subject, 'configured': True, 'enabled': True,
                   'rule': orule if orule in ('all', 'any') else 'all', 'factors': of,
                   'expr': oexpr, 'override': True}
        if not pol.get('configured'):
            return jsonify({'status': 'ok', 'data': {
                'subject': subject, 'configured': False, 'passed': False, 'done': False,
                'missing': [], 'results': {},
                'reason': '该人员未配置多因子策略，请走默认人脸核验流程',
            }})
        raw_samples = payload.get('samples') or {}
        if not isinstance(raw_samples, dict):
            return _err('samples 必须是对象（键为因子名）')
        samples_obj: Dict[str, Any] = {}
        for k, v in raw_samples.items():
            if k not in mfa_mod.FACTOR_MAP:
                continue
            try:
                s = mfa_mod.sample_from_payload_for_factor(k, {'sample': v}) if isinstance(v, dict) else None
            except Exception as exc:
                return _err(f'因子 {k} 样本解析失败: {exc}')
            if s is not None:
                samples_obj[k] = s
        challenge_digits = None
        if 'voice_challenge' in pol['factors'] and 'voice_challenge' in samples_obj:
            challenge_digits, cerr = _consume_challenge(
                str(payload.get('challenge_id') or ''), subject)
            if cerr:
                return _err(cerr, 409)
        elif 'voice_challenge' in pol['factors'] and payload.get('challenge_id'):
            # 调用方提前取了 challenge_id 但本轮还没传声纹样本：预校验不消费
            pass
        try:
            out = mfa_mod.evaluate_factors(
                service, store, subject, samples_obj, policy=pol, policy_store=policy_store,
                challenge_digits=challenge_digits, config_manager=config_manager,
                require_face_liveness=None,
                nfc_challenge_store=nfc_challenge_store,
            )
        except Exception as exc:
            return _err(f'多因子核验异常: {exc}', 500)
        return jsonify({'status': 'ok', 'data': out})

    @bp.post('/voice/calibrate')
    def voice_calibrate():
        guard = _admin_guard()
        if guard:
            return guard
        payload = _payload()
        try:
            target_far = float(payload.get('target_far', 0.01) or 0.01)
            if not (target_far == target_far) or target_far in (float('inf'), float('-inf')):
                return _err('target_far 必须是有限数值', 400)
            target_far = min(max(target_far, 0.0001), 0.5)
        except Exception:
            return _err('target_far 必须是有效数值', 400)
        warnings = []
        genuine_scores = payload.get('genuine_scores')
        impostor_scores = payload.get('impostor_scores')
        if isinstance(genuine_scores, list) and isinstance(impostor_scores, list) and (genuine_scores or impostor_scores):
            if not (genuine_scores and impostor_scores):
                return _err('genuine_scores 与 impostor_scores 需同时提供非空数组', 400)
            if len(genuine_scores) > 50000 or len(impostor_scores) > 50000:
                return _err('分数样本数量过大（单个列表最多 50000 条）', 400)
            try:
                genuine_scores = [float(x) for x in genuine_scores]
                impostor_scores = [float(x) for x in impostor_scores]
            except Exception:
                return _err('genuine_scores / impostor_scores 元素必须为数值', 400)
        if not (isinstance(genuine_scores, list) and isinstance(impostor_scores, list)
                and genuine_scores and impostor_scores):
            by_subj = payload.get('samples_by_subject') or {}
            if not isinstance(by_subj, dict) or len(by_subj) < 2:
                return _err('请提供至少 2 个人员的录音（每人建议 2~4 段）用于计算同人/异人分数分布', 400)
            import base64 as _b64
            import numpy as _np
            from biometrics.engines.audio_utils import read_wav as _rw
            engine = registry.resolve('voiceprint')
            embs: Dict[str, list] = {}
            for subj, clips in by_subj.items():
                if not isinstance(clips, list):
                    continue
                subj = str(subj).strip()
                arr = []
                for idx, b64 in enumerate(clips[:12]):
                    try:
                        s = str(b64 or '')
                        if ',' in s and s.startswith('data:'):
                            s = s.split(',', 1)[1]
                        raw = _b64.b64decode(s)
                        wav, sr = _rw(raw)
                        tpl = engine.extract(BioSample.audio(wav, sr))
                        arr.append(tpl.arrays['embedding'].reshape(-1))
                    except Exception as exc:
                        warnings.append(f'{subj} 第 {idx + 1} 段样本提取失败已跳过: {exc}')
                if arr:
                    embs[subj] = arr
            if len(embs) < 2:
                return _err('有效声纹样本不足（至少 2 个不同人员提取成功）', 400)
            genuine_scores, impostor_scores = [], []
            keys = list(embs.keys())
            for i, a in enumerate(keys):
                arr_a = embs[a]
                for x in range(len(arr_a)):
                    for y in range(x + 1, len(arr_a)):
                        genuine_scores.append(min(max(float(_np.dot(arr_a[x], arr_a[y])), 0.0), 1.0))
                for b in keys[i + 1:]:
                    for ea in arr_a:
                        for eb in embs[b]:
                            impostor_scores.append(min(max(float(_np.dot(ea, eb)), 0.0), 1.0))
            if not genuine_scores:
                return _err('每人至少需要 2 段有效录音才能组成同人对', 400)
        ev = vc_mod.calibrate_thresholds(genuine_scores, impostor_scores, target_far=target_far)
        if 'error' in ev:
            return _err(str(ev['error']), 400)
        applied = False
        if payload.get('apply'):
            applied = mfa_mod.write_config_values(
                config_manager, 'Biometrics',
                {'voiceprint_threshold': f"{float(ev['recommended_threshold']):.4f}"},
            )
        return jsonify({'status': 'ok', 'data': {
            'calibration': ev, 'applied': applied,
            'genuine_count': len(genuine_scores), 'impostor_count': len(impostor_scores),
            'warnings': warnings,
        }})

    @bp.post('/settings/voice')
    def voice_settings_update():
        guard = _admin_guard()
        if guard:
            return guard
        payload = _payload()
        values = {}
        try:
            if payload.get('voice_threshold') is not None:
                th = float(payload['voice_threshold'])
                if not (0.30 <= th <= 0.95):
                    return _err('声纹相似度阈值应在 0.30~0.95 之间')
                values['voiceprint_threshold'] = f'{th:.4f}'
            if payload.get('content_threshold') is not None:
                cth = float(payload['content_threshold'])
                if not (-10.0 <= cth <= 5.0):
                    return _err('口令内容得分阈值应在 -10.0~5.0 之间（推荐默认 -2.6）')
                values['voice_content_threshold'] = f'{cth:.3f}'
            if payload.get('challenge_length') is not None:
                ln = int(payload['challenge_length'])
                if not (4 <= ln <= 8):
                    return _err('口令长度支持 4~8 位，推荐默认 6 位')
                values['voice_challenge_length'] = str(ln)
        except Exception:
            return _err('阈值或口令长度参数格式无效，请传入有效数值', 400)
        if payload.get('voice_liveness') is not None:
            values['voice_liveness'] = 'true' if payload['voice_liveness'] else 'false'
        if not values:
            return _err('没有需要更新的参数')
        ok = mfa_mod.write_config_values(config_manager, 'Biometrics', values)
        if not ok:
            return _err('当前配置管理器不支持持久化写入', 500)
        return jsonify({'status': 'ok', 'data': mfa_mod.voice_settings(config_manager)})

    @bp.after_request
    def cors(response):
        try:
            origins = str((config_manager.get_section('WebAdmin') or {}).get('cors_origins') or '')
        except Exception:
            origins = ''
        origin = request.headers.get('Origin', '')
        if origins and origin and (origins.strip() == '*' or origin in [o.strip() for o in origins.split(',')]):
            response.headers['Access-Control-Allow-Origin'] = origin
            response.headers['Access-Control-Allow-Headers'] = 'Authorization, Content-Type, X-Auth-Token'
            response.headers['Access-Control-Allow-Methods'] = 'GET, POST, DELETE, OPTIONS'
            response.headers['Vary'] = 'Origin'
        return response

    return bp

