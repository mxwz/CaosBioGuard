"""Agent 中心的 HTTP 接口与页面。"""
from __future__ import annotations

import logging

from flask import Blueprint, jsonify, render_template, request

from .service import AgencyService
from .store import AgencyStoreError

logger = logging.getLogger('agency.api')


def create_agency_blueprint(service: AgencyService, version_text: str = '') -> Blueprint:
    bp = Blueprint('agency', __name__)

    @bp.route('/agents')
    def agents_page():
        try:
            snapshot = service.snapshot()
        except Exception:
            logger.exception('加载 Agent 中心失败')
            snapshot = {'agents': [], 'counts': {}, 'providers': [], 'catalog': [], 'runtime': {}, 'runs': []}
        return render_template('agents.html', snapshot=snapshot, version_text=version_text)

    @bp.route('/api/agents', methods=['GET'])
    def api_snapshot():
        try:
            data = service.snapshot()
        except Exception as exc:
            logger.exception('读取 Agent 名册失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return jsonify({'status': 'ok', **data})

    @bp.route('/api/agents', methods=['POST'])
    def api_create():
        data = request.get_json(silent=True) or {}
        try:
            agent = service.create_agent(data)
        except AgencyStoreError as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 400
        except Exception as exc:
            logger.exception('新建 Agent 失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return jsonify({'status': 'ok', 'agent': agent}), 201

    @bp.route('/api/agents/runtime', methods=['GET', 'PATCH', 'POST'])
    def api_runtime():
        if request.method == 'GET':
            return jsonify({'status': 'ok', 'runtime': service.public_runtime_settings()})
        data = request.get_json(silent=True) or {}
        try:
            runtime = service.update_runtime_settings(data)
        except ValueError as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 400
        except Exception as exc:
            logger.exception('保存运行参数失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return jsonify({'status': 'ok', 'runtime': service.public_runtime_settings(), 'saved': runtime})

    @bp.route('/api/agents/<agent_id>', methods=['GET'])
    def api_get(agent_id):
        agent = service.store.get_agent(agent_id)
        if not agent:
            return jsonify({'status': 'error', 'error': 'Agent 不存在'}), 404
        agent['last_run'] = service.store.last_run(agent_id)
        return jsonify({'status': 'ok', 'agent': agent})

    @bp.route('/api/agents/<agent_id>', methods=['PATCH', 'POST'])
    def api_update(agent_id):
        data = request.get_json(silent=True) or {}
        try:
            agent = service.update_agent(agent_id, data)
        except AgencyStoreError as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 400
        except Exception as exc:
            logger.exception('更新 Agent 失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return jsonify({'status': 'ok', 'agent': agent})

    @bp.route('/api/agents/<agent_id>', methods=['DELETE'])
    def api_delete(agent_id):
        try:
            deleted = service.delete_agent(agent_id)
        except AgencyStoreError as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 400
        if not deleted:
            return jsonify({'status': 'error', 'error': 'Agent 不存在'}), 404
        return jsonify({'status': 'ok'})

    @bp.route('/api/agents/<agent_id>/toggle', methods=['POST'])
    def api_toggle(agent_id):
        data = request.get_json(silent=True) or {}
        agent = service.store.get_agent(agent_id)
        if not agent:
            return jsonify({'status': 'error', 'error': 'Agent 不存在'}), 404
        enabled = bool(data.get('enabled', not agent.get('enabled')))
        try:
            updated = service.update_agent(agent_id, {'enabled': enabled})
        except AgencyStoreError as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 400
        return jsonify({'status': 'ok', 'agent': updated})

    @bp.route('/api/agents/<agent_id>/run', methods=['POST'])
    def api_run(agent_id):
        data = request.get_json(silent=True) or {}
        kwargs = {
            'goal': str(data.get('goal') or ''),
            'arguments': data.get('arguments') or {},
            'trigger': str(data.get('trigger') or 'web'),
            'confirmed': bool(data.get('confirmed')),
            'intent': str(data.get('intent') or ''),
            'force': bool(data.get('force')),
        }
        try:
            if data.get('async_mode'):
                result = service.start_run_async(agent_id, **kwargs)
            else:
                result = service.run(agent_id, **kwargs)
        except Exception as exc:
            logger.exception('运行 Agent 失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return jsonify(result)

    @bp.route('/api/agents/runs/<run_id>/cancel', methods=['POST'])
    def api_cancel_run(run_id):
        try:
            cancelled = service.cancel_run(run_id)
        except Exception as exc:
            logger.exception('取消 Agent 运行失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        run = service.store.get_run(run_id)
        if not cancelled and run is None:
            return jsonify({'status': 'error', 'error': '运行记录不存在'}), 404
        return jsonify({
            'status': 'ok', 'cancelled': bool(cancelled),
            'active': service.is_run_active(run_id),
            'run': run,
        })

    @bp.route('/api/agents/dispatch', methods=['POST'])
    def api_dispatch():
        data = request.get_json(silent=True) or {}
        goal = str(data.get('goal') or '').strip()
        if not goal:
            return jsonify({'status': 'error', 'error': '请描述要让 Agent 做什么'}), 400
        try:
            result = service.dispatch(
                goal,
                agent_id=str(data.get('agent_id') or ''),
                arguments=data.get('arguments') or {},
                parallel=bool(data.get('parallel')),
            )
        except Exception as exc:
            logger.exception('主 Agent 派单失败')
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return jsonify(result)

    @bp.route('/api/agents/runs', methods=['GET'])
    def api_runs():
        agent_id = request.args.get('agent_id', '')
        limit = request.args.get('limit', 50)
        try:
            runs = service.store.list_runs(agent_id, int(limit), include_output=False)
        except Exception as exc:
            return jsonify({'status': 'error', 'error': str(exc)}), 500
        return jsonify({'status': 'ok', 'runs': runs})

    @bp.route('/api/agents/runs/<run_id>', methods=['GET'])
    def api_run_detail(run_id):
        run = service.store.get_run(run_id)
        if not run:
            return jsonify({'status': 'error', 'error': '运行记录不存在'}), 404
        return jsonify({'status': 'ok', 'run': run})

    @bp.route('/api/agents/catalog', methods=['GET'])
    def api_catalog():
        try:
            catalog = service.system.catalog.list()
        except Exception:
            catalog = []
        return jsonify({'status': 'ok', 'catalog': catalog})

    return bp