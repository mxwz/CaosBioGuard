"""对话编排：历史拼装、模型流式调用、工具循环与写操作确认。

一次对话的结构：
``用户消息 → 模型（可能多轮工具调用）→ 最终回答``。
所有中间工具轨迹都会折叠进同一条 assistant 消息的 ``meta`` 里，前端据此渲染
工具卡片；写工具在真正执行前会以 ``pending`` 事件暂停，等用户点「批准」后
再由 :meth:`ChatService.resume_turn` 续跑同一轮对话。
"""
from __future__ import annotations

import base64
import inspect
import json
import threading
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set

from agent_tools.runtime import effective_value, normalize_runtime

from .providers import ProviderClient, ProviderError, citations_markdown, supports_native_web_search
from .render import render_markdown
from .tools_catalog import ToolRunner

SYSTEM_PROMPT = """你是 Caos BioGuard（门禁考勤系统）管理后台的内置 AI 助手，服务对象是系统管理员。

你可以使用六类能力：
1. 内置工具：查询考勤/通行记录、设备、日志、人脸库、配置、巡检日报；修改配置、触发同步/对账、删除人脸、录入人脸。
2. 技能：把多个工具编排成完整动作，例如生成考勤日报、系统健康总览、拒绝通行异常简报、设备在线状态。
3. 外部 MCP 工具（如果管理员接入了 MCP 服务）。
4. Agent 中心：用 agent_roster 查看专职子 Agent，用 delegate_agent 把巡检日报、运行日志分析、设备巡检等派给它们执行。
5. 联网搜索：模型提供商支持原生联网时（如 DeepSeek deepseek-flash），服务端会自动搜索并返回来源；本系统另配了搜索源时还可以调用 web_search。
6. 运行时工具：wait_for 等待外部任务（单次最长 {wait_max} 秒），tool_logs 查看工具心跳与进度。

工作规则：
- 回答涉及系统事实时必须先调用工具，不要凭印象编造数字；工具失败就如实说明失败原因。
- 遇到确实耗时的任务，用 wait_for 分段等待并查看 tool_logs；不要假装已经完成。工具每隔约 {heartbeat} 秒会写一次心跳，心跳还在说明进程没有退出。
- 工具执行超时与“卡住”不是一回事：长命令正常跑完就可以继续总结；只有连续没有心跳、没有进展时才提示管理员排查。
- 用 web_search 查外部信息时，回答里必须保留原始链接，并说明“联网结果未经本站核实，需打开原文核对”；不要把搜索结果当成系统内部事实。
- 用户要「巡检日报」「日志分析」「设备巡检」时，优先用 delegate_agent 交给对应子 Agent，不要把派单说成自己直接执行。
- 运行日志 Agent 的定时默认关闭；这不影响对话里用 query_system_logs 直接查询日志，用户问日志时正常调用即可。
- 写操作（删除人脸、修改配置、触发同步/对账、录入人脸）属于高风险：先说明将要做什么、影响范围，然后等待用户在界面上确认。未确认前绝对不要声称“已执行/已完成”。
- 工具返回待确认时，界面会自动弹出确认卡片；你只需说明准备执行什么。
- 用中文回答，先给结论再给细节；多条同类数据用 Markdown 表格；时间写完整（YYYY-MM-DD HH:MM）。
- 不要输出 API Key、密码、人脸特征向量；工具结果已做脱敏。
- 无法完成时，说明原因并给出对应的后台页面入口（例如「特征管理」「记录查询」「系统设置」）。
- 不要假装自己是 Dify 或其他产品；你是本系统自带的内置助手。

当前环境：
- 版本：{version}
- 运行模式：{mode}（云端同步：{cloud}）
- 当前用户：{user}
- 已登记设备：{device_count} 台
- 可用能力：{tool_count} 个（含 MCP {mcp_count} 个、联网搜索 {web_count} 个）
- 当前时间：{now}
"""


class ChatService:
    def __init__(self, store, runner: ToolRunner, context_provider=None,
                 limits_provider=None):
        self.store = store
        self.runner = runner
        self.context_provider = context_provider or (lambda: {})
        # 由 Agent 中心注入，返回管理员保存的全局运行参数；单独使用助手时回退默认值。
        self.limits_provider = limits_provider or (lambda: {})
        # 正在进行的回答：message_id -> {'event', 'conversation_id', 'closers'}
        self._cancel_lock = threading.Lock()
        self._active: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # 运行中回答的取消控制
    # ------------------------------------------------------------------
    def _begin_active(self, message_id: str, conversation_id: str) -> threading.Event:
        event = threading.Event()
        with self._cancel_lock:
            self._active[message_id] = {
                'event': event, 'conversation_id': conversation_id, 'closers': [],
            }
        return event

    def _end_active(self, message_id: str) -> None:
        with self._cancel_lock:
            self._active.pop(message_id, None)

    def _register_closer(self, message_id: str, closer) -> None:
        """登记底层响应关闭函数；若已请求取消则立刻关闭连接。"""
        with self._cancel_lock:
            entry = self._active.get(message_id)
            if entry is None:
                return
            entry['closers'].append(closer)
            already = entry['event'].is_set()
        if already:
            try:
                closer()
            except Exception:
                pass

    def cancel(self, message_id: str = '', conversation_id: str = '') -> bool:
        """请求中断正在生成的回答；返回是否命中了一个活跃回答。"""
        targets: List[Dict[str, Any]] = []
        with self._cancel_lock:
            if message_id:
                entry = self._active.get(message_id)
                if entry is not None:
                    targets.append(entry)
            elif conversation_id:
                targets = [
                    entry for entry in self._active.values()
                    if entry.get('conversation_id') == conversation_id
                ]
        for entry in targets:
            entry['event'].set()
            for closer in list(entry.get('closers') or []):
                try:
                    closer()
                except Exception:
                    pass
        if targets:
            return True
        # 进程重启或连接已断开时，活跃表里可能已经没有记录；把残留的 streaming 消息收尾
        if message_id:
            row = self.store.get_message(message_id)
            if row is not None and (row.get('meta') or {}).get('status') in ('streaming', 'running'):
                meta = dict(row.get('meta') or {})
                meta['status'] = 'interrupted'
                meta['interrupted_reason'] = 'cancelled'
                self.store.update_message(message_id, meta=meta)
                return True
        return False

    def active_message_ids(self) -> List[str]:
        with self._cancel_lock:
            return list(self._active.keys())

    def _runtime(self) -> Dict[str, Any]:
        try:
            return normalize_runtime(self.limits_provider() or {})
        except Exception:
            return normalize_runtime({})

    def _limit(self, key: str) -> int:
        return effective_value(self._runtime(), key)

    def _record_usage(self, usage: Any, provider: Dict[str, Any], model: str,
                      conversation_id: str = '', run_id: str = '') -> None:
        telemetry = getattr(self.runner, 'telemetry', None)
        if telemetry is None or not usage:
            return
        try:
            telemetry.record_usage(
                source='assistant', provider_id=provider.get('id') or '',
                provider_name=provider.get('name') or '', model=model,
                usage=usage, conversation_id=conversation_id, run_id=run_id,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 对外入口
    # ------------------------------------------------------------------
    def stream_turn(self, conversation_id: str, text: str, attachment_ids: Optional[List[str]] = None,
                    provider_id: str = '', model: str = '', actor: str = 'admin') -> Iterator[Dict[str, Any]]:
        conversation = self.store.get_conversation(conversation_id) if conversation_id else None
        if conversation is None:
            conversation = self.store.create_conversation('新对话', provider_id, model)
        conversation_id = conversation['id']

        provider = self._resolve_provider(provider_id or conversation.get('provider_id'))
        if provider is None:
            yield {'type': 'error', 'message': '还没有可用的模型提供商，请先在「模型设置」里添加并启用一个。',
                   'code': 'no_provider'}
            return
        model = model or conversation.get('model') or provider.get('model')

        uploads = [self.store.get_upload(uid) for uid in (attachment_ids or [])]
        uploads = [item for item in uploads if item]
        content = self._compose_content(text, uploads)
        if not content.strip() and not uploads:
            yield {'type': 'error', 'message': '请输入内容或添加附件', 'code': 'empty'}
            return

        attachments_meta = [
            {'id': item['id'], 'name': item['name'], 'kind': item['kind'],
             'mime': item['mime'], 'size': item['size']}
            for item in uploads
        ]
        user_message = self.store.add_message(
            conversation_id, 'user', content, {'attachments': attachments_meta},
        )
        assistant_message = self.store.add_message(
            conversation_id, 'assistant', '',
            {'provider_id': provider['id'], 'provider_name': provider['name'],
             'model': model, 'status': 'streaming'},
        )

        working = self._history(conversation_id, before_message_id=user_message['id'])
        working.append(self._user_message(content, attachments_meta, include_images=True))

        cancel_event = self._begin_active(assistant_message['id'], conversation_id)
        try:
            yield {
                'type': 'meta',
                'conversation_id': conversation_id,
                'message_id': assistant_message['id'],
                'provider': {'id': provider['id'], 'name': provider['name']},
                'model': model,
            }
            yield from self._rounds(
                conversation=conversation,
                provider=provider,
                model=model,
                working=working,
                assistant_message=assistant_message,
                actor=actor,
                attachments=uploads,
                preconfirmed=set(),
                initial_texts=[],
                all_calls=[],
                all_results=[],
                initial_usage={},
                cancel_event=cancel_event,
            )
        finally:
            self._end_active(assistant_message['id'])

    def resume_turn(self, conversation_id: str, message_id: str, approve: bool,
                    actor: str = 'admin') -> Iterator[Dict[str, Any]]:
        message = self.store.get_message(message_id)
        if message is None or message.get('conversation_id') != conversation_id:
            yield {'type': 'error', 'message': '待确认的消息不存在或已处理', 'code': 'not_found'}
            return
        meta = dict(message.get('meta') or {})
        pending = meta.get('pending') or []
        if not pending:
            yield {'type': 'error', 'message': '该消息没有待确认的操作', 'code': 'no_pending'}
            return

        conversation = self.store.get_conversation(conversation_id) or {}
        provider = self._resolve_provider(meta.get('provider_id') or conversation.get('provider_id'))
        if provider is None:
            yield {'type': 'error', 'message': '模型提供商已不可用，请到「模型设置」检查', 'code': 'no_provider'}
            return
        model = meta.get('model') or provider.get('model')

        working = self._history(conversation_id, before_message_id=message_id)
        working.append({
            'role': 'assistant',
            'content': message.get('content') or '',
            'tool_calls': meta.get('tool_calls') or [],
        })
        all_results: List[Dict[str, Any]] = list(meta.get('tool_results') or [])
        for result in all_results:
            working.append({
                'role': 'tool',
                'tool_call_id': result['id'],
                'name': result.get('name') or '',
                'content': result.get('content') or '',
            })

        cancel_event = self._begin_active(message_id, conversation_id)
        try:
            yield {
                'type': 'meta',
                'conversation_id': conversation_id,
                'message_id': message_id,
                'provider': {'id': provider['id'], 'name': provider['name']},
                'model': model,
                'resume': True,
            }

            executed: List[Dict[str, Any]] = []
            for call in pending:
                entry = self.runner.entry(call.get('name') or '')
                arguments = self._parse_args(call.get('arguments'))
                if approve:
                    yield {'type': 'tool_start', 'name': call.get('name'),
                           'label': (entry or {}).get('display_name') or call.get('name'),
                           'arguments': arguments}
                    result = self.runner.call(
                        call.get('name'), arguments, confirmed=True, actor=actor,
                        source='assistant', conversation_id=conversation_id,
                    )
                    yield {
                        'type': 'tool', 'name': call.get('name'),
                        'label': (entry or {}).get('display_name') or call.get('name'),
                        'status': result.get('status'),
                        'preview': self._preview(result),
                        'error': result.get('error') or '',
                        'duration_ms': result.get('duration_ms') or 0,
                    }
                    content = self._tool_content(result)
                    status = result.get('status') or 'error'
                else:
                    content = json.dumps({'ok': False, 'error': '用户拒绝了该操作，未执行'}, ensure_ascii=False)
                    status = 'rejected'
                    yield {'type': 'tool', 'name': call.get('name'),
                           'label': (entry or {}).get('display_name') or call.get('name'),
                           'status': 'rejected', 'preview': '用户拒绝，未执行', 'error': '', 'duration_ms': 0}
                record = {
                    'id': call.get('id') or '',
                    'name': call.get('name') or '',
                    'content': content,
                    'status': status,
                    'preview': self._preview({'status': status, 'result': content}),
                }
                executed.append(record)
                working.append({
                    'role': 'tool',
                    'tool_call_id': record['id'],
                    'name': record['name'],
                    'content': content,
                })

            all_results.extend(executed)
            updated_meta = dict(meta)
            updated_meta.update({'pending': [], 'tool_results': all_results, 'status': 'running'})
            self.store.update_message(message_id, meta=updated_meta)

            yield from self._rounds(
                conversation=conversation,
                provider=provider,
                model=model,
                working=working,
                assistant_message={**message, 'meta': updated_meta},
                actor=actor,
                attachments=[],
                preconfirmed={call.get('id') for call in pending},
                initial_texts=[message.get('content')] if message.get('content') else [],
                all_calls=list(meta.get('tool_calls') or []),
                all_results=all_results,
                initial_usage=dict(meta.get('usage') or {}),
                cancel_event=cancel_event,
            )
        finally:
            self._end_active(message_id)

    def continue_turn(self, conversation_id: str, message_id: str,
                      actor: str = 'admin') -> Iterator[Dict[str, Any]]:
        """在被中断或失败的回答之后续写剩余内容（沿用同一条 assistant 消息）。"""
        message = self.store.get_message(message_id)
        if message is None or message.get('conversation_id') != conversation_id or message.get('role') != 'assistant':
            yield {'type': 'error', 'message': '找不到要续写的回答', 'code': 'not_found'}
            return
        meta = dict(message.get('meta') or {})
        if meta.get('pending'):
            yield {'type': 'error', 'message': '这条消息正在等待高风险操作确认，请先批准或拒绝', 'code': 'has_pending'}
            return
        if meta.get('status') not in ('interrupted', 'error'):
            yield {'type': 'error', 'message': '只有被中断或生成失败的回复可以继续', 'code': 'not_interrupted'}
            return

        conversation = self.store.get_conversation(conversation_id) or {}
        provider = self._resolve_provider(meta.get('provider_id') or conversation.get('provider_id'))
        if provider is None:
            yield {'type': 'error', 'message': '模型提供商已不可用，请到「模型设置」检查', 'code': 'no_provider'}
            return
        model = meta.get('model') or provider.get('model')

        working = self._history(conversation_id, before_message_id=message_id, include_images=True)
        partial = (message.get('content') or '').strip()
        if partial:
            working.append({'role': 'assistant', 'content': partial})
        working.append({
            'role': 'user',
            'content': '（系统续写提示）上一次回答被中断了。请紧接着上文从断点继续输出剩余内容，'
                       '不要重复已经输出过的部分，也不要解释你被中断这件事；直接给出续写内容。',
        })

        cancel_event = self._begin_active(message_id, conversation_id)
        try:
            updated_meta = dict(meta)
            updated_meta.update({'status': 'streaming', 'error': '', 'interrupted_reason': ''})
            self.store.update_message(message_id, meta=updated_meta)
            yield {
                'type': 'meta',
                'conversation_id': conversation_id,
                'message_id': message_id,
                'provider': {'id': provider['id'], 'name': provider['name']},
                'model': model,
                'continued': True,
            }
            yield from self._rounds(
                conversation=conversation,
                provider=provider,
                model=model,
                working=working,
                assistant_message={**message, 'meta': updated_meta},
                actor=actor,
                attachments=[],
                preconfirmed={call.get('id') for call in (meta.get('tool_calls') or [])},
                initial_texts=[message.get('content') or ''] if partial else [],
                all_calls=list(meta.get('tool_calls') or []),
                all_results=list(meta.get('tool_results') or []),
                initial_usage=dict(meta.get('usage') or {}),
                cancel_event=cancel_event,
            )
        finally:
            self._end_active(message_id)

    # ------------------------------------------------------------------
    # 核心循环
    # ------------------------------------------------------------------
    def _rounds(self, conversation: Dict[str, Any], provider: Dict[str, Any], model: str,
                working: List[Dict[str, Any]], assistant_message: Dict[str, Any], actor: str,
                attachments: List[Dict[str, Any]], preconfirmed: Set[str],
                initial_texts: List[str], all_calls: List[Dict[str, Any]],
                all_results: List[Dict[str, Any]], initial_usage: Dict[str, Any],
                cancel_event: Optional[threading.Event] = None) -> Iterator[Dict[str, Any]]:
        message_id = assistant_message['id']
        conversation_id = conversation['id']
        client = ProviderClient({**provider, 'model': model})
        system_prompt = self._system_prompt(provider)
        texts: List[str] = [t for t in initial_texts if t]
        usage: Dict[str, Any] = dict(initial_usage)
        meta = dict(assistant_message.get('meta') or {})
        round_text: List[str] = []
        finished = False

        def cancelled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        max_rounds = self._limit('chat_max_rounds')
        try:
            for _round in range(max_rounds):
                if cancelled():
                    finished = True
                    yield self._persist_interrupted(
                        message_id, conversation_id, provider, model, meta,
                        texts, [], all_calls, all_results, usage,
                    )
                    return
                round_text = []
                calls: List[Dict[str, Any]] = []
                round_usage: Dict[str, Any] = {}
                round_citations: List[Dict[str, str]] = []
                try:
                    params = inspect.signature(client.stream_chat).parameters
                except (TypeError, ValueError):
                    params = {}
                stream_kwargs: Dict[str, Any] = {}
                if 'cancel_event' in params:
                    stream_kwargs['cancel_event'] = cancel_event
                if 'on_open' in params:
                    stream_kwargs['on_open'] = lambda response: self._register_closer(
                        message_id, response.close)
                stream = client.stream_chat(
                    system_prompt, working, self.runner.specs(), **stream_kwargs)
                try:
                    for event in stream:
                        if cancelled():
                            break
                        kind = event.get('type')
                        if kind == 'text':
                            round_text.append(event.get('text') or '')
                            yield {'type': 'delta', 'text': event.get('text') or ''}
                        elif kind == 'tool_calls':
                            calls = event.get('calls') or []
                        elif kind == 'citations':
                            round_citations = event.get('citations') or []
                        elif kind == 'usage':
                            round_usage = event.get('usage') or {}
                            usage = round_usage or usage
                except ProviderError as exc:
                    if cancelled():
                        finished = True
                        yield self._persist_interrupted(
                            message_id, conversation_id, provider, model, meta,
                            texts, round_text, all_calls, all_results, usage,
                        )
                        return
                    finished = True
                    text = '\n\n'.join([t for t in texts + round_text if t]).strip()
                    meta.update({
                        'status': 'error', 'error': str(exc), 'tool_calls': all_calls,
                        'tool_results': all_results, 'usage': usage, 'pending': [],
                    })
                    self.store.update_message(message_id, content=text, meta=meta)
                    yield {'type': 'error', 'message': str(exc), 'detail': exc.detail,
                           'message_id': message_id}
                    return
                except Exception as exc:  # 网络/解析异常兜底
                    if cancelled():
                        finished = True
                        yield self._persist_interrupted(
                            message_id, conversation_id, provider, model, meta,
                            texts, round_text, all_calls, all_results, usage,
                        )
                        return
                    finished = True
                    text = '\n\n'.join([t for t in texts + round_text if t]).strip()
                    meta.update({
                        'status': 'error', 'error': str(exc), 'tool_calls': all_calls,
                        'tool_results': all_results, 'usage': usage, 'pending': [],
                    })
                    self.store.update_message(message_id, content=text, meta=meta)
                    yield {'type': 'error', 'message': f'调用模型时出错：{exc}', 'message_id': message_id}
                    return
                finally:
                    try:
                        stream.close()
                    except Exception:
                        pass

                if cancelled():
                    finished = True
                    yield self._persist_interrupted(
                        message_id, conversation_id, provider, model, meta,
                        texts, round_text, all_calls, all_results, usage,
                    )
                    return

                self._record_usage(round_usage, provider, model, conversation_id, message_id)
                if round_text:
                    texts.append(''.join(round_text).strip())
                if round_citations:
                    source_text = citations_markdown(round_citations)
                    if source_text:
                        texts.append(source_text)
                    meta['citations'] = round_citations

                if not calls:
                    finished = True
                    content = self._final_text(texts, all_results)
                    meta.update({
                        'status': 'done', 'error': '', 'tool_calls': all_calls,
                        'tool_results': all_results, 'usage': usage, 'pending': [],
                    })
                    self.store.update_message(message_id, content=content, meta=meta)
                    self.store.touch_conversation(conversation_id, provider['id'], model)
                    title = self._maybe_title(conversation_id, content)
                    yield {
                        'type': 'done', 'message_id': message_id, 'content': content,
                        'html': render_markdown(content), 'usage': usage, 'title': title,
                        'tool_calls': len(all_calls),
                    }
                    return

                executed: List[Dict[str, Any]] = []
                pending: List[Dict[str, Any]] = []
                cancelled_here = False
                for index, call in enumerate(calls):
                    name = call.get('name') or ''
                    if cancelled():
                        cancelled_here = True
                        for rest in calls[index:]:
                            executed.append({
                                'id': rest.get('id') or '',
                                'name': rest.get('name') or '',
                                'content': json.dumps({'ok': False, 'error': '用户已中断，未执行'}, ensure_ascii=False),
                                'status': 'cancelled',
                                'preview': '用户已中断，未执行',
                            })
                        break
                    arguments = self._parse_args(call.get('arguments'))
                    entry = self.runner.entry(name)
                    display = (entry or {}).get('display_name') or name
                    if entry is None:
                        result = {'status': 'error', 'error': f'未知工具：{name}'}
                    elif entry.get('requires_confirmation') and call.get('id') not in preconfirmed:
                        pending.append({
                            'id': call.get('id') or '',
                            'name': name,
                            'display': display,
                            'arguments': json.dumps(arguments, ensure_ascii=False),
                            'hint': self._confirm_hint(name),
                        })
                        continue
                    else:
                        yield {'type': 'tool_start', 'name': name, 'label': display, 'arguments': arguments}
                        result = self.runner.call(
                            name, arguments, confirmed=call.get('id') in preconfirmed,
                            actor=actor, attachments=attachments,
                            source='assistant', conversation_id=conversation_id,
                        )
                        yield {
                            'type': 'tool', 'name': name, 'label': display,
                            'status': result.get('status'), 'preview': self._preview(result),
                            'error': result.get('error') or '', 'duration_ms': result.get('duration_ms') or 0,
                        }
                    executed.append({
                        'id': call.get('id') or '',
                        'name': name,
                        'content': self._tool_content(result),
                        'status': result.get('status') or 'error',
                        'preview': self._preview(result),
                    })

                all_calls.extend(calls)
                all_results.extend(executed)

                if cancelled_here or cancelled():
                    finished = True
                    yield self._persist_interrupted(
                        message_id, conversation_id, provider, model, meta,
                        texts, [], all_calls, all_results, usage,
                    )
                    return

                if pending:
                    finished = True
                    content = '\n\n'.join([t for t in texts if t]).strip()
                    meta.update({
                        'status': 'pending_confirmation', 'tool_calls': all_calls,
                        'tool_results': all_results, 'usage': usage, 'pending': pending,
                    })
                    self.store.update_message(message_id, content=content, meta=meta)
                    self.store.touch_conversation(conversation_id, provider['id'], model)
                    yield {
                        'type': 'pending', 'message_id': message_id,
                        'calls': pending, 'content': content,
                        'html': render_markdown(content),
                    }
                    return

                working.append({
                    'role': 'assistant',
                    'content': ''.join(round_text).strip(),
                    'tool_calls': calls,
                })
                for record in executed:
                    working.append({
                        'role': 'tool', 'tool_call_id': record['id'],
                        'name': record['name'], 'content': record['content'],
                    })

            # 超出单轮工具调用上限
            finished = True
            content = self._final_text(texts, all_results)
            note = f'（本轮思考已达 {max_rounds} 轮上限，先给出当前结果；需要继续可以再追问。）'
            content = f'{content}\n\n{note}'.strip()
            meta.update({
                'status': 'done', 'tool_calls': all_calls, 'tool_results': all_results,
                'usage': usage, 'pending': [],
            })
            self.store.update_message(message_id, content=content, meta=meta)
            yield {
                'type': 'done', 'message_id': message_id, 'content': content,
                'html': render_markdown(content), 'usage': usage,
                'title': self._maybe_title(conversation_id, content), 'tool_calls': len(all_calls),
            }
        except GeneratorExit:
            # 浏览器断开或服务端被强制关闭：把已生成的部分落库，状态标为中断，稍后可续写
            if not finished:
                self._persist_interrupted(
                    message_id, conversation_id, provider, model, meta,
                    texts, round_text, all_calls, all_results, usage, reason='disconnected',
                    touch=False,
                )
            raise
        finally:
            self._end_active(message_id)

    def _persist_interrupted(self, message_id: str, conversation_id: str,
                             provider: Dict[str, Any], model: str, meta: Dict[str, Any],
                             texts: List[str], round_text: List[str],
                             all_calls: List[Dict[str, Any]], all_results: List[Dict[str, Any]],
                             usage: Dict[str, Any], reason: str = 'cancelled',
                             touch: bool = True) -> Dict[str, Any]:
        parts = list(texts)
        if round_text:
            piece = ''.join(round_text).strip()
            if piece:
                parts.append(piece)
        content = '\n\n'.join([t for t in parts if t]).strip()
        if not content:
            content = '（回答已中断，尚未生成内容，可点击“继续”重新生成。）'
        meta.update({
            'status': 'interrupted', 'error': '', 'interrupted_reason': reason,
            'tool_calls': all_calls, 'tool_results': all_results,
            'usage': usage, 'pending': [],
        })
        self.store.update_message(message_id, content=content, meta=meta)
        if touch:
            self.store.touch_conversation(conversation_id, provider['id'], model)
        return {
            'type': 'cancelled', 'message_id': message_id, 'content': content,
            'html': render_markdown(content), 'reason': reason,
        }

    @staticmethod
    def _final_text(texts: List[str], results: List[Dict[str, Any]]) -> str:
        content = '\n\n'.join([t for t in texts if t]).strip()
        if content:
            return content
        if results:
            return '（已完成工具调用，模型没有补充文字说明，可以继续追问。）'
        return '（模型没有返回内容，请重试或更换模型。）'

    # ------------------------------------------------------------------
    # 历史与附件
    # ------------------------------------------------------------------
    def _history(self, conversation_id: str, before_message_id: str = '',
                 include_images: bool = True) -> List[Dict[str, Any]]:
        rows = self.store.list_messages(conversation_id)
        messages: List[Dict[str, Any]] = []
        total_users = self._user_count(rows, before_message_id)
        user_seen = 0
        for row in rows:
            if before_message_id and row['id'] == before_message_id:
                break
            meta = row.get('meta') or {}
            if row['role'] == 'user':
                user_seen += 1
                with_images = include_images and user_seen > max(0, total_users - 2)
                item = self._user_message(
                    row['content'], meta.get('attachments') or [], include_images=with_images,
                )
                item['_row_id'] = row['id']
                messages.append(item)
            elif row['role'] == 'assistant':
                if meta.get('pending'):
                    continue
                calls = meta.get('tool_calls') or []
                results = meta.get('tool_results') or []
                if calls and len(results) < len(calls):
                    continue
                if not row['content'] and not calls:
                    continue
                messages.append({
                    'role': 'assistant', 'content': row['content'] or '',
                    'tool_calls': calls, '_row_id': row['id'],
                })
                for result in results:
                    messages.append({
                        'role': 'tool', 'tool_call_id': result.get('id') or '',
                        'name': result.get('name') or '',
                        'content': result.get('content') or '',
                    })
        return self._trim(messages)

    def context_stats(self, conversation_id: str) -> Dict[str, Any]:
        """会话上下文用量与消息清单，供前端「上下文管理」面板使用。"""
        rows = self.store.list_messages(conversation_id)
        history = self._history(conversation_id, include_images=False)
        active_ids = {item.get('_row_id') for item in history if item.get('_row_id')}
        limit_chars = max(1, self._limit('chat_history_chars'))
        active_chars = sum(len(str(item.get('content') or '')) for item in history)
        trimmed_count = 0
        messages: List[Dict[str, Any]] = []
        for row in rows:
            meta = row.get('meta') or {}
            content = row.get('content') or ''
            if not content and row['role'] == 'assistant' and meta.get('status') == 'streaming':
                preview = '正在生成…'
            else:
                preview = content.strip().replace('\r', '').replace('\n', ' ')
            is_active = row['id'] in active_ids
            messages.append({
                'id': row['id'],
                'role': row['role'],
                'chars': len(content),
                'preview': preview[:140],
                'created_at': row.get('created_at'),
                'status': meta.get('status') or '',
                'error': meta.get('error') or '',
                'pending': bool(meta.get('pending')),
                'tool_calls': len(meta.get('tool_calls') or []),
                'active': is_active,
            })
            if not is_active:
                trimmed_count += 1
        return {
            'conversation_id': conversation_id,
            'message_count': len(rows),
            'user_count': len([r for r in rows if r['role'] == 'user']),
            'assistant_count': len([r for r in rows if r['role'] == 'assistant']),
            'total_chars': sum(item['chars'] for item in messages),
            'active_messages': len([m for m in history if m.get('role') != 'tool']),
            'active_chars': active_chars,
            'limit_chars': limit_chars,
            'percent': min(100.0, round(active_chars * 100.0 / limit_chars, 1)),
            'trimmed_messages': trimmed_count,
            'messages': messages,
        }

    @staticmethod
    def _user_count(rows: List[Dict[str, Any]], before_message_id: str = '') -> int:
        count = 0
        for row in rows:
            if before_message_id and row['id'] == before_message_id:
                break
            if row['role'] == 'user':
                count += 1
        return count

    def _trim(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        total = sum(len(str(m.get('content') or '')) for m in messages)
        while total > self._limit('chat_history_chars') and len(messages) > 4:
            removed = messages.pop(0)
            total -= len(str(removed.get('content') or ''))
        # 清掉没有配对 assistant 的 tool 消息，避免协议错误
        known_calls: Set[str] = set()
        cleaned: List[Dict[str, Any]] = []
        for message in messages:
            if message['role'] == 'assistant':
                known_calls.update(call.get('id') for call in message.get('tool_calls') or [])
                cleaned.append(message)
            elif message['role'] == 'tool':
                if message.get('tool_call_id') in known_calls:
                    cleaned.append(message)
            else:
                cleaned.append(message)
        return cleaned

    def _user_message(self, content: str, attachments: List[Dict[str, Any]],
                      include_images: bool = False) -> Dict[str, Any]:
        parts: List[Dict[str, Any]] = []
        if content:
            parts.append({'type': 'text', 'text': content})
        if include_images:
            images = 0
            for item in attachments:
                if item.get('kind') != 'image' or images >= self._limit('chat_max_images'):
                    continue
                record = self.store.get_upload(item.get('id') or '')
                if not record:
                    continue
                try:
                    with open(record['path'], 'rb') as handle:
                        payload = base64.b64encode(handle.read()).decode('ascii')
                except OSError:
                    continue
                mime = record.get('mime') or 'image/png'
                parts.append({'type': 'image', 'url': f'data:{mime};base64,{payload}'})
                images += 1
        return {
            'role': 'user',
            'content': content,
            'parts': parts if len(parts) > 1 else None,
        }

    @staticmethod
    def _compose_content(text: str, uploads: List[Dict[str, Any]]) -> str:
        blocks: List[str] = []
        if text and text.strip():
            blocks.append(text.strip())
        for upload in uploads:
            if upload.get('kind') == 'text' and upload.get('text'):
                blocks.append(f"[附件：{upload['name']}]\n{upload['text'][:8000]}")
            elif upload.get('kind') == 'image':
                blocks.append(f"[图片附件：{upload['name']}]")
            else:
                blocks.append(f"[附件：{upload['name']}（{upload.get('mime') or '未知类型'}）]")
        return '\n\n'.join(blocks)

    # ------------------------------------------------------------------
    # 工具辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_args(raw: Any) -> Dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _tool_content(self, result: Dict[str, Any]) -> str:
        status = result.get('status')
        if status == 'ok':
            payload = {'ok': True, 'data': result.get('result')}
        elif status == 'pending_confirmation':
            payload = {'ok': False, 'pending_confirmation': True,
                       'hint': result.get('hint') or '需要用户确认'}
        else:
            payload = {'ok': False, 'error': result.get('error') or '执行失败'}
        text = json.dumps(payload, ensure_ascii=False, default=str)
        limit = self._limit('chat_tool_result_chars')
        if len(text) > limit:
            text = text[:limit] + '\n…（已截断）'
        return text

    def _preview(self, result: Dict[str, Any]) -> str:
        status = result.get('status')
        if status == 'ok':
            text = json.dumps(result.get('result'), ensure_ascii=False, default=str)
        elif status == 'rejected':
            return '用户拒绝，未执行'
        elif status == 'pending_confirmation':
            return result.get('hint') or '等待用户确认'
        else:
            return str(result.get('error') or '执行失败')
        limit = self._limit('chat_preview_chars')
        return text[:limit] + ('…' if len(text) > limit else '')

    @staticmethod
    def _confirm_hint(name: str) -> str:
        hints = {
            'delete_face': '将删除指定人员的人脸记录，删除后不可恢复',
            'add_face': '将把照片录入为人脸库成员，请确认姓名与设备',
            'set_config': '将修改系统配置，可能影响同步与登录行为',
            'trigger_sync': '将立即触发一次云边数据同步',
            'trigger_reconcile': '将用云端人脸库对账并覆盖本地记录',
        }
        return hints.get(name, '该操作会修改系统数据，请确认后再执行')

    # ------------------------------------------------------------------
    def _resolve_provider(self, provider_id: str = '') -> Optional[Dict[str, Any]]:
        provider = None
        if provider_id:
            provider = self.store.get_provider(provider_id, with_key=True)
            if provider and not provider.get('enabled'):
                provider = None
        if provider is None:
            provider = self.store.get_default_provider()
        return provider

    def _system_prompt(self, provider: Dict[str, Any]) -> str:
        context = {}
        try:
            context = self.context_provider() or {}
        except Exception:
            context = {}
        catalog = self.runner.catalog()
        mcp_count = len([item for item in catalog if item.get('source') == 'mcp'])
        web_count = len([item for item in catalog if item.get('source') == 'web'])
        prompt = SYSTEM_PROMPT.format(
            version=context.get('version') or '未知',
            mode=context.get('mode') or '未知',
            cloud='开启' if context.get('cloud_enabled') else '关闭',
            user=context.get('user') or 'admin',
            device_count=context.get('device_count', '未知'),
            tool_count=len(catalog),
            mcp_count=mcp_count,
            web_count=web_count,
            wait_max=self._limit('tool_wait_max_seconds'),
            heartbeat=self._limit('tool_heartbeat_seconds'),
            now=context.get('now') or '',
        )
        if supports_native_web_search(provider):
            prompt += (
                '\n当前提供商已启用厂商原生联网搜索：需要查系统外公开资料时直接回答，'
                '厂商会在服务端搜索并在回答后附带来源；不要把来源说成本系统内部数据。'
            )
        return prompt

    def _maybe_title(self, conversation_id: str, content: str) -> str:
        conversation = self.store.get_conversation(conversation_id)
        if not conversation:
            return ''
        if conversation.get('title') not in ('', '新对话'):
            return conversation['title']
        rows = self.store.list_messages(conversation_id, limit=20)
        first_user = next((row for row in rows if row['role'] == 'user' and row['content']), None)
        if first_user is None:
            return conversation.get('title') or ''
        title = first_user['content'].strip().splitlines()[0]
        title = title[:24] + ('…' if len(title) > 24 else '')
        self.store.rename_conversation(conversation_id, title)
        return title