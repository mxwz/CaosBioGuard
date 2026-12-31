"""边缘指纹采集器服务：云端经边缘单元管理「拔插式」指纹采集器。

接口（全部走云边同步 HMAC / Bearer 鉴权，与 edge_camera 一致）::

    GET  /api/edge/fingerprint/collectors            —— 驱动/设备/已注册/当前生效 快照
    POST /api/edge/fingerprint/collectors/register   —— 注册（或更新）一台探测到的采集器
    POST /api/edge/fingerprint/collectors/update     —— 改名 / 改驱动参数（白名单 + 范围钳制）
    POST /api/edge/fingerprint/collectors/select     —— 选用 / 取消选用（collector_id 为空=自动）
    POST /api/edge/fingerprint/collectors/remove     —— 删除注册项（若正在用则回落自动）

配置唯一权威源是 edge.ini ``[Fingerprint]``（见 biometrics/fingerprint_collectors/registry.py），
Web 与 Qt 终端读同一份；这里不提供任何上传驱动代码 / 任意文件路径的入口。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict

from flask import Blueprint, jsonify, request

from web_admin import edge_auth

_MAX_BODY_BYTES = 64 * 1024


def create_edge_fingerprint_blueprint(config_manager, base_dir: str | os.PathLike) -> Blueprint:
    bp = Blueprint('edge_fingerprint', __name__)

    def _authorized() -> bool:
        return edge_auth.authorized(config_manager, request)

    def _too_large() -> bool:
        try:
            length = request.content_length
        except Exception:
            length = None
        return bool(length and length > _MAX_BODY_BYTES)

    def _payload() -> Dict[str, Any]:
        try:
            raw = request.get_data(cache=True) or b''
        except Exception:
            raw = b''
        if not raw or len(raw) > _MAX_BODY_BYTES:
            return {}
        try:
            data = json.loads(raw.decode('utf-8'))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _registry():
        from biometrics.fingerprint_collectors import registry
        return registry

    def _snapshot(force: bool = False) -> Dict[str, Any]:
        return _registry().snapshot(force=force)

    def _snapshot_response(force: bool = False, **extra: Any):
        body: Dict[str, Any] = {'ok': True}
        body.update(extra)
        body.update(_snapshot(force=force))
        return jsonify(body)

    @bp.route('/api/edge/fingerprint/collectors')
    def edge_fp_collectors():
        if not _authorized():
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
        force = request.args.get('refresh') in ('1', 'true', 'yes')
        try:
            return _snapshot_response(force=force)
        except Exception as exc:  # noqa: BLE001
            return jsonify({'ok': False, 'message': f'指纹采集器状态获取失败：{exc}'}), 500

    @bp.route('/api/edge/fingerprint/collectors/register', methods=['POST'])
    def edge_fp_register():
        if not _authorized():
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
        if _too_large():
            return jsonify({'ok': False, 'message': '请求体过大'}), 413
        payload = _payload()
        driver_id = str(payload.get('driver_id') or '').strip().lower()
        device_key = str(payload.get('device_key') or '').strip()
        if not driver_id or not device_key:
            return jsonify({'ok': False, 'message': '缺少 driver_id 或 device_key'}), 400
        params = payload.get('params')
        if params is not None and not isinstance(params, dict):
            return jsonify({'ok': False, 'message': 'params 必须是对象'}), 400
        if isinstance(params, dict) and len(params) > 32:
            return jsonify({'ok': False, 'message': 'params 参数过多'}), 400
        select = bool(payload.get('select'))
        try:
            coll = _registry().register_collector(
                driver_id, device_key,
                name=payload.get('name'), params=params, select=select)
        except ValueError as exc:
            return jsonify({'ok': False, 'message': str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({'ok': False, 'message': f'注册采集器失败：{exc}'}), 500
        return _snapshot_response(collector=coll)

    @bp.route('/api/edge/fingerprint/collectors/update', methods=['POST'])
    def edge_fp_update():
        if not _authorized():
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
        if _too_large():
            return jsonify({'ok': False, 'message': '请求体过大'}), 413
        payload = _payload()
        collector_id = str(payload.get('collector_id') or '').strip()
        if not collector_id:
            return jsonify({'ok': False, 'message': '缺少 collector_id'}), 400
        params = payload.get('params')
        if params is not None:
            if not isinstance(params, dict):
                return jsonify({'ok': False, 'message': 'params 必须是对象'}), 400
            if len(params) > 32:
                return jsonify({'ok': False, 'message': 'params 参数过多'}), 400
        name = payload.get('name') if 'name' in payload else None
        if name is not None and not isinstance(name, str):
            return jsonify({'ok': False, 'message': 'name 必须是字符串'}), 400
        try:
            coll = _registry().update_collector(collector_id, name=name, params=params)
        except ValueError as exc:
            return jsonify({'ok': False, 'message': str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({'ok': False, 'message': f'更新采集器失败：{exc}'}), 500
        return _snapshot_response(collector=coll)

    @bp.route('/api/edge/fingerprint/collectors/select', methods=['POST'])
    def edge_fp_select():
        if not _authorized():
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
        payload = _payload()
        raw = payload.get('collector_id')
        if raw is not None and not isinstance(raw, str):
            return jsonify({'ok': False, 'message': 'collector_id 必须是字符串'}), 400
        try:
            selected = _registry().select_collector(raw or '')
        except ValueError as exc:
            return jsonify({'ok': False, 'message': str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({'ok': False, 'message': f'选用采集器失败：{exc}'}), 500
        msg = '已取消选用（自动选择第一台在线的采集器）' if not selected else '已选用该采集器'
        return _snapshot_response(selected=selected, message=msg)

    @bp.route('/api/edge/fingerprint/collectors/remove', methods=['POST'])
    def edge_fp_remove():
        if not _authorized():
            return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
        payload = _payload()
        collector_id = str(payload.get('collector_id') or '').strip()
        if not collector_id:
            return jsonify({'ok': False, 'message': '缺少 collector_id'}), 400
        try:
            removed = _registry().remove_collector(collector_id)
        except Exception as exc:  # noqa: BLE001
            return jsonify({'ok': False, 'message': f'删除采集器失败：{exc}'}), 500
        if not removed:
            return jsonify({'ok': False, 'message': '采集器不存在（可能已被删除）'}), 404
        return _snapshot_response(message='已删除该采集器')

    return bp
