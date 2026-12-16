"""AI 助手 HTTP 层：页面数据、会话接口、SSE 对话、附件上传与模型服务设置。"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterator, List, Optional

from flask import (
    Blueprint, Response, current_app, flash, jsonify, redirect, render_template,
    request, send_file, session, stream_with_context, url_for,
)
from werkzeug.utils import secure_filename

from .mcp_client import MCPClient
from .providers import ProviderClient, ProviderError, list_presets
from .render import render_markdown

IMAGE_EXTS = {'png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp'}
TEXT_EXTS = {
    'txt', 'md', 'markdown', 'json', 'csv', 'log', 'ini', 'yaml', 'yml',
    'py', 'js', 'ts', 'html', 'css', 'sql', 'xml', 'conf', 'toml',
}
PDF_EXTS = {'pdf'}
MAX_UPLOAD_BYTES = 12 * 1024 * 1024

DEFAULT_DIFY = {
    'enabled': False,
    'embed_url': '',
    'embed_code': '',
    'title': 'Dify 智能助手',
    'note': '知识库问答 · 由 Dify 提供',
}


# ---------------------------------------------------------------------------
# Dify 嵌入解析
# ---------------------------------------------------------------------------

def parse_embed(text: str) -> str:
    """从 Dify「嵌入网站」代码或裸链接里取出 iframe 地址。"""
    raw = (text or '').strip()
    if not raw:
        return ''
    url = ''
    if '<' in raw:
        match = re.search(r'src\s*=\s*["\']([^"\']+)["\']', raw, re.IGNORECASE)
        if match:
            url = match.group(1).strip()
    elif raw.lower().startswith(('http://', 'https://')):
        url = raw
    else:
        match = re.search(r'https?://[^\s"\'<>]+', raw)
        if match:
            url = match.group(0)
    if not url:
        raise ValueError('没有从嵌入代码里找到 src 地址')
    if not url.lower().startswith(('http://', 'https://')):
        raise ValueError('嵌入地址必须是 http/https 链接')
    return url


def dify_config(store) -> Dict[str, Any]:
    data = store.get_setting('dify', {}) or {}
    config = dict(DEFAULT_DIFY)
    if isinstance(data, dict):
        config.update({k: v for k, v in data.items() if k in DEFAULT_DIFY})
    return config


# ---------------------------------------------------------------------------
# 蓝图
# ---------------------------------------------------------------------------

def create_assistant_blueprint(store, service, runner, config_manager, db_manager,
                               base_dir: str, version_text: str = '') -> Blueprint:
    bp = Blueprint('assistant', __name__)
    upload_root = os.path.join(base_dir, 'web_admin', 'data', 'assistant_uploads')
    os.makedirs(upload_root, exist_ok=True)

    # ------------------------------------------------------------------
    # 页面数据
    # ------------------------------------------------------------------
    @bp.route('/api/assistant/bootstrap', methods=['GET'])
    def bootstrap():
        runner.refresh()
        providers = store.list_providers()
        default_id = next((p['id'] for p in providers if p.get('is_default') and p.get('enabled')), '')
        if not default_id:
            default_id = next((p['id'] for p in providers if p.get('enabled')), '')
        catalog = runner.catalog()
        summary = {'builtin': 0, 'skill': 0, 'mcp': 0}
        for item in catalog:
            summary[item['source']] = summary.get(item['source'], 0) + 1
        return jsonify({
            'providers': [
                {k: p.get(k) for k in ('id', 'name', 'kind', 'model', 'models', 'vision', 'enabled', 'is_default')}
                for p in providers
            ],
            'default_provider': default_id,
            'conversations': store.list_conversations(),
            'dify': dify_config(store),
            'tools': {'total': len(catalog), **summary},
            'user': session.get('user', 'admin'),
            'settings_url': url_for('model_center.providers_page'),
        })

    # ------------------------------------------------------------------
    # 会话
    # ------------------------------------------------------------------
    @bp.route('/api/assistant/conversations', methods=['GET'])
    def list_conversations():
        query = request.args.get('q') or ''
        return jsonify({'conversations': store.list_conversations(query=query)})

    @bp.route('/api/assistant/conversations', methods=['POST'])
    def create_conversation():
        data = request.get_json(silent=True) or {}
        conversation = store.create_conversation(
            title=data.get('title') or '新对话',
            provider_id=data.get('provider_id') or '',
            model=data.get('model') or '',
        )
        return jsonify({'conversation': conversation}), 201

    @bp.route('/api/assistant/conversations/<conversation_id>', methods=['PATCH'])
    def rename_conversation(conversation_id):
        if not store.get_conversation(conversation_id):
            return jsonify({'error': '会话不存在'}), 404
        data = request.get_json(silent=True) or {}
        store.rename_conversation(conversation_id, data.get('title') or '')
        return jsonify({'conversation': store.get_conversation(conversation_id)})

    @bp.route('/api/assistant/conversations/<conversation_id>', methods=['DELETE'])
    def delete_conversation(conversation_id):
        store.delete_conversation(conversation_id)
        return jsonify({'ok': True})

    @bp.route('/api/assistant/conversations/<conversation_id>/messages', methods=['GET'])
    def conversation_messages(conversation_id):
        conversation = store.get_conversation(conversation_id)
        if conversation is None:
            return jsonify({'error': '会话不存在'}), 404
        messages = [_serialize_message(row, runner) for row in store.list_messages(conversation_id)]
        return jsonify({'conversation': conversation, 'messages': messages})

    @bp.route('/api/assistant/conversations/<conversation_id>/messages', methods=['DELETE'])
    def clear_conversation_messages(conversation_id):
        if store.get_conversation(conversation_id) is None:
            return jsonify({'error': '会话不存在'}), 404
        service.cancel(conversation_id=conversation_id)
        removed = store.clear_messages(conversation_id)
        return jsonify({'ok': True, 'removed': removed})

    @bp.route('/api/assistant/conversations/<conversation_id>/context', methods=['GET'])
    def conversation_context(conversation_id):
        conversation = store.get_conversation(conversation_id)
        if conversation is None:
            return jsonify({'error': '会话不存在'}), 404
        stats = service.context_stats(conversation_id)
        return jsonify({'conversation': conversation, 'context': stats})

    @bp.route('/api/assistant/messages/<message_id>', methods=['DELETE'])
    def delete_message(message_id):
        message = store.get_message(message_id)
        if message is None:
            return jsonify({'error': '消息不存在'}), 404
        service.cancel(message_id=message_id)
        ok = store.delete_message(message_id)
        return jsonify({'ok': bool(ok), 'conversation_id': message.get('conversation_id') or ''})

    # ------------------------------------------------------------------
    # 对话流
    # ------------------------------------------------------------------
    @bp.route('/api/assistant/chat', methods=['POST'])
    def chat():
        data = request.get_json(silent=True) or {}
        runner.refresh()
        actor = session.get('user') or 'admin'
        events = service.stream_turn(
            conversation_id=data.get('conversation_id') or '',
            text=data.get('text') or '',
            attachment_ids=data.get('attachments') or [],
            provider_id=data.get('provider_id') or '',
            model=data.get('model') or '',
            actor=actor,
        )
        return _sse_response(events)

    @bp.route('/api/assistant/chat/resume', methods=['POST'])
    def chat_resume():
        data = request.get_json(silent=True) or {}
        runner.refresh()
        events = service.resume_turn(
            conversation_id=data.get('conversation_id') or '',
            message_id=data.get('message_id') or '',
            approve=bool(data.get('approve')),
            actor=session.get('user') or 'admin',
        )
        return _sse_response(events)

    @bp.route('/api/assistant/chat/cancel', methods=['POST'])
    def chat_cancel():
        data = request.get_json(silent=True) or {}
        message_id = data.get('message_id') or ''
        conversation_id = data.get('conversation_id') or ''
        cancelled = service.cancel(message_id=message_id, conversation_id=conversation_id)
        return jsonify({'ok': True, 'cancelled': bool(cancelled)})

    @bp.route('/api/assistant/chat/continue', methods=['POST'])
    def chat_continue():
        data = request.get_json(silent=True) or {}
        runner.refresh()
        events = service.continue_turn(
            conversation_id=data.get('conversation_id') or '',
            message_id=data.get('message_id') or '',
            actor=session.get('user') or 'admin',
        )
        return _sse_response(events)

    # ------------------------------------------------------------------
    # 附件
    # ------------------------------------------------------------------
    @bp.route('/api/assistant/upload', methods=['POST'])
    def upload():
        file = request.files.get('file')
        if file is None or not file.filename:
            return jsonify({'error': '没有收到文件'}), 400
        original_name = file.filename
        ext = original_name.rsplit('.', 1)[-1].lower() if '.' in original_name else ''
        if ext not in IMAGE_EXTS | TEXT_EXTS | PDF_EXTS:
            return jsonify({'error': f'暂不支持 .{ext or "未知"} 类型，可上传图片、文本、CSV/JSON 或 PDF'}), 400

        payload = file.read()
        if len(payload) > MAX_UPLOAD_BYTES:
            return jsonify({'error': '文件超过 12MB 限制'}), 400
        if not payload:
            return jsonify({'error': '文件内容为空'}), 400

        kind = 'image' if ext in IMAGE_EXTS else ('pdf' if ext in PDF_EXTS else 'text')
        mime = file.mimetype or ('image/png' if kind == 'image' else 'application/octet-stream')
        safe_name = secure_filename(original_name) or f'file.{ext}'
        upload_id = os.urandom(8).hex()
        path = os.path.join(upload_root, f'{upload_id}_{safe_name}')
        with open(path, 'wb') as handle:
            handle.write(payload)

        text = ''
        if kind == 'text':
            text = _decode_text(payload)
        elif kind == 'pdf':
            text, error = _extract_pdf(payload)
            if error:
                return jsonify({'error': error}), 400

        record = store.add_upload(original_name, path, mime, len(payload), kind, text)
        return jsonify({
            'upload': {
                'id': record['id'], 'name': record['name'], 'kind': record['kind'],
                'mime': record['mime'], 'size': record['size'],
                'preview_url': url_for('assistant.upload_file', upload_id=record['id']),
                'chars': len(text),
            }
        }), 201

    @bp.route('/api/assistant/uploads/<upload_id>', methods=['GET'])
    def upload_file(upload_id):
        record = store.get_upload(upload_id)
        if not record or not os.path.exists(record['path']):
            return jsonify({'error': '附件不存在'}), 404
        inline = record.get('kind') == 'image'
        return send_file(
            record['path'], mimetype=record.get('mime') or None,
            as_attachment=not inline, download_name=record['name'],
            max_age=3600,
        )

    # ------------------------------------------------------------------
    # 能力清单
    # ------------------------------------------------------------------
    @bp.route('/api/assistant/tools', methods=['GET'])
    def tools():
        runner.refresh()
        return jsonify({'tools': runner.catalog()})

    # ------------------------------------------------------------------
    # 提供商测试
    # ------------------------------------------------------------------
    @bp.route('/api/assistant/providers/test', methods=['POST'])
    def test_provider():
        data = request.get_json(silent=True) or {}
        provider_id = data.get('provider_id') or ''
        config: Dict[str, Any] = {
            'kind': data.get('kind') or 'openai',
            'base_url': data.get('base_url') or '',
            'model': data.get('model') or '',
            'api_key': data.get('api_key') or '',
            'temperature': 0,
            'max_tokens': 32,
        }
        if provider_id:
            stored = store.get_provider(provider_id, with_key=True)
            if stored is None:
                return jsonify({'ok': False, 'error': '提供商不存在'}), 404
            config['kind'] = config['kind'] or stored['kind']
            config['base_url'] = config['base_url'] or stored['base_url']
            config['model'] = config['model'] or stored['model']
            if not config['api_key']:
                config['api_key'] = stored.get('api_key') or ''
        if not config['base_url'] or not config['model']:
            return jsonify({'ok': False, 'error': '请先填写 Base URL 与模型名称'}), 400
        try:
            client = ProviderClient(config, timeout=(8, 45))
            result = client.complete('你是连通性测试助手，只回复“OK”。',
                                     [{'role': 'user', 'content': 'ping'}], max_tokens=16)
        except ProviderError as exc:
            return jsonify({'ok': False, 'error': str(exc), 'detail': exc.detail})
        except Exception as exc:
            return jsonify({'ok': False, 'error': f'测试失败：{exc}'})
        return jsonify({'ok': True, 'latency_ms': result.get('latency_ms'),
                        'model': result.get('model'), 'reply': result.get('text')})

    # ------------------------------------------------------------------
    # 模型服务设置页
    # ------------------------------------------------------------------
    @bp.route('/settings/assistant', methods=['GET', 'POST'])
    def settings_assistant():
        if request.method == 'POST':
            return _handle_settings_post(store, runner)
        return redirect(url_for('model_center.providers_page'))

    return bp


def _sse_response(events: Iterator[Dict[str, Any]]) -> Response:
    def generate() -> Iterator[str]:
        try:
            yield ': open\n\n'
            for event in events:
                payload = json.dumps(event, ensure_ascii=False, default=str)
                yield f"event: {event.get('type', 'message')}\ndata: {payload}\n\n"
        except GeneratorExit:
            # 浏览器断开连接：关闭事件源，让服务端逻辑把中断状态落库
            raise
        except Exception as exc:  # 流已开始后再出错只能以事件形式告知
            current_app.logger.exception('assistant stream failed')
            payload = json.dumps({'type': 'error', 'message': f'对话中断：{exc}'}, ensure_ascii=False)
            yield f"event: error\ndata: {payload}\n\n"
        finally:
            close = getattr(events, 'close', None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass
        yield 'event: end\ndata: {}\n\n'

    # 注意：不要设置 Connection 等 hop-by-hop 头，waitress 会按 PEP 3333 直接抛 AssertionError。
    response = Response(stream_with_context(generate()), mimetype='text/event-stream')
    response.headers['Cache-Control'] = 'no-cache, no-transform'
    response.headers['X-Accel-Buffering'] = 'no'
    return response


# ---------------------------------------------------------------------------
# 设置页表单处理
# ---------------------------------------------------------------------------

def _as_bool(value: Any) -> bool:
    return str(value).lower() in ('1', 'true', 'on', 'yes')


def _handle_settings_post(store, runner):
    action = request.form.get('action') or ''
    target = 'model_center.providers_page'
    if action in ('save_mcp', 'delete_mcp', 'sync_mcp'):
        target = 'model_center.services_page'
    elif action in ('save_dify', 'disable_dify'):
        target = 'model_center.dify_page'

    try:
        if action == 'save_provider':
            store.save_provider({
                'name': request.form.get('name'),
                'kind': request.form.get('kind') or 'openai',
                'base_url': request.form.get('base_url'),
                'model': request.form.get('model'),
                'models': request.form.get('models') or '',
                'api_key': request.form.get('api_key') or '',
                'temperature': request.form.get('temperature') or 0.3,
                'max_tokens': request.form.get('max_tokens') or 2048,
                'vision': _as_bool(request.form.get('vision')),
                'enabled': _as_bool(request.form.get('enabled')),
                'is_default': _as_bool(request.form.get('is_default')),
            }, provider_id=request.form.get('provider_id') or '')
            flash('模型提供商已保存', 'success')

        elif action == 'delete_provider':
            store.delete_provider(request.form.get('provider_id') or '')
            flash('模型提供商已删除', 'success')

        elif action == 'default_provider':
            store.set_default_provider(request.form.get('provider_id') or '')
            flash('默认模型已切换', 'success')

        elif action == 'save_mcp':
            store.save_mcp_server({
                'name': request.form.get('name'),
                'url': request.form.get('url'),
                'token': request.form.get('token') or '',
                'enabled': _as_bool(request.form.get('enabled')),
                'requires_confirmation': _as_bool(request.form.get('requires_confirmation')),
            }, server_id=request.form.get('server_id') or '')
            flash('MCP 服务已保存，建议立即同步一次工具清单', 'success')

        elif action == 'delete_mcp':
            store.delete_mcp_server(request.form.get('server_id') or '')
            flash('MCP 服务已删除', 'success')

        elif action == 'sync_mcp':
            server_id = request.form.get('server_id') or ''
            server = store.get_mcp_server(server_id, with_token=True)
            if server is None:
                flash('MCP 服务不存在', 'error')
            else:
                try:
                    client = MCPClient(server['url'], server.get('token') or '')
                    result = client.test()
                    store.save_mcp_tools(server_id, result.get('tools') or [])
                    runner.refresh()
                    flash(f"MCP 同步成功：{len(result.get('tools') or [])} 个工具", 'success')
                except Exception as exc:
                    store.save_mcp_tools(server_id, [], str(exc))
                    flash(f'MCP 同步失败：{exc}', 'error')

        elif action == 'save_dify':
            enabled = _as_bool(request.form.get('dify_enabled'))
            embed_raw = request.form.get('embed') or ''
            url = ''
            if embed_raw.strip():
                try:
                    url = parse_embed(embed_raw)
                except ValueError as exc:
                    flash(f'Dify 嵌入地址无效：{exc}', 'error')
                    return redirect(url_for(target))
            if enabled and not url:
                flash('启用 Dify 助手需要先填写嵌入地址或嵌入代码', 'error')
                return redirect(url_for(target))
            store.set_setting('dify', {
                'enabled': enabled,
                'embed_url': url,
                'embed_code': embed_raw,
                'title': (request.form.get('dify_title') or DEFAULT_DIFY['title']).strip(),
                'note': (request.form.get('dify_note') or DEFAULT_DIFY['note']).strip(),
            })
            flash('Dify 嵌入配置已保存', 'success')

        elif action == 'disable_dify':
            config = dify_config(store)
            config['enabled'] = False
            store.set_setting('dify', config)
            flash('Dify 助手已停用，AI 助手页只保留内置 Agent', 'success')

        else:
            flash('未知操作', 'error')
    except Exception as exc:
        flash(f'保存失败：{exc}', 'error')

    return redirect(url_for(target))


# ---------------------------------------------------------------------------
# 数据序列化与附件解析
# ---------------------------------------------------------------------------

def _serialize_message(row: Dict[str, Any], runner) -> Dict[str, Any]:
    meta = row.get('meta') or {}
    content = row.get('content') or ''
    calls = []
    for call in meta.get('tool_calls') or []:
        entry = runner.entry(call.get('name') or '')
        calls.append({
            'id': call.get('id'),
            'name': call.get('name'),
            'display': (entry or {}).get('display_name') or call.get('name'),
        })
    return {
        'id': row['id'],
        'role': row['role'],
        'content': content,
        'html': render_markdown(content) if row['role'] == 'assistant' else '',
        'created_at': row.get('created_at'),
        'meta': {
            'attachments': meta.get('attachments') or [],
            'tool_calls': calls,
            'tool_results': meta.get('tool_results') or [],
            'pending': meta.get('pending') or [],
            'usage': meta.get('usage') or {},
            'status': meta.get('status') or '',
            'interrupted_reason': meta.get('interrupted_reason') or '',
            'provider_name': meta.get('provider_name') or '',
            'model': meta.get('model') or '',
            'error': meta.get('error') or '',
        },
    }


def _decode_text(payload: bytes) -> str:
    for encoding in ('utf-8', 'utf-8-sig', 'gb18030'):
        try:
            return payload.decode(encoding)
        except UnicodeDecodeError:
            continue
    return payload.decode('utf-8', errors='ignore')


def _extract_pdf(payload: bytes):
    try:
        from pypdf import PdfReader
    except ImportError:
        return '', '未安装 pypdf，暂时无法解析 PDF；可改传 TXT/Markdown，或先安装 pypdf'
    try:
        from io import BytesIO
        reader = PdfReader(BytesIO(payload))
        pages = []
        for index, page in enumerate(reader.pages[:30]):
            try:
                pages.append(page.extract_text() or '')
            except Exception:
                continue
        return '\n\n'.join(pages).strip(), ''
    except Exception as exc:
        return '', f'PDF 解析失败：{exc}'
