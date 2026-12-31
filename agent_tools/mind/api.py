"""认知运行时的 HTTP 接口与页面（沿用 Web 后台登录态，由 app.py 的全局鉴权保护）。"""
from __future__ import annotations

import logging
from typing import Any

from flask import Blueprint, jsonify, render_template, request

logger = logging.getLogger('mind.api')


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
                        'actions': [], 'leases': [], 'catalog': {}, 'risk_levels': {}}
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
                requested_by=str(data.get('requested_by') or 'admin'),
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
                requested_by=str(data.get('requested_by') or 'admin'),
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

    return bp
