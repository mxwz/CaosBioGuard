"""认知运行时的 HTTP 接口与页面（沿用 Web 后台登录态，由 app.py 的全局鉴权保护）。"""
from __future__ import annotations

import logging
from typing import Any

from flask import Blueprint, has_request_context, jsonify, render_template, request, session

logger = logging.getLogger('mind.api')

MAX_LIVE_TURN_BODY_BYTES = 16 * 1024 * 1024


def _actor(data: Any, *keys: str, default: str = 'admin') -> str:
    """审批/授权/回执的操作者优先取已登录会话身份，避免请求体冒充他人记入账本。"""
    try:
        if has_request_context() and session.get('logged_in'):
            user = str(session.get('user') or '').strip()
            if user:
                return user[:60]
    except Exception:  # noqa: BLE001
        pass
    if isinstance(data, dict):
        for key in keys:
            value = str(data.get(key) or '').strip()
            if value:
                return value[:60]
    return default


def _as_int(value: Any, default: int, minimum: int = 1, maximum: int = 200) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(maximum, number))


def create_mind_blueprint(service: Any, version_text: str = '') -> Blueprint:
    bp = Blueprint('mind', __name__)

    @bp.route('/mind')
    def mind_page():
        try:
            snapshot = service.snapshot()
        except Exception:  # noqa: BLE001
            logger.exception('加载认知运行时页面失败')
            snapshot = {'runtime': {}, 'settings': {}, 'journal': [], 'memories': [],
                        'reflections': [], 'events': [], 'voice': {},
                        'actions': [], 'leases': [], 'rules': [], 'privileges': {},
                        'learning': {}, 'notifications': [], 'live_sessions': [],
                        'catalog': {}, 'risk_levels': {}, 'autonomy': {}}
        return render_template('mind.html', snapshot=snapshot, version_text=version_text)

    @bp.route('/api/mind/status', methods=['GET'])
    def api_status():
        try:
            return jsonify({'status': 'ok', **service.snapshot()})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取认知运行时状态失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/journal', methods=['GET'])
    def api_journal():
        limit = _as_int(request.args.get('limit'), 30, 1, 200)
        offset = _as_int(request.args.get('offset'), 0, 0, 100000)
        lane = str(request.args.get('lane') or '').strip()
        try:
            items = service.store.list_journal(limit=limit, offset=offset, lane=lane)
            return jsonify({'status': 'ok', 'journal': items, 'limit': limit, 'offset': offset})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取注意力账本失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/memories', methods=['GET'])
    def api_memories():
        limit = _as_int(request.args.get('limit'), 30, 1, 200)
        kind = str(request.args.get('kind') or '').strip()
        try:
            items = service.store.list_memories(kind=kind, limit=limit)
            return jsonify({'status': 'ok', 'memories': items})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取长期记忆失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/events', methods=['GET', 'POST'])
    def api_events():
        if request.method == 'GET':
            limit = _as_int(request.args.get('limit'), 30, 1, 500)
            event_type = str(request.args.get('type') or '').strip()
            try:
                items = service.store.list_events(limit=limit, event_type=event_type)
                return jsonify({'status': 'ok', 'events': items})
            except Exception as exc:  # noqa: BLE001
                logger.exception('读取认知事件失败')
                return jsonify({'status': 'error', 'error': str(exc)}), 500

        data = request.get_json(silent=True) or {}
        event_type = str(data.get('type') or '').strip()
        if not event_type:
            return jsonify({'status': 'error', 'error': '缺少事件类型 type'}), 400
        payload = data.get('payload') if isinstance(data.get('payload'), dict) else {}
        try:
            result = service.ingest(
                event_type, payload,
                node=str(data.get('node') or ''),
                source=str(data.get('source') or 'api'),
                ts=data.get('ts') if data.get('ts') is not None else None,
                dedupe_key=str(data.get('dedupe_key') or ''),
                causality_id=str(data.get('causality_id') or ''),
                confidence=data.get('confidence', 1.0),
            )
            return jsonify({'status': 'ok', 'result': result}), 201
        except ValueError as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            logger.exception('写入认知事件失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/feedback', methods=['POST'])
    def api_feedback():
        data = request.get_json(silent=True) or {}
        try:
            journal_id = int(data.get('journal_id'))
        except (TypeError, ValueError):
            return jsonify({'status': 'error', 'error': '缺少有效的 journal_id'}), 400
        verdict = str(data.get('verdict') or '').strip()
        try:
            updated = service.feedback(journal_id, verdict, str(data.get('note') or ''))
        except ValueError as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            logger.exception('保存注意力反馈失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if updated is None:
            return jsonify({'status': 'error', 'error': '账本记录不存在'}), 404
        return jsonify({'status': 'ok', 'journal': updated})

    @bp.route('/api/mind/reflections', methods=['POST'])
    def api_reflect():
        try:
            result = service.reflect()
            return jsonify({'status': 'ok', 'reflection': result})
        except Exception as exc:  # noqa: BLE001
            logger.exception('手动触发复盘失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/pause', methods=['POST'])
    def api_pause():
        return jsonify({'status': 'ok', 'runtime': service.pause()})

    @bp.route('/api/mind/resume', methods=['POST'])
    def api_resume():
        return jsonify({'status': 'ok', 'runtime': service.resume()})

    # -- 行动层（阶段 2：L1 通知 / L2 生成式语音播报，全部入动作账本） ----
    @bp.route('/api/mind/actions', methods=['GET'])
    def api_actions():
        limit = _as_int(request.args.get('limit'), 30, 1, 200)
        status = str(request.args.get('status') or '').strip()
        action = str(request.args.get('action') or '').strip()
        try:
            items = service.store.list_actions(limit=limit, status=status, action=action)
            return jsonify({'status': 'ok', 'actions': items})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取动作账本失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/speak', methods=['POST'])
    def api_speak():
        data = request.get_json(silent=True) or {}
        try:
            result = service.actions.speak(
                text=str(data.get('text') or ''),
                situation=str(data.get('situation') or data.get('intent') or ''),
                purpose=str(data.get('purpose') or 'announce'),
                node=str(data.get('node') or ''),
                loud=bool(data.get('loud')),
                requested_by=_actor(data, 'requested_by', default='admin'),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('认知运行时语音播报失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if result.get('ok'):
            return jsonify({'status': 'ok', 'result': result})
        code = str(result.get('code') or 'failed')
        http_status = {'invalid': 400, 'llm_failed': 400, 'paused': 409,
                       'lease_busy': 409, 'synthesize': 502, 'play': 502}.get(code, 500)
        return jsonify({'status': 'error', 'error': result.get('error') or '播报失败',
                        'code': code, 'result': result}), http_status

    @bp.route('/api/mind/notify', methods=['POST'])
    def api_notify():
        data = request.get_json(silent=True) or {}
        try:
            result = service.actions.notify_admin(
                title=str(data.get('title') or ''),
                content=str(data.get('content') or ''),
                level=str(data.get('level') or 'warning'),
                meta=data.get('meta') if isinstance(data.get('meta'), dict) else None,
                requested_by=_actor(data, 'requested_by', default='admin'),
                require_receipt=bool(data.get('require_receipt')),
                receipt_timeout_seconds=data.get('receipt_timeout_seconds', 300),
                max_escalations=data.get('max_escalations', 2),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('认知运行时通知发送失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if result.get('ok'):
            return jsonify({'status': 'ok', 'result': result})
        code = str(result.get('code') or 'failed')
        http_status = 400 if code == 'invalid' else 409 if code == 'paused' else 502
        return jsonify({'status': 'error', 'error': result.get('error') or '通知发送失败',
                        'code': code, 'result': result}), http_status

    # -- 通知回执与逐级升级（阶段 5） --------------------------------------
    @bp.route('/api/mind/notifications', methods=['GET'])
    def api_notifications():
        limit = _as_int(request.args.get('limit'), 30, 1, 200)
        status = str(request.args.get('status') or '').strip()
        try:
            items = service.store.list_notifications(limit=limit, status=status)
            return jsonify({'status': 'ok', 'notifications': items})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取通知回执失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/notifications/<nid>/ack', methods=['POST'])
    def api_notification_ack(nid: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.actions.acknowledge_notification(
                nid, by=_actor(data, 'by', 'approver', 'requested_by', default='admin'),
                note=str(data.get('note') or ''),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('确认通知回执失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            http_status = 404 if result.get('code') == 'not_found' else 400
            return jsonify({'status': 'error', 'error': result.get('error') or '确认失败',
                            'code': result.get('code') or 'invalid'}), http_status
        return jsonify({'status': 'ok', 'result': result,
                        'notification': result.get('notification'), 'action': result.get('action')})

    @bp.route('/api/mind/notifications/escalate', methods=['POST'])
    def api_notifications_escalate():
        try:
            outcomes = service.actions.escalate_notifications()
            return jsonify({'status': 'ok', 'outcomes': outcomes})
        except Exception as exc:  # noqa: BLE001
            logger.exception('通知升级检查失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    # -- 权限模型（阶段 3：默认普通用户；管理员可授权持久启用、可收回） ----
    def _super_admin_session_ok() -> bool:
        """管理员权限授予/收回属于敏感操作：已登录会话必须是内置超级管理员 admin。

        无登录态上下文的场景（蓝图单元测试或嵌入方自行鉴权）保持兼容，交给上游鉴权兜底。
        """
        try:
            if has_request_context() and session.get('logged_in'):
                return str(session.get('user') or '').strip() == 'admin'
        except Exception:  # noqa: BLE001
            return False
        return True

    def _action_http_status(result: dict) -> int:
        if result.get('ok'):
            return 200
        code = str(result.get('code') or 'failed')
        return {
            'invalid': 400, 'llm_failed': 400, 'not_found': 404,
            'transcribe_failed': 400, 'capture_failed': 400,
            'paused': 409, 'privilege_required': 409, 'lease_busy': 409,
            'expired': 409, 'max_turns': 409,
            'synthesize': 502, 'play': 502, 'failed': 502,
        }.get(code, 500)

    # -- 现场多轮对话 speak.live（阶段 5） ---------------------------------
    @bp.route('/api/mind/live', methods=['GET'])
    def api_live_sessions():
        limit = _as_int(request.args.get('limit'), 20, 1, 100)
        status = str(request.args.get('status') or '').strip()
        try:
            return jsonify({'status': 'ok', 'sessions': service.store.list_live_sessions(limit=limit, status=status)})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取现场对话失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/live/start', methods=['POST'])
    def api_live_start():
        data = request.get_json(silent=True) or {}
        try:
            result = service.actions.live_start(
                situation=str(data.get('situation') or ''),
                text=str(data.get('text') or ''),
                purpose=str(data.get('purpose') or 'warn'),
                node=str(data.get('node') or ''),
                loud=bool(data.get('loud', True)),
                max_turns=data.get('max_turns'),
                max_seconds=data.get('max_seconds'),
                requested_by=_actor(data, 'requested_by', default='admin'),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('启动现场对话失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if result.get('ok'):
            return jsonify({'status': 'ok', 'result': result, 'session': result.get('session')}), 201
        code = str(result.get('code') or 'failed')
        http_status = _action_http_status(result)
        return jsonify({'status': 'error', 'error': result.get('error') or '启动现场对话失败',
                        'code': code, 'result': result}), http_status

    @bp.route('/api/mind/live/<sid>/turn', methods=['POST'])
    def api_live_turn(sid: str):
        if request.content_length and request.content_length > MAX_LIVE_TURN_BODY_BYTES:
            return jsonify({'status': 'error', 'code': 'invalid',
                            'error': '请求体过大（现场音频 base64 上限约 8 MB）'}), 413
        data = request.get_json(silent=True) or {}
        try:
            result = service.actions.live_turn(
                sid,
                utterance=str(data.get('utterance') or ''),
                audio_b64=str(data.get('audio_b64') or data.get('audio_base64') or ''),
                audio_format=str(data.get('audio_format') or 'wav'),
                listen_seconds=data.get('listen_seconds'),
                requested_by=_actor(data, 'requested_by', default='admin'),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('现场对话轮次失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if result.get('ok'):
            return jsonify({'status': 'ok', 'result': result, 'session': result.get('session')})
        return jsonify({'status': 'error', 'error': result.get('error') or '现场对话失败',
                        'code': result.get('code') or 'failed', 'result': result,
                        'session': result.get('session')}), _action_http_status(result)

    @bp.route('/api/mind/live/<sid>/listen', methods=['POST'])
    def api_live_listen_start(sid: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.actions.live_listen_start(
                sid, seconds=data.get('seconds', 4),
                requested_by=_actor(data, 'requested_by', default='admin'),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('下发远端现场听写失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if result.get('ok'):
            return jsonify({'status': 'ok', 'pending': True, 'result': result})
        code = str(result.get('code') or 'failed')
        http_status = 403 if code == 'privilege_required' else 404 if code in ('not_found',) else 400
        return jsonify({'status': 'error', 'error': result.get('error') or '下发远端听写失败',
                        'code': code, 'result': result}), http_status

    @bp.route('/api/mind/live/<sid>/listen/<int:command_id>', methods=['GET'])
    def api_live_listen_result(sid: str, command_id: int):
        try:
            result = service.actions.live_listen_result(sid, command_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取远端现场听写结果失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if result.get('ok'):
            return jsonify({'status': 'ok', 'pending': bool(result.get('pending')),
                            'result': result, 'session': result.get('session')})
        code = str(result.get('code') or 'failed')
        http_status = 404 if code in ('not_found',) else 403 if code == 'privilege_required' else 400
        return jsonify({'status': 'error', 'error': result.get('error') or '远端现场听写失败',
                        'code': code, 'result': result, 'session': result.get('session')}), http_status

    @bp.route('/api/mind/live/<sid>/end', methods=['POST'])
    def api_live_end(sid: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.actions.live_end(
                sid, reason=str(data.get('reason') or 'admin_stopped'),
                requested_by=_actor(data, 'requested_by', default='admin'),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('结束现场对话失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if result.get('ok'):
            return jsonify({'status': 'ok', 'result': result, 'session': result.get('session')})
        http_status = 404 if result.get('code') == 'not_found' else 400
        return jsonify({'status': 'error', 'error': result.get('error') or '结束失败',
                        'code': result.get('code') or 'invalid'}), http_status

    @bp.route('/api/mind/privileges', methods=['GET'])
    def api_privileges():
        try:
            return jsonify({'status': 'ok', 'privileges': service.actions.privilege_status()})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取认知运行时权限失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/privileges/grant', methods=['POST'])
    def api_privileges_grant():
        data = request.get_json(silent=True) or {}
        if not _super_admin_session_ok():
            return jsonify({'status': 'error', 'code': 'super_admin_required',
                            'error': '只有内置超级管理员 admin 可以授予认知运行时管理员权限'}), 403
        if data.get('confirm') is not True:
            return jsonify({'status': 'error',
                            'error': '授权管理员权限需要在请求中明确 confirm: true'}), 400
        try:
            result = service.actions.configure_privilege(
                grant=True, requested_by=_actor(data, 'requested_by', default='admin'),
                note=str(data.get('note') or ''),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('授权管理员权限失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            return jsonify({'status': 'error', 'error': result.get('error') or '授权失败',
                            'result': result}), 400
        return jsonify({'status': 'ok', 'result': result, 'privileges': result.get('privilege')})

    @bp.route('/api/mind/privileges/revoke', methods=['POST'])
    def api_privileges_revoke():
        data = request.get_json(silent=True) or {}
        if not _super_admin_session_ok():
            return jsonify({'status': 'error', 'code': 'super_admin_required',
                            'error': '只有内置超级管理员 admin 可以收回认知运行时管理员权限'}), 403
        try:
            result = service.actions.configure_privilege(
                grant=False, requested_by=_actor(data, 'requested_by', default='admin'),
                note=str(data.get('note') or ''),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('收回管理员权限失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            return jsonify({'status': 'error', 'error': result.get('error') or '收回失败',
                            'result': result}), 400
        return jsonify({'status': 'ok', 'result': result, 'privileges': result.get('privilege')})

    # -- 常设规则（管理员事先建立的授权策略） -----------------------------
    @bp.route('/api/mind/rules', methods=['GET'])
    def api_rules():
        try:
            return jsonify({'status': 'ok', 'rules': service.store.list_rules(limit=100)})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取常设规则失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/rules', methods=['POST'])
    def api_create_rule():
        data = request.get_json(silent=True) or {}
        conditions = data.get('conditions') if isinstance(data.get('conditions'), dict) else {}
        # 也允许扁平字段直接描述条件，便于页面表单提交
        for key in ('min_salience', 'node', 'hours', 'payload'):
            if key in data and key not in conditions:
                conditions[key] = data.get(key)
        action_params = data.get('action_params') if isinstance(data.get('action_params'), dict) else {}
        if isinstance(data.get('situation'), str) and 'situation' not in action_params:
            action_params['situation'] = data.get('situation')
        if isinstance(data.get('content'), str) and 'content' not in action_params:
            action_params['content'] = data.get('content')
        if isinstance(data.get('title'), str) and 'title' not in action_params:
            action_params['title'] = data.get('title')
        if 'loud' in data and 'loud' not in action_params:
            action_params['loud'] = bool(data.get('loud'))
        for key in ('purpose', 'level', 'max_turns', 'max_seconds', 'require_receipt',
                    'receipt_timeout_seconds', 'max_escalations'):
            if key in data and key not in action_params:
                action_params[key] = data.get(key)
        try:
            result = service.actions.create_rule(
                name=str(data.get('name') or ''),
                event_type=str(data.get('event_type') or data.get('event') or ''),
                action=str(data.get('action') or ''),
                conditions=conditions,
                action_params=action_params,
                cooldown_seconds=data.get('cooldown_seconds', 300),
                max_per_hour=data.get('max_per_hour', 3),
                enabled=bool(data.get('enabled', True)),
                requested_by=_actor(data, 'requested_by', default='admin'),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('创建常设规则失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            return jsonify({'status': 'error', 'error': result.get('error') or '创建规则失败',
                            'code': result.get('code') or 'invalid'}), 400
        return jsonify({'status': 'ok', 'rule': result.get('rule')}), 201

    @bp.route('/api/mind/rules/<rid>/toggle', methods=['POST'])
    def api_toggle_rule(rid: str):
        data = request.get_json(silent=True) or {}
        enabled = data.get('enabled')
        if enabled is None:
            existing = service.store.get_rule(rid)
            if existing is None:
                return jsonify({'status': 'error', 'error': '常设规则不存在'}), 404
            enabled = not bool(existing.get('enabled'))
        try:
            result = service.actions.toggle_rule(rid, bool(enabled),
                                                 actor=_actor(data, 'requested_by', 'actor', default='admin'))
        except Exception as exc:  # noqa: BLE001
            logger.exception('更新常设规则失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            return jsonify({'status': 'error', 'error': result.get('error') or '更新失败'}), 404
        return jsonify({'status': 'ok', 'rule': result.get('rule')})

    @bp.route('/api/mind/rules/<rid>/delete', methods=['POST'])
    def api_delete_rule(rid: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.actions.delete_rule(
                rid, actor=_actor(data, 'requested_by', 'actor', default='admin'))
        except Exception as exc:  # noqa: BLE001
            logger.exception('删除常设规则失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            return jsonify({'status': 'error', 'error': result.get('error') or '删除失败'}), 404
        return jsonify({'status': 'ok', 'rule_id': result.get('rule_id')})

    @bp.route('/api/mind/rules/audits', methods=['GET'])
    def api_rule_audits():
        limit = _as_int(request.args.get('limit'), 30, 1, 200)
        rule_id = str(request.args.get('rule_id') or '').strip()
        try:
            items = service.store.list_rule_audits(rule_id=rule_id, limit=limit)
            return jsonify({'status': 'ok', 'audits': items})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取规则审计失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    # -- L3 审批流：提出 → 批准 / 拒绝 ------------------------------------
    @bp.route('/api/mind/actions/propose', methods=['POST'])
    def api_action_propose():
        data = request.get_json(silent=True) or {}
        try:
            loud = data.get('loud')
            result = service.actions.propose(
                str(data.get('action') or 'speak.warn'),
                situation=str(data.get('situation') or ''),
                text=str(data.get('text') or ''),
                purpose=str(data.get('purpose') or ''),
                loud=bool(loud) if loud is not None else None,
                node=str(data.get('node') or ''),
                reason=str(data.get('reason') or ''),
                requested_by=_actor(data, 'requested_by', default='mind'),
                max_turns=data.get('max_turns'),
                max_seconds=data.get('max_seconds'),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('提出待批准动作失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            return jsonify({'status': 'error', 'error': result.get('error') or '提出失败',
                            'code': result.get('code') or 'invalid'}), 400
        return jsonify({'status': 'ok', 'result': result, 'action': result.get('action')}), 201

    @bp.route('/api/mind/actions/<aid>/approve', methods=['POST'])
    def api_action_approve(aid: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.actions.approve(
                aid, approver=_actor(data, 'approver', 'requested_by', default='admin'),
                note=str(data.get('note') or ''),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('批准动作失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        http_status = _action_http_status(result)
        if result.get('ok'):
            return jsonify({'status': 'ok', 'result': result, 'action': result.get('action')})
        return jsonify({'status': 'error', 'error': result.get('error') or '批准执行失败',
                        'code': result.get('code') or 'failed', 'result': result}), http_status

    @bp.route('/api/mind/actions/<aid>/deny', methods=['POST'])
    def api_action_deny(aid: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.actions.deny(
                aid, approver=_actor(data, 'approver', 'requested_by', default='admin'),
                note=str(data.get('note') or ''),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('拒绝动作失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        http_status = _action_http_status(result)
        if result.get('ok'):
            return jsonify({'status': 'ok', 'result': result, 'action': result.get('action')})
        return jsonify({'status': 'error', 'error': result.get('error') or '拒绝失败',
                        'code': result.get('code') or 'failed'}), http_status

    # -- 自学习（阶段 4：回放评测 / 阈值自适应 / 技能提炼影子提案 / 记忆冲突） ----
    @bp.route('/api/mind/learning', methods=['GET'])
    def api_learning():
        try:
            return jsonify({'status': 'ok', 'learning': service.learning.snapshot()})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取自学习状态失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/learning/eval', methods=['POST'])
    def api_learning_eval():
        try:
            metrics = service.learning.evaluate_replay(persist=True)
            return jsonify({'status': 'ok', 'metrics': metrics})
        except Exception as exc:  # noqa: BLE001
            logger.exception('回放评测失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/learning/run', methods=['POST'])
    def api_learning_run():
        try:
            summary = service.learning.run_cycle(persist_eval=True)
            return jsonify({'status': 'ok', 'summary': summary})
        except Exception as exc:  # noqa: BLE001
            logger.exception('运行自学习失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/proposals', methods=['GET'])
    def api_proposals():
        kind = str(request.args.get('kind') or '').strip()
        status = str(request.args.get('status') or '').strip()
        limit = _as_int(request.args.get('limit'), 30, 1, 200)
        try:
            items = service.store.list_proposals(kind=kind, status=status, limit=limit)
            return jsonify({'status': 'ok', 'proposals': items})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取影子提案失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    def _proposal_result_response(result: dict, action_name: str):
        if result.get('ok'):
            return jsonify({'status': 'ok', 'result': result, 'proposal': result.get('proposal')})
        code = str(result.get('code') or 'invalid')
        http_status = {'not_found': 404, 'invalid': 400}.get(code, 500)
        return jsonify({'status': 'error', 'error': result.get('error') or f'{action_name}失败',
                        'code': code}), http_status

    @bp.route('/api/mind/proposals/<pid>/promote', methods=['POST'])
    def api_proposal_promote(pid: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.learning.promote_proposal(
                pid, approver=_actor(data, 'approver', 'requested_by', default='admin'),
                note=str(data.get('note') or ''),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('晋升影子提案失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return _proposal_result_response(result, '晋升')

    @bp.route('/api/mind/proposals/<pid>/reject', methods=['POST'])
    def api_proposal_reject(pid: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.learning.reject_proposal(
                pid, actor=_actor(data, 'approver', 'requested_by', default='admin'),
                note=str(data.get('note') or ''),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('拒绝影子提案失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return _proposal_result_response(result, '拒绝')

    @bp.route('/api/mind/proposals/<pid>/rollback', methods=['POST'])
    def api_proposal_rollback(pid: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.learning.rollback_proposal(
                pid, actor=_actor(data, 'approver', 'requested_by', default='admin'),
                note=str(data.get('note') or ''),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('回滚提案失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return _proposal_result_response(result, '回滚')

    @bp.route('/api/mind/memories/conflicts', methods=['GET'])
    def api_memory_conflicts():
        status = str(request.args.get('status') if request.args.get('status') is not None else 'pending').strip()
        kind = str(request.args.get('kind') or '').strip()
        try:
            items = service.store.list_memory_conflicts(status=status, kind=kind, limit=100)
            return jsonify({'status': 'ok', 'conflicts': items})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取记忆冲突失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/memories/conflicts/<int:cid>/resolve', methods=['POST'])
    def api_memory_conflict_resolve(cid: int):
        data = request.get_json(silent=True) or {}
        if 'accept' not in data or not isinstance(data.get('accept'), bool):
            return jsonify({'status': 'error', 'error': '需要明确 accept: true（采纳新说法）或 false（保留旧知识）'}), 400
        try:
            result = service.learning.resolve_conflict(
                cid, bool(data.get('accept')),
                resolved_by=_actor(data, 'resolved_by', 'approver', default='admin'),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('裁决记忆冲突失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            code = str(result.get('code') or 'invalid')
            http_status = {'not_found': 404, 'invalid': 400}.get(code, 500)
            return jsonify({'status': 'error', 'error': result.get('error') or '裁决失败',
                            'code': code}), http_status
        return jsonify({'status': 'ok', 'result': result,
                        'conflict': result.get('conflict'), 'memory': result.get('memory')})

    # -- 治理策略 / 运行指标 / 健康检查 / 技能迁移 ---------------------------
    @bp.route('/api/mind/governance', methods=['GET', 'POST'])
    def api_governance():
        if request.method == 'GET':
            try:
                return jsonify({'status': 'ok', 'governance': service.public_settings(),
                                'on_call_now': service.current_on_call()})
            except Exception as exc:  # noqa: BLE001
                logger.exception('读取认知运行时治理策略失败')
                return jsonify({'status': 'error', 'error': str(exc)}), 500
        data = request.get_json(silent=True) or {}
        try:
            result = service.update_governance(
                data, actor=_actor(data, 'actor', 'requested_by', default='admin'))
        except Exception as exc:  # noqa: BLE001
            logger.exception('更新认知运行时治理策略失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            return jsonify({'status': 'error', 'error': result.get('error') or '更新治理策略失败',
                            'code': result.get('code') or 'invalid'}), 400
        return jsonify({'status': 'ok', 'result': result, 'governance': result.get('settings'),
                        'on_call_now': service.current_on_call()})

    @bp.route('/api/mind/metrics', methods=['GET'])
    def api_metrics():
        try:
            return jsonify({'status': 'ok', 'metrics': service.metrics()})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取认知运行时运行指标失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/health', methods=['GET'])
    def api_health():
        try:
            return jsonify({'status': 'ok', 'health': service.health_snapshot(),
                            'runtime': service.status()})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取认知运行时健康状态失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/health/run', methods=['POST'])
    def api_health_run():
        try:
            health = service.health.run() if service.health is not None else None
            if health is not None:
                now = float(service._clock())
                service.store.set_setting('last_health_at', now, now=now)
                service.store.set_setting('last_health', health, now=now)
            return jsonify({'status': 'ok', 'health': health})
        except Exception as exc:  # noqa: BLE001
            logger.exception('手动执行健康检查失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/skills/export', methods=['GET', 'POST'])
    def api_skills_export():
        data = request.get_json(silent=True) or {}
        node = str(request.args.get('node') or data.get('node') or '').strip()
        try:
            package = service.learning.export_skills(node=node)
            return jsonify({'status': 'ok', 'package': package})
        except Exception as exc:  # noqa: BLE001
            logger.exception('导出认知运行时技能失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/skills/import', methods=['POST'])
    def api_skills_import():
        data = request.get_json(silent=True) or {}
        package = data.get('package') if isinstance(data.get('package'), dict) else data
        node = str(data.get('node') or '').strip()
        try:
            result = service.learning.import_skills(
                package, node=node, actor=_actor(data, 'actor', 'requested_by', default='admin'))
        except Exception as exc:  # noqa: BLE001
            logger.exception('导入认知运行时技能失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            return jsonify({'status': 'error', 'error': result.get('error') or '导入技能失败',
                            'code': result.get('code') or 'invalid'}), 400
        return jsonify({'status': 'ok', 'result': result})

    # -- 自主审议 / 内驱目标 / 跨天计划 / 只读假设验证（P7） -----------------
    @bp.route('/api/mind/autonomy', methods=['GET'])
    def api_autonomy():
        try:
            return jsonify({'status': 'ok', 'autonomy': service.autonomy.snapshot()})
        except Exception as exc:  # noqa: BLE001
            logger.exception('读取自主审议状态失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/autonomy/cycle', methods=['POST'])
    def api_autonomy_cycle():
        if service.paused:
            return jsonify({'status': 'error', 'code': 'paused', 'error': '认知运行时已急停'}), 409
        try:
            result = service.autonomy.run_cycle(trigger='manual')
            return jsonify({'status': 'ok', 'result': result,
                            'autonomy': service.autonomy.snapshot()})
        except Exception as exc:  # noqa: BLE001
            logger.exception('手动执行自主审议失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500

    @bp.route('/api/mind/autonomy/goals/<gid>/<action>', methods=['POST'])
    def api_autonomy_goal_action(gid: str, action: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.autonomy.goal_action(
                gid, action,
                actor=_actor(data, 'actor', 'approver', 'requested_by', default='admin'),
                note=str(data.get('note') or ''),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('操作自主目标失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            code = str(result.get('code') or 'invalid')
            http_status = {'not_found': 404, 'invalid': 400}.get(code, 500)
            return jsonify({'status': 'error', 'error': result.get('error') or '操作失败',
                            'code': code}), http_status
        return jsonify({'status': 'ok', 'result': result,
                        'goal': result.get('goal'), 'plan': result.get('plan')})

    @bp.route('/api/mind/autonomy/hypotheses/<hid>/verify', methods=['POST'])
    def api_autonomy_hypothesis_verify(hid: str):
        try:
            result = service.autonomy.verify_hypothesis(hid)
        except Exception as exc:  # noqa: BLE001
            logger.exception('验证自主假设失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            code = str(result.get('code') or 'invalid')
            http_status = {'not_found': 404, 'invalid': 400}.get(code, 500)
            return jsonify({'status': 'error', 'error': result.get('error') or '验证失败',
                            'code': code}), http_status
        return jsonify({'status': 'ok', 'result': result,
                        'hypothesis': result.get('hypothesis')})

    @bp.route('/api/mind/autonomy/plans/<pid>/steps/<sid>', methods=['POST'])
    def api_autonomy_plan_step(pid: str, sid: str):
        data = request.get_json(silent=True) or {}
        try:
            result = service.autonomy.update_plan_step(
                pid, sid, str(data.get('status') or ''),
                note=str(data.get('note') or ''),
                actor=_actor(data, 'actor', 'approver', 'requested_by', default='admin'),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception('更新跨天计划步骤失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        if not result.get('ok'):
            code = str(result.get('code') or 'invalid')
            http_status = {'not_found': 404, 'invalid': 400}.get(code, 500)
            return jsonify({'status': 'error', 'error': result.get('error') or '更新失败',
                            'code': code}), http_status
        return jsonify({'status': 'ok', 'result': result, 'plan': result.get('plan')})

    return bp
