"""统计一级菜单：Token 用量、工具调用与工具事件明细。"""
from __future__ import annotations

from typing import Any

from flask import Blueprint, jsonify, redirect, render_template, request, url_for


def _int_arg(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = request.args.get(name, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


def create_stats_blueprint(telemetry, version_text: str = '') -> Blueprint:
    bp = Blueprint('stats', __name__)

    @bp.route('/stats')
    def index():
        return redirect(url_for('stats.tokens_page'))

    @bp.route('/stats/tokens')
    def tokens_page():
        return render_template('stats/tokens.html', version_text=version_text)

    @bp.route('/stats/tools')
    def tools_page():
        return render_template('stats/tools.html', version_text=version_text)

    @bp.route('/api/stats/usage')
    def usage_api():
        days = _int_arg('days', 30, 1, 365)
        source = str(request.args.get('source') or '').strip()
        model = str(request.args.get('model') or '').strip()
        return jsonify({'status': 'ok', **telemetry.usage_report(days=days, source=source, model=model)})

    @bp.route('/api/stats/tools')
    def tools_api():
        days = _int_arg('days', 30, 1, 365)
        status = str(request.args.get('status') or '').strip()
        tool = str(request.args.get('tool') or '').strip()
        limit = _int_arg('limit', 200, 1, 1000)
        return jsonify({
            'status': 'ok',
            **telemetry.tool_report(days=days, status=status, tool=tool, limit=limit),
        })

    @bp.route('/api/stats/tools/<call_id>')
    def tool_detail_api(call_id: str):
        detail = telemetry.tool_call(call_id)
        if detail is None:
            return jsonify({'status': 'error', 'error': '工具调用不存在'}), 404
        return jsonify({'status': 'ok', 'call': detail})

    @bp.app_context_processor
    def _stats_globals() -> dict[str, Any]:
        return {'stats_version': version_text}

    return bp