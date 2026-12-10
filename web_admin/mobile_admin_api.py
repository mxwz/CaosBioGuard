"""移动管理端聚合 API（一期）。

Web 后台的复杂表单仍复用原路由；这里只补齐移动端需要的聚合读接口，
以及设备审批/解绑这类没有 JSON 版本的写操作。所有接口都要求管理员 token。
"""

from __future__ import annotations

import hmac
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, jsonify, request, session

from biometrics import BioTemplateStore
from web_admin import cloud_devices


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _parse_dt(value: str) -> Optional[datetime]:
    value = str(value or '').strip()
    if not value:
        return None
    for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _range_bounds(key: str, start_value: str = '', end_value: str = '') -> Tuple[Optional[str], Optional[str]]:
    now = datetime.now()
    today = now.date()
    start: Optional[datetime] = None
    end: Optional[datetime] = None
    key = (key or 'today').strip().lower()
    if key == 'today':
        start, end = datetime.combine(today, datetime.min.time()), now
    elif key == 'yesterday':
        day = today - timedelta(days=1)
        start, end = datetime.combine(day, datetime.min.time()), datetime.combine(day, datetime.max.time())
    elif key == 'week':
        start = datetime.combine(today - timedelta(days=today.weekday()), datetime.min.time())
        end = now
    elif key == 'month':
        start = datetime.combine(today.replace(day=1), datetime.min.time())
        end = now
    elif key == 'year':
        start = datetime.combine(today.replace(month=1, day=1), datetime.min.time())
        end = now
    elif key == 'custom':
        start, end = _parse_dt(start_value), _parse_dt(end_value)
    return (
        start.strftime('%Y-%m-%d %H:%M:%S') if start else None,
        end.strftime('%Y-%m-%d %H:%M:%S') if end else None,
    )


def _attendance_row(row) -> Dict[str, Any]:
    keys = ('id', 'user_name', 'timestamp', 'status', 'remark',
            'device_id', 'sync_status', 'sync_timestamp')
    if isinstance(row, dict):
        return {k: row.get(k) for k in keys}
    return {k: (row[i] if i < len(row) else None) for i, k in enumerate(keys)}


def _access_row(row) -> Dict[str, Any]:
    keys = ('id', 'user_name', 'timestamp', 'direction', 'status', 'remark',
            'device_id', 'sync_status', 'sync_timestamp')
    if isinstance(row, dict):
        return {k: row.get(k) for k in keys}
    return {k: (row[i] if i < len(row) else None) for i, k in enumerate(keys)}


def _admin_row(row) -> Dict[str, Any]:
    keys = ('id', 'admin_name', 'action', 'target', 'details', 'sensitivity',
            'timestamp', 'device_id', 'sync_status', 'sync_timestamp')
    if isinstance(row, dict):
        return {k: row.get(k) for k in keys}
    return {k: (row[i] if i < len(row) else None) for i, k in enumerate(keys)}


def _system_row(row) -> Dict[str, Any]:
    keys = ('id', 'level', 'message', 'timestamp', 'module',
            'device_id', 'sync_status', 'sync_timestamp')
    if isinstance(row, dict):
        return {k: row.get(k) for k in keys}
    return {k: (row[i] if i < len(row) else None) for i, k in enumerate(keys)}


def create_mobile_admin_blueprint(config_manager, db_manager, base_dir: str,
                                  url_prefix: str = '/api/mobile/admin') -> Blueprint:
    bp = Blueprint('mobile_admin_api', __name__, url_prefix=url_prefix)
    base = Path(base_dir)
    store = BioTemplateStore(str(base / 'dd' / 'biometrics.db'),
                             config_manager=config_manager)

    def _expected_token() -> str:
        try:
            return str((config_manager.get_web_admin_config() or {}).get('token') or '')
        except Exception:
            return ''

    def _provided_token() -> str:
        auth = request.headers.get('Authorization', '')
        if auth.startswith('Bearer '):
            return auth[7:].strip()
        return request.headers.get('X-Auth-Token', '').strip()

    def _guard():
        if session.get('logged_in') and session.get('user') == 'admin':
            return None
        token = _provided_token()
        expected = _expected_token()
        if token and expected and hmac.compare_digest(token, expected):
            session['logged_in'] = True
            session['user'] = 'admin'
            session['last_active'] = time.time()
            return None
        return jsonify({'status': 'error', 'error': 'unauthorized'}), 401

    def _version() -> str:
        try:
            from version import CURRENT_VERSION
            return str(CURRENT_VERSION.tag)
        except Exception:
            import os
            return os.environ.get('CAOS_VERSION', '')

    def _safe_call(fn, default):
        try:
            return fn()
        except Exception:
            return default

    def _system_info() -> Dict[str, Any]:
        try:
            mode = config_manager.get_mode()
        except Exception:
            mode = ''
        try:
            backend = config_manager.get_database_backend()
        except Exception:
            backend = ''
        try:
            services = sorted(config_manager.get_services())
        except Exception:
            services = []
        return {
            'mode': mode,
            'database': backend,
            'services': services,
            'version': _version(),
        }

    @bp.get('/summary')
    def summary():
        guard = _guard()
        if guard:
            return guard
        try:
            stats = db_manager.get_statistics() or {}
        except Exception:
            stats = {}
        try:
            devices = db_manager.get_all_devices() or []
        except Exception:
            devices = []
        try:
            local = db_manager.get_local_device_info() or {}
        except Exception:
            local = {}
        try:
            bio = store.stats() or {}
        except Exception:
            bio = {}
        try:
            pending = len(cloud_devices.by_status('pending'))
        except Exception:
            pending = 0

        today = datetime.now().strftime('%Y-%m-%d')
        try:
            attendance = db_manager.get_attendance_records(limit=1000) or []
        except Exception:
            attendance = []
        try:
            access = db_manager.get_access_records(limit=1000) or []
        except Exception:
            access = []

        att_today = [r for r in attendance if str(_attendance_row(r).get('timestamp') or '').startswith(today)]
        access_today = [r for r in access
                        if str(_access_row(r).get('timestamp') or '').startswith(today)
                        and str(_access_row(r).get('status') or '') == 'Allowed']

        recent: List[Dict[str, Any]] = []
        for row in attendance[:6]:
            item = _attendance_row(row)
            recent.append({'type': 'attendance', 'name': item.get('user_name'),
                           'time': item.get('timestamp'), 'status': item.get('status'),
                           'device_id': item.get('device_id')})
        for row in access[:6]:
            item = _access_row(row)
            recent.append({'type': 'access', 'name': item.get('user_name'),
                           'time': item.get('timestamp'), 'status': item.get('status'),
                           'direction': item.get('direction'), 'device_id': item.get('device_id')})
        recent.sort(key=lambda x: str(x.get('time') or ''), reverse=True)

        online = sum(1 for d in devices if d.get('is_online'))
        total_devices = len(devices)
        return jsonify({'status': 'ok', 'data': _json_safe({
            'stats': stats,
            'today_attendance': len(att_today),
            'today_access': len(access_today),
            'devices': {
                'total': total_devices,
                'online': online,
                'local': local,
            },
            'biometrics': bio,
            'pending_approvals': pending,
            'recent': recent[:8],
            'system': _system_info(),
        })})

    @bp.get('/records')
    def records():
        guard = _guard()
        if guard:
            return guard
        record_type = (request.args.get('type') or 'attendance').strip().lower()
        try:
            limit = min(max(int(request.args.get('limit', 30)), 1), 100)
            offset = max(int(request.args.get('offset', 0)), 0)
        except ValueError:
            return jsonify({'status': 'error', 'error': 'limit/offset 参数错误'}), 400
        start, end = _range_bounds(
            request.args.get('range') or 'today',
            request.args.get('start') or '',
            request.args.get('end') or '',
        )
        search = (request.args.get('search') or '').strip()
        status = (request.args.get('status') or '').strip()
        device_id = (request.args.get('device_id') or '').strip()
        try:
            if record_type == 'access':
                rows = db_manager.get_access_records(
                    limit=limit + 1, offset=offset, start_date=start, end_date=end,
                    search=search, status=status, device_id=device_id)
                items = [_access_row(r) for r in rows[:limit]]
            elif record_type == 'admin':
                rows = db_manager.get_admin_logs(
                    limit=limit + 1, offset=offset, start_date=start, end_date=end,
                    search=search, device_id=device_id)
                items = [_admin_row(r) for r in rows[:limit]]
            elif record_type == 'system':
                rows = db_manager.get_system_logs(
                    limit=limit + 1, offset=offset, device_id=device_id)
                items = [_system_row(r) for r in rows[:limit]]
                if search:
                    needle = search.lower()
                    items = [r for r in items
                             if needle in str(r.get('message') or '').lower()
                             or needle in str(r.get('module') or '').lower()]
            else:
                rows = db_manager.get_attendance_records(
                    limit=limit + 1, offset=offset, start_date=start, end_date=end,
                    search=search, device_id=device_id)
                items = [_attendance_row(r) for r in rows[:limit]]
                if status:
                    items = [r for r in items if str(r.get('status') or '') == status]
        except Exception as exc:
            return jsonify({'status': 'error', 'error': f'查询失败: {exc}'}), 500
        return jsonify({'status': 'ok', 'data': {
            'type': record_type,
            'items': items,
            'has_more': len(rows) > limit,
            'range': {'start': start, 'end': end},
        }})

    @bp.get('/devices')
    def devices():
        guard = _guard()
        if guard:
            return guard
        try:
            local = db_manager.get_local_device_info() or {}
            registered = db_manager.get_all_devices() or []
        except Exception as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        queues = {}
        for key in ('pending', 'approved', 'blocked', 'silent'):
            try:
                queues[key] = cloud_devices.by_status(key)
            except Exception:
                queues[key] = []
        return jsonify({'status': 'ok', 'data': _json_safe({
            'local': local,
            'registered': registered,
            'queues': queues,
        })})

    @bp.post('/devices/<path:device_id>/approval')
    def device_approval(device_id: str):
        guard = _guard()
        if guard:
            return guard
        payload = request.get_json(silent=True) or {}
        action = str(payload.get('action') or '').strip().lower()
        key = str(payload.get('key') or device_id).strip()
        if action not in ('approve', 'reject', 'block', 'release'):
            return jsonify({'status': 'error', 'error': '未知审批动作'}), 400
        current = cloud_devices.status(key)
        if action == 'approve':
            if current == 'blocked':
                return jsonify({'status': 'error', 'error': '该设备在黑名单，请先移出黑名单'}), 409
            cloud_devices.set_status(key, 'approved')
            record = cloud_devices.get(key)
            try:
                db_manager.register_device(
                    record.get('device_id') or key,
                    machine_code=str(record.get('board') or '')[:32],
                    uid=record.get('uid') or '',
                    last_seen=record.get('last_seen') or None,
                )
            except Exception:
                pass
            note = '已加入白名单'
        elif action == 'reject':
            cloud_devices.set_status(key, 'silent')
            note = '已拒绝，进入 24 小时静默名单'
        elif action == 'block':
            if current == 'approved':
                return jsonify({'status': 'error', 'error': '该设备在白名单，请先移出白名单'}), 409
            cloud_devices.set_status(key, 'blocked')
            note = '已加入黑名单'
        else:
            cloud_devices.release(key)
            note = '已移出名单，回到待审批'
        try:
            db_manager.add_admin_log('admin', f'device_{action}', device_id, note, 'high')
        except Exception:
            pass
        return jsonify({'status': 'ok', 'data': {'key': key, 'status': cloud_devices.status(key),
                                                 'message': note}})

    @bp.delete('/devices/<path:device_id>')
    def delete_device(device_id: str):
        guard = _guard()
        if guard:
            return guard
        try:
            local = db_manager.get_local_device_info() or {}
        except Exception:
            local = {}
        if local and str(local.get('device_id') or '') == str(device_id):
            return jsonify({'status': 'error', 'error': '不能解绑本机设备'}), 409
        try:
            ok = db_manager.delete_device(device_id)
        except Exception as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not ok:
            return jsonify({'status': 'error', 'error': '解绑失败'}), 404
        try:
            db_manager.add_admin_log('admin', 'delete_device', device_id, 'Device unbound', 'high')
        except Exception:
            pass
        return jsonify({'status': 'ok', 'data': {'device_id': device_id}})

    @bp.get('/statistics')
    def statistics():
        guard = _guard()
        if guard:
            return guard
        start, end = _range_bounds(
            request.args.get('range') or 'today',
            request.args.get('start') or '',
            request.args.get('end') or '',
        )
        device_id = (request.args.get('device_id') or 'all').strip() or 'all'
        try:
            stats = db_manager.get_statistics(
                start_date=start, end_date=end,
                device_id=None if device_id == 'all' else device_id)
        except Exception as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return jsonify({'status': 'ok', 'data': {
            'range': {'start': start, 'end': end, 'device_id': device_id},
            'stats': stats,
        }})

    @bp.get('/agent-reports')
    def agent_reports():
        guard = _guard()
        if guard:
            return guard
        try:
            limit = min(max(int(request.args.get('limit', 50)), 1), 100)
        except ValueError:
            limit = 50
        try:
            items = db_manager.get_agent_reports(limit=limit) or []
        except Exception as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return jsonify({'status': 'ok', 'data': _json_safe({'items': items, 'limit': limit})})

    @bp.get('/settings')
    def settings():
        guard = _guard()
        if guard:
            return guard
        try:
            web = config_manager.get_web_admin_config() or {}
        except Exception:
            web = {}
        try:
            local = db_manager.get_local_device_info() or {}
        except Exception:
            local = {}
        try:
            mysql = config_manager.get_mysql_config() or {}
        except Exception:
            mysql = {}
        try:
            s3 = config_manager.get_s3_config() or {}
        except Exception:
            s3 = {}
        try:
            notify = config_manager.get_section('Notify') or {}
        except Exception:
            notify = {}
        try:
            security = config_manager.get_section('Security') or {}
        except Exception:
            security = {}
        data = {
            'mode': _safe_call(config_manager.get_mode, ''),
            'sync_interval': _safe_call(config_manager.get_sync_interval, 30),
            'database': _safe_call(config_manager.get_database_backend, 'sqlite'),
            'services': sorted(_safe_call(config_manager.get_services, set()) or []),
            'cloud_enabled': _safe_call(config_manager.get_cloud_enabled, False),
            'web_admin': {
                'protocol': web.get('protocol') or 'http',
                'host': web.get('host') or '0.0.0.0',
                'port': web.get('port') or 6100,
                'debug': bool(str(web.get('debug') or '').lower() in ('1', 'true', 'yes', 'on')),
                'session_timeout': _safe_call(config_manager.get_session_timeout, 10),
                'token_configured': bool(web.get('token')),
            },
            'mysql': {
                'host': mysql.get('host') or '',
                'port': mysql.get('port') or 3306,
                'user': mysql.get('user') or '',
                'database': mysql.get('database') or '',
                'password_configured': bool(mysql.get('password')),
            },
            's3': {
                'endpoint': s3.get('endpoint') or '',
                'bucket': s3.get('bucket') or '',
                'region': s3.get('region') or 'auto',
                'access_key_configured': bool(s3.get('access_key')),
                'secret_key_configured': bool(s3.get('secret_key')),
                'configured': bool(s3.get('access_key') and s3.get('secret_key')),
            },
            'notify': {
                'enabled': bool(str(notify.get('Enabled') or notify.get('enabled') or '').lower()
                                in ('1', 'true', 'yes', 'on')),
            },
            'security': {
                'encryption_configured': bool(security.get('EncryptionKey')
                                              or security.get('encryptionkey')),
                'flask_secret_configured': bool(security.get('Flask_Secret_Key')
                                                or security.get('flask_secret_key')),
            },
            'local': {k: local.get(k) for k in ('device_id', 'machine_code', 'registered_at')},
            'version': _version(),
        }
        return jsonify({'status': 'ok', 'data': _json_safe(data)})

    @bp.post('/settings')
    def update_settings():
        guard = _guard()
        if guard:
            return guard
        payload = request.get_json(silent=True) or {}
        if 'sync_interval' not in payload:
            return jsonify({'status': 'error', 'error': '没有可更新的设置'}), 400
        try:
            interval = int(payload.get('sync_interval'))
        except (TypeError, ValueError):
            return jsonify({'status': 'error', 'error': '同步间隔必须是整数'}), 400
        if interval < 0 or interval > 3600:
            return jsonify({'status': 'error', 'error': '同步间隔需在 0–3600 秒之间'}), 400
        try:
            config_manager.set_sync_interval(interval)
            db_manager.add_admin_log('admin', 'settings_update', 'general',
                                     f'Sync: {interval}', 'medium')
        except Exception as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return jsonify({'status': 'ok', 'data': {'sync_interval': interval}})

    return bp
