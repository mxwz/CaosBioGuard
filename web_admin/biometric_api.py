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
import json
import os
import tempfile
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

FACE_MODALITIES = {'face'}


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
        return bool(token and provided == token)

    def _guard():
        if not _token_ok():
            return jsonify({'status': 'error', 'error': 'unauthorized'}), 401
        return None

    def _err(message: str, code: int = 400):
        return jsonify({'status': 'error', 'error': message}), code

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
        if payload.get('channels'):
            return json.dumps(payload, ensure_ascii=False).encode('utf-8')
        inner = payload.get('payload')
        if isinstance(inner, dict) and (inner.get('channels') or inner.get('strokes')):
            return json.dumps(inner, ensure_ascii=False).encode('utf-8')
        return None

    def _source_mime(payload: Dict[str, Any], modality: str) -> str:
        f = request.files.get('file')
        if f is not None and f.mimetype:
            return f.mimetype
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
        try:
            item = capture_repo.rollback(subject, modality, device_id)
        except ValueError as exc:
            return _err(str(exc), 409)
        return jsonify({'status': 'ok', 'data': item.to_dict()})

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
        guard = _guard()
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
        guard = _guard()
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
        guard = _guard()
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
        guard = _guard()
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
        count = store.delete(subject)
        return jsonify({'status': 'ok', 'data': {'deleted': count}})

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
        if modality in FACE_MODALITIES:
            return _err('人脸请在 Web「人脸管理」或边缘端注册', 409)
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
        else:
            sample = _build_sample(modality, payload)
            if sample is None:
                return _err('缺少可解析的样本')
            samples_list = [sample]
        raw_source = _raw_source_bytes(inner_payload if isinstance(inner_payload, dict) else payload)
        if raw_source is None:
            return _err('原始采集样本缺失，拒绝完成注册', 400)
        try:
            result = service.enroll(subject, modality, samples_list, device_id=device_id,
                                    min_samples=1, min_quality=float(payload.get('min_quality') or 0.45),
                                    use_liveness=False,
                                    replace_lower_quality=bool(payload.get('replace_lower_quality', True)))
        except Exception as exc:
            return _err(f'注册失败: {exc}', 500)
        if result.ok:
            entry = store.get_entry(subject, modality, device_id)
            if entry is None:
                return _err('模板已处理但读取入库模板失败', 500)
            try:
                capture = capture_repo.save_capture(
                    subject, modality, raw_source, entry.template,
                    device_id=device_id, image_mime=_source_mime(payload, modality),
                    meta={'source': 'web_biometric_api'},
                )
            except Exception as exc:
                return _err(f'原始样本加密保存失败: {exc}', 500)
            result.detail['capture'] = capture.to_dict()
        code = 200 if result.ok else 422
        return jsonify({'status': 'ok' if result.ok else 'error', 'data': result.to_dict()}), code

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
        try:
            out = service.verify_1n(modality, sample, device_id=device_id,
                                    threshold=float(payload['threshold']) if payload.get('threshold') else None,
                                    require_liveness=False)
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
        passed = bool(qr.passed and score >= threshold)
        feedback = list(comparison.get('feedback') or [])
        if not qr.passed:
            feedback = list(qr.issues or []) + feedback
        reference = reference_traces_for_match(base_engine, ref_t, sample, comparison)
        return jsonify({
            'status': 'ok', 'ok': True, 'passed': passed,
            'subject': target_subject,
            'score': round(score, 4), 'threshold': round(threshold, 4),
            'quality': qr.to_dict(),
            'comparison': comparison,
            'feedback': feedback,
            'reference': reference,
            'channel_label': CHANNEL_LABELS.get(comparison.get('matched_channel'), '跨通道 / 通用'),
            'disclaimer': '风格校对衡量与本人已录基准的字形、笔序与节奏一致性，不等同于司法笔迹鉴定；参考叠影来自已录入加密模板。',
        })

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
