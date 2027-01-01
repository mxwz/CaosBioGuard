"""Agent 执行服务：把名册、能力目录、巡检/日志技能与定时调度串起来。"""
from __future__ import annotations

import inspect
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from agent_tools.capabilities import CapabilityError, ConfirmationRequired
from agent_tools.assistant.providers import supports_native_web_search
from agent_tools.runtime import (
    clamp_value, effective_value, normalize_runtime,
    public_runtime, storage_payload, validate_runtime,
)

from .inspection_report import (
    attendance_kind,
    evaluate_inspection,
    is_unregistered_denied,
    render_inspection_markdown,
    summarize_attendance_kinds,
)
from .loop import AgentLoop
from .planner import Planner, RulePlanner
from .store import AgencyStore

logger = logging.getLogger('agency')

_STATUS_LABELS = {'normal': '正常', 'warning': '告警', 'critical': '严重'}


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_time(value: str, default: str = '08:30') -> tuple:
    text = str(value or default)
    if not re.match(r'^([01]\d|2[0-3]):[0-5]\d$', text):
        text = default
    hour, minute = text.split(':')
    return int(hour), int(minute)


class AgencyService:
    """Agent 中心的业务服务。"""

    def __init__(self, store: AgencyStore, catalog: Any, db_manager: Any,
                 config_manager: Any, tool_registry: Any, base_dir: str = '',
                 assistant_store: Any = None, notify_factory: Any = None,
                 planner: Optional[Planner] = None):
        self.store = store
        self.catalog = catalog
        self.planner = planner or RulePlanner()
        self.db_manager = db_manager
        self.config_manager = config_manager
        self.tool_registry = tool_registry
        self.base_dir = base_dir
        self.assistant_store = assistant_store
        self.notify_factory = notify_factory
        self.runner = None
        self.telemetry = None
        self._stop = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None
        self._scheduled_running: set = set()
        self._lock = threading.Lock()
        # 正在执行的 Agent 运行：run_id -> {'event': Event, 'closers': [callable]}
        self._run_controls: Dict[str, Dict[str, Any]] = {}
        self._run_threads: Dict[str, threading.Thread] = {}

    # ------------------------------------------------------------------
    # 生命周期 / 外部依赖
    # ------------------------------------------------------------------
    def attach_providers(self, assistant_store: Any) -> None:
        self.assistant_store = assistant_store

    def attach_runner(self, runner: Any) -> None:
        """复用 AI 助手的工具目录，让子 Agent 循环与对话调用同一套能力。"""
        self.runner = runner
        self.telemetry = getattr(runner, 'telemetry', None)

    def _complete(self, client: Any, provider: Dict[str, Any], system_prompt: str,
                  messages: List[Dict[str, Any]], *, max_tokens: int,
                  run_id: str = '', agent_id: str = '', source: str = 'agent') -> Dict[str, Any]:
        """非流式补全并记录 usage；遥测失败不能影响主流程。"""
        answer = client.complete(system_prompt, messages, max_tokens=max_tokens)
        if self.telemetry is not None and answer:
            try:
                self.telemetry.record_usage(
                    source=source, provider_id=provider.get('id') or '',
                    provider_name=provider.get('name') or '',
                    model=provider.get('model') or '', usage=answer.get('usage'),
                    run_id=run_id, agent_id=agent_id,
                )
            except Exception:
                pass
        return answer

    # ------------------------------------------------------------------
    # 全局运行参数
    # ------------------------------------------------------------------
    def runtime_settings(self) -> Dict[str, Dict[str, Any]]:
        try:
            raw = self.store.get_setting('runtime_limits', {})
        except Exception:
            raw = {}
        return normalize_runtime(raw)

    def public_runtime_settings(self) -> Dict[str, Dict[str, Any]]:
        return public_runtime(self.runtime_settings())

    def update_runtime_settings(self, payload: Any) -> Dict[str, Dict[str, Any]]:
        current = self.runtime_settings()
        if isinstance(payload, dict) and 'limits' in payload:
            payload = payload.get('limits')
        merged = dict(current)
        if isinstance(payload, dict):
            merged.update(payload)
        runtime = validate_runtime(merged)
        self.store.set_setting('runtime_limits', storage_payload(runtime))
        return runtime

    def _runtime_limit(self, key: str, value: Any = None) -> int:
        runtime = self.runtime_settings()
        if value is None:
            return effective_value(runtime, key)
        return clamp_value(runtime, key, value)

    def start_scheduler(self) -> None:
        if os.environ.get('CAOS_DISABLE_AGENT_SCHEDULER', '').lower() in ('1', 'true', 'yes'):
            return
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            return
        self._stop.clear()
        self._scheduler_thread = threading.Thread(
            target=self._loop, name='agent-scheduler', daemon=True,
        )
        self._scheduler_thread.start()
        logger.info('Agent 定时调度已启动')

    def shutdown(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        # 启动后先等 5 秒，避免与 Web 初始化抢 SQLite 锁
        if self._stop.wait(5):
            return
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                logger.exception('Agent 调度轮询失败')
            if self._stop.wait(20):
                return

    # ------------------------------------------------------------------
    # 名册 / 快照
    # ------------------------------------------------------------------
    def roster(self) -> List[Dict[str, Any]]:
        return [
            {
                'id': item['id'],
                'display_name': item['display_name'],
                'role': item['role'],
                'description': item['description'],
                'intents': item.get('intents') or [],
            }
            for item in self.store.list_agents()
            if item.get('enabled')
        ]

    def snapshot(self) -> Dict[str, Any]:
        agents = self.store.list_agents()
        for item in agents:
            item['last_run'] = self.store.last_run(item['id'])
            item['schedule_text'] = self._schedule_text(item)
            item['next_run'] = self._next_run_text(item)
        counts = self.store.count_runs_today()
        providers = []
        if self.assistant_store is not None:
            try:
                providers = [
                    {
                        'id': p['id'], 'name': p['name'], 'model': p.get('model', ''),
                        'is_default': bool(p.get('is_default')),
                    }
                    for p in self.assistant_store.list_providers()
                ]
            except Exception:
                providers = []
        catalog = []
        try:
            catalog = self.catalog.list()
        except Exception:
            catalog = []
        # 联网搜索属于助手运行时工具，不在基础能力目录里；配置搜索源后补进可选能力。
        if self.runner is not None:
            try:
                names = {item.get('name') for item in catalog}
                for entry in self.runner.catalog():
                    if entry.get('name') == 'web_search' and 'web_search' not in names:
                        catalog.append({
                            'name': 'web_search',
                            'kind': 'tool',
                            'description': entry.get('description') or '联网搜索公开网页',
                            'requires_confirmation': False,
                            'tags': list(entry.get('tags') or ['联网', '搜索']),
                        })
                        break
            except Exception:
                pass
        return {
            'agents': agents,
            'counts': {
                'total': len(agents),
                'enabled': sum(1 for a in agents if a.get('enabled')),
                'runs_today': counts['total'],
                'errors_today': counts['errors'],
            },
            'providers': providers,
            'catalog': catalog,
            'runtime': self.public_runtime_settings(),
            'runs': self.store.list_runs(limit=40, include_output=False),
        }

    def page_brief(self, agent_id: str) -> Dict[str, Any]:
        item = self.store.get_agent(agent_id) or {}
        if not item:
            return {}
        return {
            'id': item['id'],
            'display_name': item['display_name'],
            'enabled': item['enabled'],
            'schedule_text': self._schedule_text(item),
            'next_run': self._next_run_text(item),
            'last_run': self.store.last_run(agent_id),
            'settings': item.get('settings') or {},
        }

    def create_agent(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return self.store.create_agent(data)

    def update_agent(self, agent_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        return self.store.update_agent(agent_id, data)

    def delete_agent(self, agent_id: str) -> bool:
        return self.store.delete_agent(agent_id)

    # ------------------------------------------------------------------
    # 运行入口
    # ------------------------------------------------------------------
    def _register_run(self, run_id: str) -> threading.Event:
        event = threading.Event()
        with self._lock:
            self._run_controls[run_id] = {'event': event, 'closers': []}
        return event

    def _register_run_closer(self, run_id: str, closer) -> None:
        with self._lock:
            entry = self._run_controls.get(run_id)
            if entry is None:
                return
            entry['closers'].append(closer)
            already = entry['event'].is_set()
        if already:
            try:
                closer()
            except Exception:
                pass

    def _release_run(self, run_id: str) -> None:
        with self._lock:
            self._run_controls.pop(run_id, None)
            self._run_threads.pop(run_id, None)

    def is_run_active(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._run_controls

    def cancel_run(self, run_id: str) -> bool:
        """请求停止一次正在运行的 Agent；返回是否命中。"""
        if not run_id:
            return False
        closers: List[Any] = []
        hit = False
        with self._lock:
            entry = self._run_controls.get(run_id)
            if entry is not None:
                entry['event'].set()
                closers = list(entry.get('closers') or [])
                hit = True
        for closer in closers:
            try:
                closer()
            except Exception:
                pass
        if hit:
            return True
        # 进程重启后残留的 running 记录：没有实际线程可停，直接把状态收尾
        run = self.store.get_run(run_id)
        if run is not None and run.get('status') == 'running':
            self.store.finish_run(
                run_id, 'cancelled', output=run.get('output') or '',
                summary='已手动停止', error='',
            )
            return True
        return False

    def _prepare_run(self, agent_id: str, goal: str, arguments: Optional[Dict[str, Any]],
                     trigger: str, intent: str, force: bool) -> Dict[str, Any]:
        definition = self.store.get_agent(agent_id)
        if definition is None:
            return {'error': {'status': 'error', 'error': f'Agent 不存在：{agent_id}'}}
        if not definition.get('enabled'):
            return {'error': {'status': 'error', 'error': f"{definition['display_name']} 已禁用"}}
        args = dict(arguments or {})
        if force:
            args['force'] = True
        run_id = self.store.start_run(
            agent_id, definition['display_name'], trigger, goal, intent, args,
        )
        # 只改本次运行的内存副本，供多轮循环把工具调用和 token 归到同一条 run。
        definition = dict(definition)
        definition['_run_id'] = run_id
        return {'run_id': run_id, 'definition': definition, 'args': args}

    @staticmethod
    def _emit_mind_run_event(event_type: str, run_id: str, definition: Dict[str, Any],
                             *, status: str = '', summary: str = '', error: str = '',
                             duration_ms: int = 0) -> None:
        """向认知运行时投递 Agent 运行事件（观察用；任何失败都不影响 Agent 执行）。"""
        try:
            from agent_tools.mind.bus import emit_global
            emit_global(
                event_type, node='agent_center', source='agent_center',
                dedupe_key=f'agent-run:{run_id}:{event_type.rsplit(".", 1)[-1]}',
                payload={
                    'run_id': str(run_id or ''),
                    'agent_id': str(definition.get('id') or ''),
                    'agent_name': str(definition.get('display_name') or ''),
                    'status': str(status or ''),
                    'summary': str(summary or '')[:200],
                    'error': str(error or '')[:200],
                    'duration_ms': int(duration_ms or 0),
                    'trigger': str(definition.get('_mind_trigger') or ''),
                },
            )
        except Exception:  # noqa: BLE001
            logger.debug('投递 Agent 运行事件失败', exc_info=True)

    def _execute_and_finish(self, run_id: str, definition: Dict[str, Any], goal: str,
                            args: Dict[str, Any], trigger: str, confirmed: bool,
                            intent: str) -> Dict[str, Any]:
        started = time.time()
        definition['_mind_trigger'] = str(trigger or '')
        self._emit_mind_run_event('agent.run.started', run_id, definition, status='running')
        try:
            result = self._execute(definition, goal, args, trigger, confirmed, intent)
        except Exception as exc:
            logger.exception('Agent %s 执行失败', definition.get('id'))
            duration = int((time.time() - started) * 1000)
            self.store.finish_run(run_id, 'error', error=str(exc), duration_ms=duration)
            self._audit(definition, 'error', str(exc), trigger)
            self._emit_mind_run_event('agent.run.failed', run_id, definition, status='error',
                                      error=str(exc), duration_ms=duration)
            return {
                'status': 'error', 'error': str(exc), 'run_id': run_id,
                'agent': self._agent_ref(definition),
            }

        duration = int((time.time() - started) * 1000)
        status = result.get('status') or 'ok'
        output = result.get('output') or ''
        if not output and result.get('data') is not None:
            output = json.dumps(result['data'], ensure_ascii=False, indent=2, default=str)
        summary = result.get('summary') or self._default_summary(status, result)
        run_status = {
            'ok': 'ok', 'exists': 'ok', 'pending_confirmation': 'pending_confirmation',
            'error': 'error', 'cancelled': 'cancelled',
        }.get(status, status)
        if status == 'pending_confirmation' and result.get('pending'):
            try:
                self.store.update_run_input(run_id, {
                    '_pending': result.get('pending'),
                    '_confirm_hint': result.get('confirm_hint') or '',
                })
            except Exception:
                pass
        self.store.finish_run(
            run_id, run_status, output=output[:120000], summary=summary[:2000],
            error=result.get('error', ''), duration_ms=duration,
        )
        self._audit(definition, run_status, summary, trigger)
        failed = run_status in ('error',)
        self._emit_mind_run_event(
            'agent.run.failed' if failed else 'agent.run.completed', run_id, definition,
            status=run_status, summary=summary, error=str(result.get('error') or ''),
            duration_ms=duration,
        )
        result['run_id'] = run_id
        result['agent'] = self._agent_ref(definition)
        result['duration_ms'] = duration
        return result

    def run(self, agent_id: str, goal: str = '', arguments: Optional[Dict[str, Any]] = None,
            trigger: str = 'manual', confirmed: bool = False, intent: str = '',
            force: bool = False) -> Dict[str, Any]:
        prep = self._prepare_run(agent_id, goal, arguments, trigger, intent, force)
        if prep.get('error'):
            return prep['error']
        run_id = prep['run_id']
        definition = prep['definition']
        cancel_event = self._register_run(run_id)
        definition['_cancel_event'] = cancel_event
        definition['_on_open'] = lambda response: self._register_run_closer(run_id, response.close)
        try:
            return self._execute_and_finish(
                run_id, definition, goal, prep['args'], trigger, confirmed, intent,
            )
        finally:
            self._release_run(run_id)

    def start_run_async(self, agent_id: str, goal: str = '',
                        arguments: Optional[Dict[str, Any]] = None,
                        trigger: str = 'web', confirmed: bool = False,
                        intent: str = '', force: bool = False) -> Dict[str, Any]:
        """后台线程执行 Agent，立即返回 run_id；前端轮询 /api/agents/runs/<run_id>。"""
        prep = self._prepare_run(agent_id, goal, arguments, trigger, intent, force)
        if prep.get('error'):
            return prep['error']
        run_id = prep['run_id']
        definition = prep['definition']
        cancel_event = self._register_run(run_id)
        definition['_cancel_event'] = cancel_event
        definition['_on_open'] = lambda response: self._register_run_closer(run_id, response.close)

        def worker() -> None:
            try:
                self._execute_and_finish(
                    run_id, definition, goal, prep['args'], trigger, confirmed, intent,
                )
            finally:
                self._release_run(run_id)

        thread = threading.Thread(target=worker, name=f'agent-run-{run_id}', daemon=True)
        with self._lock:
            self._run_threads[run_id] = thread
        thread.start()
        return {
            'status': 'running', 'run_id': run_id,
            'agent': self._agent_ref(definition),
        }

    def dispatch(self, goal: str, agent_id: str = '',
                 arguments: Optional[Dict[str, Any]] = None,
                 parallel: bool = False) -> Dict[str, Any]:
        """主 Agent 派单：显式指定执行一个；否则规划 1-3 个子 Agent 并汇总。"""
        args = dict(arguments or {})
        if agent_id:
            result = self.run(agent_id, goal=goal, arguments=args, trigger='dispatch')
            result['dispatched_to'] = agent_id
            return result

        steps = self._plan_steps(goal)
        if not steps:
            return {
                'status': 'error',
                'error': '没有匹配到合适的 Agent，请显式选择或换一种说法',
                'agents': self.roster(),
            }
        if len(steps) == 1:
            result = self.run(
                steps[0]['agent_id'], goal=steps[0].get('goal') or goal,
                arguments=args, trigger='dispatch',
            )
            result['dispatched_to'] = steps[0]['agent_id']
            result['steps'] = [self._step_record(steps[0], result)]
            if result.get('status') == 'pending_confirmation':
                result['pending_agent'] = steps[0]['agent_id']
            return result

        return self._run_steps(goal, steps, args, parallel=parallel)

    # ------------------------------------------------------------------
    # 主 Agent 编排
    # ------------------------------------------------------------------
    def _plan_steps(self, goal: str) -> List[Dict[str, str]]:
        rule_steps = self._rule_steps(goal)
        if rule_steps:
            return rule_steps
        llm_steps = self._llm_plan(goal)
        if llm_steps:
            return llm_steps
        picked = self._llm_pick(goal)
        return [{'agent_id': picked, 'goal': goal}] if picked else []

    def _rule_steps(self, goal: str) -> List[Dict[str, str]]:
        text = str(goal or '')
        picks: List[str] = []

        def add(agent_id: str) -> None:
            if not agent_id or agent_id in picks:
                return
            target = self.store.get_agent(agent_id)
            if target and target.get('enabled'):
                picks.append(agent_id)

        if '考勤日报' in text:
            add('skill_agent')
        elif any(word in text for word in ('考勤', '通行', '门禁')):
            add('query_agent')
        if '健康总览' in text:
            add('skill_agent')
        elif any(word in text for word in ('健康', '同步', '对账')):
            add('system_agent')
        if '巡检' in text or ('日报' in text and '考勤日报' not in text):
            add('inspection_agent')
        if '日志' in text and any(word in text for word in ('分析', '异常', '排查', '错误', '告警')):
            add('log_agent')
        if '设备' in text or '在线' in text:
            add('device_agent')
        if '人脸' in text:
            add('face_library_agent')
        if '配置' in text or '白名单' in text:
            add('config_agent')
        return [{'agent_id': item, 'goal': text} for item in picks[:self._runtime_limit('plan_max_steps')]]

    def _llm_plan(self, goal: str) -> List[Dict[str, str]]:
        if not goal or self.assistant_store is None:
            return []
        try:
            provider = self._provider_for({})
            if not provider:
                return []
            from agent_tools.assistant.providers import ProviderClient
            client = ProviderClient(provider)
            roster = '\n'.join(
                f"- {item['id']}: {item['display_name']} — {item['description']}"
                for item in self.roster() if item['role'] != 'orchestrator'
            )
            prompt = (
                f'你是任务路由器。把用户请求拆成 1-{self._runtime_limit("plan_max_steps")} 个可独立执行的子任务，'
                '从下面的 Agent 中选择执行者。只输出 JSON：'
                '{"steps":[{"agent_id":"...","goal":"..."}]}。'
                '简单任务只输出一个步骤；无法判断时输出 {"steps":[]}。\n\n'
                f'可选 Agent：\n{roster}\n\n用户请求：{goal}'
            )
            answer = self._complete(
                client, provider, '你是严谨的任务路由器，只输出 JSON。',
                [{'role': 'user', 'content': prompt}], max_tokens=300,
            )
            text = (answer or {}).get('text') or ''
            match = re.search(r'\{.*\}', text, re.S)
            if not match:
                return []
            data = json.loads(match.group(0))
            steps: List[Dict[str, str]] = []
            seen = set()
            for item in (data.get('steps') or [])[:self._runtime_limit('plan_max_steps')]:
                target_id = str(item.get('agent_id') or '').strip()
                if not target_id or target_id in seen:
                    continue
                target = self.store.get_agent(target_id)
                if not target or not target.get('enabled') or target.get('role') == 'orchestrator':
                    continue
                seen.add(target_id)
                steps.append({
                    'agent_id': target_id,
                    'goal': str(item.get('goal') or goal).strip(),
                })
            return steps
        except Exception:
            logger.warning('主 Agent 规划失败，退回单 Agent 路由', exc_info=True)
            return []

    def _run_steps(self, goal: str, steps: List[Dict[str, str]],
                   arguments: Dict[str, Any], parallel: bool = False) -> Dict[str, Any]:
        readonly = all(self._is_readonly(step['agent_id']) for step in steps)
        use_parallel = bool(parallel and readonly and len(steps) > 1)
        results: List[Dict[str, Any]] = []

        if use_parallel:
            with ThreadPoolExecutor(max_workers=min(self._runtime_limit('plan_parallel_workers'), len(steps))) as pool:
                futures = [
                    pool.submit(
                        self.run, step['agent_id'], step.get('goal') or goal,
                        arguments, 'dispatch',
                    )
                    for step in steps
                ]
                for future in futures:
                    try:
                        results.append(future.result())
                    except Exception as exc:
                        logger.exception('并行子 Agent 执行失败')
                        results.append({'status': 'error', 'error': str(exc)})
        else:
            for step in steps:
                try:
                    result = self.run(
                        step['agent_id'], goal=step.get('goal') or goal,
                        arguments=arguments, trigger='dispatch',
                    )
                except Exception as exc:
                    logger.exception('子 Agent 执行失败')
                    result = {'status': 'error', 'error': str(exc)}
                results.append(result)
                if result.get('status') == 'pending_confirmation':
                    break

        records = [
            self._step_record(step, result)
            for step, result in zip(steps, results)
        ]
        pending = next(
            (result for result in results if result.get('status') == 'pending_confirmation'),
            None,
        )
        statuses = [result.get('status') for result in results]
        if pending:
            status = 'pending_confirmation'
        elif any(item in ('ok', 'exists') for item in statuses):
            status = 'ok'
        else:
            status = 'error'
        output = self._render_steps(goal, records, status)
        synthesis = self._synthesize_steps(goal, records, status)
        if synthesis:
            output = f'## 综合结论\n\n{synthesis}\n\n---\n\n{output}'
        summary = f'主 Agent 已编排 {len(records)} 个子 Agent：' + '、'.join(
            record['display_name'] for record in records
        )
        result: Dict[str, Any] = {
            'status': status,
            'summary': summary,
            'output': output,
            'steps': records,
            'data': {'goal': goal, 'steps': records, 'parallel': use_parallel},
        }
        if pending:
            result['pending'] = pending.get('pending') or {}
            result['pending_agent'] = pending.get('agent', {}).get('id') or ''
        return result

    def _step_record(self, step: Dict[str, str], result: Dict[str, Any]) -> Dict[str, Any]:
        agent = result.get('agent') or self._agent_ref(
            self.store.get_agent(step['agent_id']) or {'id': step['agent_id'], 'display_name': step['agent_id']}
        )
        output = result.get('output') or ''
        if not output and result.get('data') is not None:
            output = json.dumps(result['data'], ensure_ascii=False, indent=2, default=str)
        return {
            'agent_id': step['agent_id'],
            'display_name': agent.get('display_name') or step['agent_id'],
            'goal': step.get('goal') or '',
            'status': result.get('status') or 'error',
            'summary': result.get('summary') or '',
            'error': result.get('error') or '',
            'output': output[:12000],
            'run_id': result.get('run_id') or '',
        }

    @staticmethod
    def _render_steps(goal: str, records: List[Dict[str, Any]], status: str) -> str:
        lines = ['# 主 Agent 编排结果', '', f'**任务**：{goal}', '']
        for index, record in enumerate(records, 1):
            lines.append(f"## {index}. {record['display_name']}")
            lines.append(f"- 状态：{record['status']}")
            if record.get('summary'):
                lines.append(f"- 摘要：{record['summary']}")
            if record.get('error'):
                lines.append(f"- 错误：{record['error']}")
            if record.get('output'):
                lines.append('')
                lines.append(record['output'])
            lines.append('')
        if status == 'pending_confirmation':
            lines.append('> 有子 Agent 需要写操作确认，确认后可继续执行。')
        return '\n'.join(lines).strip()

    def _synthesize_steps(self, goal: str, records: List[Dict[str, Any]], status: str) -> str:
        if len(records) < 2 or status != 'ok' or self.assistant_store is None:
            return ''
        provider = self._provider_for({})
        if not provider:
            return ''
        parts = []
        for record in records:
            output = str(record.get('output') or '')[:4000]
            parts.append(
                f"### {record['display_name']}\n"
                f"状态：{record['status']}\n摘要：{record.get('summary') or ''}\n{output}"
            )
        prompt = (
            '请根据下面各子 Agent 的执行结果，写一段中文综合结论，供运维值班人员快速阅读。\n'
            '要求：只依据给定结果，不编造数字；先给总体判断，再列需要处理的事项；'
            '不要重复原文全文，不要输出代码围栏，控制在 400 字以内。\n\n'
            f'原始任务：{goal}\n\n' + '\n\n'.join(parts)
        )
        try:
            from agent_tools.assistant.providers import ProviderClient
            client = ProviderClient(provider)
            answer = self._complete(
                client, provider, '你是严谨的运维汇总助手。',
                [{'role': 'user', 'content': prompt}], max_tokens=900,
            )
            return str((answer or {}).get('text') or '').strip()
        except Exception:
            logger.warning('主 Agent 汇总失败，保留分节结果', exc_info=True)
            return ''

    def _is_readonly(self, agent_id: str) -> bool:
        agent = self.store.get_agent(agent_id) or {}
        # 巡检日报会落库并可能推送，虽然工具本身不需要确认，也不能算纯只读
        if agent_id == 'inspection_agent':
            return False
        caps = list(agent.get('capabilities') or [])
        if not caps or self.runner is None:
            return not caps
        try:
            return not any(self.runner.requires_confirmation(name) for name in caps)
        except Exception:
            return False

    def _rule_pick(self, goal: str) -> str:
        text = goal or ''
        if '巡检' in text or ('日报' in text and '考勤' not in text):
            return 'inspection_agent'
        if '日志' in text and any(word in text for word in ('分析', '异常', '排查', '巡检')):
            return 'log_agent'
        try:
            intent = self.planner.plan(text, {})
        except Exception:
            intent = ''
        if intent:
            for item in self.store.list_agents():
                if item.get('enabled') and intent in (item.get('intents') or []):
                    return item['id']
        return ''

    def _llm_pick(self, goal: str) -> str:
        if not goal or self.assistant_store is None:
            return ''
        try:
            provider = self.assistant_store.get_default_provider()
            if not provider:
                return ''
            from agent_tools.assistant.providers import ProviderClient
            client = ProviderClient(provider)
            roster = '\n'.join(
                f"- {item['id']}: {item['display_name']} — {item['description']}"
                for item in self.roster() if item['role'] != 'orchestrator'
            )
            prompt = (
                '你是任务路由器。根据用户请求，从下面的 Agent 中选择最合适的一个，'
                '只输出 JSON：{"agent_id": "..."}。无法判断时输出 {"agent_id": ""}。\n\n'
                f'可选 Agent：\n{roster}\n\n用户请求：{goal}'
            )
            answer = self._complete(
                client, provider, '你是严谨的任务路由器，只输出 JSON。',
                [{'role': 'user', 'content': prompt}], max_tokens=80,
            )
            text = (answer or {}).get('text') or ''
            match = re.search(r'\{.*?\}', text, re.S)
            if not match:
                return ''
            data = json.loads(match.group(0))
            picked = str(data.get('agent_id') or '')
            target = self.store.get_agent(picked)
            return picked if target and target.get('enabled') else ''
        except Exception:
            logger.warning('模型规划失败，退回规则路由', exc_info=True)
            return ''

    def _execute(self, definition: Dict[str, Any], goal: str, args: Dict[str, Any],
                 trigger: str, confirmed: bool, intent: str) -> Dict[str, Any]:
        cancel_event = definition.get('_cancel_event')
        if cancel_event is not None and cancel_event.is_set():
            return {'status': 'cancelled', 'summary': '已手动停止', 'output': '（任务已被手动停止）'}
        agent_id = definition['id']
        if agent_id == 'inspection_agent':
            return self._run_inspection(definition, args)
        if agent_id == 'log_agent':
            return self._run_log(definition, args)
        if agent_id == 'orchestrator' or definition.get('role') == 'orchestrator':
            return self._run_orchestrator(definition, goal, args, confirmed, intent)
        return self._run_generic(definition, goal, args, confirmed, intent)

    def _run_orchestrator(self, definition, goal, args, confirmed, intent) -> Dict[str, Any]:
        if goal and not intent:
            plan = (definition.get('settings') or {}).get('plan') or {}
            result = self.dispatch(goal, arguments=args, parallel=bool(plan.get('parallel')))
            result['agent'] = self._agent_ref(definition)
            return result
        if not intent:
            return {'status': 'error', 'error': '主 Agent 需要目标或明确的 intent'}
        try:
            data = self.catalog.invoke(intent, args, confirmed=confirmed)
        except ConfirmationRequired as confirm:
            return {
                'status': 'pending_confirmation',
                'confirm_hint': confirm.hint,
                'pending': {'intent': intent, 'arguments': confirm.payload or args},
                'summary': confirm.hint,
            }
        except CapabilityError as exc:
            return {'status': 'error', 'error': str(exc)}
        except Exception as exc:
            logger.exception('主 Agent 能力 %s 执行失败', intent)
            return {'status': 'error', 'error': str(exc)}
        return {
            'status': 'ok',
            'data': data,
            'summary': f"{definition['display_name']} 已完成任务",
            'output': json.dumps(data, ensure_ascii=False, indent=2, default=str),
        }

    def _run_generic(self, definition, goal, args, confirmed, intent) -> Dict[str, Any]:
        """通用子 Agent：有模型时走多轮工具循环，否则退回单次能力调用。"""
        # 用户已经点过确认时，直接执行被确认的写能力，避免模型再次“只说不做”
        if confirmed and intent and self.runner is not None:
            try:
                if self.runner.requires_confirmation(intent):
                    return self._run_single(definition, goal, args, confirmed, intent)
            except Exception:
                pass
        loop = self._loop_config(definition)
        if loop['enabled'] and goal and self.runner is not None:
            provider = self._provider_for(definition)
            if provider:
                return self._run_generic_loop(
                    definition, goal, args, confirmed, intent, provider, loop,
                )
        return self._run_single(definition, goal, args, confirmed, intent)

    def _run_generic_loop(self, definition, goal, args, confirmed, intent,
                          provider, loop) -> Dict[str, Any]:
        capabilities = list(definition.get('capabilities') or [])
        allowed = [intent] if intent else capabilities
        if intent and capabilities and intent not in capabilities:
            return {'status': 'error', 'error': f'{definition["display_name"]} 不允许执行 {intent}'}
        # 子 Agent 循环里禁止再派单，避免 Agent 间递归调用
        allowed = [name for name in allowed if name not in ('agent_roster', 'delegate_agent')]
        if not allowed:
            return {
                'status': 'error',
                'error': '这个 Agent 还没有配置能力边界，请先在 Agent 中心勾选工具',
            }

        agent_id = definition['id']
        persona = str(definition.get('persona') or '').strip()
        persona = persona or f'你是 {definition.get("display_name") or agent_id}，负责执行分配给你的任务。'
        tools_text = '\n'.join(f'- {name}' for name in allowed)
        tools_text += '\n- wait_for（运行时工具：等待外部任务，单次最长由管理员配置）'
        if getattr(self.runner, 'telemetry', None) is not None:
            tools_text += '\n- tool_logs（运行时工具：查看工具心跳与进度）'
        if supports_native_web_search(provider):
            tools_text += '\n- 厂商原生联网搜索（服务端自动执行，结果附来源，不需要客户端调用）'
        system_prompt = (
            f'{persona}\n\n'
            '你是 Caos BioGuard 的专职子 Agent，可以连续调用工具完成任务。\n'
            '工作方式：\n'
            '1. 先判断是否需要数据；需要就调用工具，不要凭印象编造系统状态。\n'
            '2. 拿到工具结果后继续判断，必要时再调用其他工具；不要一次把所有工具都调完。\n'
            '3. 写操作会返回待确认；未确认前不要声称已经执行。\n'
            f'4. 最多思考 {loop["max_rounds"]} 轮、调用 {loop["max_tool_calls"]} 次工具，'
            '接近上限时先汇总已有结果。\n'
            '5. 最终用中文回答：先结论，再证据，再建议；不要输出代码围栏。\n\n'
            f'可用能力（只能调用这些）：\n{tools_text}\n\n'
            f'当前时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'
        )
        if args:
            system_prompt += f'\n初始参数：{json.dumps(args, ensure_ascii=False, default=str)}'

        try:
            engine = AgentLoop(
                self.runner, provider,
                max_rounds=loop['max_rounds'],
                max_tool_calls=loop['max_tool_calls'],
                timeout_seconds=loop['timeout_seconds'],
                wait_max_seconds=effective_value(self.runtime_settings(), 'tool_wait_max_seconds'),
                max_context_chars=loop['context_max_chars'],
                tool_result_chars=loop['tool_result_chars'],
                tool_compact_chars=loop['tool_compact_chars'],
                trace_chars=loop['trace_chars'],
                cancel_event=definition.get('_cancel_event'),
                on_open=definition.get('_on_open'),
            )
            run_kwargs = {'confirmed': confirmed, 'actor': 'agency'}
            try:
                params = inspect.signature(engine.run).parameters
                if 'run_id' in params:
                    run_kwargs['run_id'] = str(definition.get('_run_id') or '')
                if 'agent_id' in params:
                    run_kwargs['agent_id'] = agent_id
            except (TypeError, ValueError):
                pass
            result = engine.run(system_prompt, goal, allowed, **run_kwargs)
        except Exception as exc:
            logger.exception('Agent %s 多轮执行失败', agent_id)
            return {'status': 'error', 'error': str(exc)}

        result['agent'] = self._agent_ref(definition)
        result['mode'] = 'loop'
        if result.get('status') == 'ok':
            result['summary'] = result.get('summary') or f'{definition["display_name"]} 已完成'
        return result

    def _run_single(self, definition, goal, args, confirmed, intent) -> Dict[str, Any]:
        intents = list(definition.get('intents') or [])
        capability = intent
        if not capability:
            if len(intents) == 1:
                capability = intents[0]
            elif goal:
                try:
                    planned = self.planner.plan(goal, args)
                except Exception:
                    planned = ''
                capability = planned if planned in intents else ''
        if not capability:
            return {
                'status': 'error',
                'error': '这个 Agent 有多个能力，请指定 intent，或直接描述要做什么',
                'available_intents': intents,
            }
        if intents and capability not in intents:
            return {
                'status': 'error',
                'error': f'{definition["display_name"]} 不允许执行 {capability}',
                'available_intents': intents,
            }
        allowed = set(definition.get('capabilities') or [])
        if allowed and capability not in allowed:
            return {'status': 'error', 'error': f'能力 {capability} 不在该 Agent 的能力边界内'}

        try:
            data = self.catalog.invoke(capability, args, confirmed=confirmed)
        except ConfirmationRequired as confirm:
            return {
                'status': 'pending_confirmation',
                'confirm_hint': confirm.hint,
                'pending': {'intent': capability, 'arguments': confirm.payload or args},
                'summary': confirm.hint,
            }
        except CapabilityError as exc:
            return {'status': 'error', 'error': str(exc)}
        except Exception as exc:
            logger.exception('能力 %s 执行失败', capability)
            return {'status': 'error', 'error': str(exc)}

        return {
            'status': 'ok',
            'data': data,
            'summary': f'{definition["display_name"]} 已执行 {capability}',
            'output': json.dumps(data, ensure_ascii=False, indent=2, default=str),
        }

    def _loop_config(self, definition: Dict[str, Any]) -> Dict[str, Any]:
        settings = definition.get('settings') or {}
        raw = settings.get('loop') if isinstance(settings.get('loop'), dict) else {}
        runtime = self.runtime_settings()

        def pick(setting_key: str, raw_key: str, fallback: int) -> int:
            return clamp_value(runtime, setting_key, raw.get(raw_key, fallback))

        timeout = pick('loop_timeout_seconds', 'timeout_seconds',
                       effective_value(runtime, 'loop_timeout_seconds'))
        return {
            'enabled': bool(raw.get('enabled', True)),
            'max_rounds': pick('loop_max_rounds', 'max_rounds', effective_value(runtime, 'loop_max_rounds')),
            'max_tool_calls': pick('loop_max_tool_calls', 'max_tool_calls', effective_value(runtime, 'loop_max_tool_calls')),
            # 与等待上限的关系由 AgentLoop 再做一次硬约束，这里保留管理员配置值。
            'timeout_seconds': timeout,
            'context_max_chars': pick('context_max_chars', 'context_max_chars', effective_value(runtime, 'context_max_chars')),
            'tool_result_chars': pick('tool_result_chars', 'tool_result_chars', effective_value(runtime, 'tool_result_chars')),
            'tool_compact_chars': pick('tool_compact_chars', 'tool_compact_chars', effective_value(runtime, 'tool_compact_chars')),
            'trace_chars': pick('trace_chars', 'trace_chars', effective_value(runtime, 'trace_chars')),
        }

    def _provider_for(self, definition: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if self.assistant_store is None:
            return None
        provider = None
        provider_id = str(definition.get('model_provider_id') or '').strip()
        if provider_id:
            try:
                provider = self.assistant_store.get_provider(provider_id, with_key=True)
            except Exception:
                provider = None
            if provider and not provider.get('enabled'):
                provider = None
        if provider is None:
            try:
                provider = self.assistant_store.get_default_provider()
            except Exception:
                provider = None
        return provider

    # ------------------------------------------------------------------
    # 巡检日报 Agent
    # ------------------------------------------------------------------
    def _run_inspection(self, definition, args) -> Dict[str, Any]:
        report_date = str(args.get('date') or datetime.now().strftime('%Y-%m-%d'))
        force = bool(args.get('force'))
        settings = definition.get('settings') or {}
        use_llm = bool(args.get('use_llm', settings.get('use_llm', True)))

        existing = self._find_report(report_date)
        if existing and not force:
            return {
                'status': 'exists',
                'summary': f'{report_date} 已有巡检日报，未重复生成',
                'report': existing,
                'data': {'report_date': report_date, 'existing': True},
            }

        data = self._collect_inspection(report_date)
        data['agent_name'] = definition.get('display_name') or '巡检日报 Agent'
        evaluation = evaluate_inspection(data)
        status = evaluation['status']
        summary = evaluation['summary']
        categories = evaluation['categories']
        content = self._render_inspection(report_date, data, evaluation)
        if use_llm:
            polished = self._polish(
                definition,
                '请润色下面这份 Markdown 巡检日报：保留全部 "## " 二级标题、列表结构、'
                '所有关键数字和结论，不要增删板块，不要编造不存在的数据，不要输出代码围栏。\n\n'
                + content,
                1800,
            )
            # 模型输出跑偏（丢了板块结构）时宁可用规则正文，保证页面分块渲染可靠
            if polished and polished.count('## ') >= 3:
                content = polished if polished.lstrip().startswith('# ') else f'# 巡检日报 {report_date}\n\n{polished}'

        title = f'巡检日报 {report_date}'
        saved = False
        try:
            saved = bool(self.db_manager.save_agent_report(
                report_date, title, content, status, summary=summary, categories=categories,
            ))
        except TypeError:
            # 兼容尚未升级的老 db_manager（只接受 4 个参数）
            saved = bool(self.db_manager.save_agent_report(report_date, title, content, status))
        except Exception:
            logger.exception('保存巡检日报失败')

        notify = self._notify_report(definition, report_date, title, content, status)
        return {
            'status': 'ok',
            'summary': f'{title} 已生成（{_STATUS_LABELS.get(status, status)}）',
            'output': content,
            'data': {
                'report_date': report_date,
                'title': title,
                'status': status,
                'summary_text': summary,
                'categories': categories,
                'saved': saved,
                'notify': notify,
                'metrics': data.get('metrics', {}),
            },
        }

    def _collect_inspection(self, report_date: str) -> Dict[str, Any]:
        """采集巡检数据。所有人都按「报告日期当日」过滤，不再把历史日志当成当日新增。"""
        start = f'{report_date} 00:00:00'
        end = f'{report_date} 23:59:59'
        health = self._tool('health_check', {}) or {}
        devices = self._tool('query_devices', {}) or {}
        denied = self._tool('query_access', {
            'status': 'Denied', 'start_date': start, 'end_date': end, 'limit': 500,
        }) or {}
        attendance = self._tool('query_attendance', {
            'start_date': start, 'end_date': end, 'limit': 1000,
        }) or {}
        stats = self._tool('query_statistics', {
            'start_date': start, 'end_date': end,
        }) or {}
        logs = self._tool('query_system_logs', {
            'start_date': start, 'end_date': end, 'limit': 1000,
        }) or {}

        device_list = devices.get('devices') or []
        online = [d for d in device_list if d.get('is_online')]
        offline = [d for d in device_list if not d.get('is_online')]
        denied_records = denied.get('records') or []
        denied_users = Counter(str(r.get('user_name') or '未知') for r in denied_records)
        denied_unregistered = sum(1 for r in denied_records if is_unregistered_denied(r))
        attendance_records = attendance.get('records') or []
        attendance_status = Counter(str(r.get('status') or '未知') for r in attendance_records)
        attendance_kinds: Counter = Counter()
        attendance_anomalies = 0
        for record in attendance_records:
            kind = attendance_kind(record.get('status'), record.get('remark') or record.get('remarks'))
            if kind:
                attendance_kinds[kind] += 1
                attendance_anomalies += 1
        log_records = logs.get('records') or []
        log_levels = Counter(str(r.get('level') or 'INFO').upper() for r in log_records)
        error_logs = [r for r in log_records if str(r.get('level') or '').upper() == 'ERROR']
        error_modules = Counter(str(r.get('module') or '未分类') for r in error_logs)

        return {
            'report_date': report_date,
            'health': health,
            'devices': device_list,
            'online': len(online),
            'offline': offline,
            'denied_total': len(denied_records),
            'denied_unregistered': denied_unregistered,
            'denied_users': denied_users.most_common(8),
            'attendance_total': len(attendance_records),
            'attendance_status': dict(attendance_status),
            'attendance_kinds': summarize_attendance_kinds(dict(attendance_kinds)),
            'attendance_anomalies': attendance_anomalies,
            'statistics': stats,
            'logs': log_records,
            'log_levels': dict(log_levels),
            'error_modules': error_modules.most_common(5),
            'errors': error_logs[:10],
            'metrics': {
                'devices_total': len(device_list),
                'devices_online': len(online),
                'devices_offline': len(offline),
                'denied_total': len(denied_records),
                'denied_unregistered': denied_unregistered,
                'attendance_total': len(attendance_records),
                'attendance_anomalies': attendance_anomalies,
                'error_count': len(error_logs),
                'warning_count': _as_int(log_levels.get('WARNING')),
            },
        }

    def _inspection_status(self, data: Dict[str, Any]) -> str:
        return evaluate_inspection(data)['status']

    def _render_inspection(self, report_date: str, data: Dict[str, Any], evaluation: Any) -> str:
        if isinstance(evaluation, str):
            evaluation = evaluate_inspection(data)
        return render_inspection_markdown(report_date, data, evaluation)

    def _find_report(self, report_date: str) -> Optional[Dict[str, Any]]:
        try:
            rows = self.db_manager.get_agent_reports(limit=120) or []
        except Exception:
            return None
        for row in rows:
            if str(row.get('report_date') or '') == report_date:
                return {
                    'id': row.get('id'),
                    'title': row.get('title'),
                    'status': row.get('status'),
                    'created_at': row.get('created_at'),
                }
        return None

    def _notify_report(self, definition, report_date, title, content, status) -> Dict[str, Any]:
        settings = definition.get('settings') or {}
        mode = str(settings.get('push_mode') or 'abnormal')
        if mode == 'never' or (mode == 'abnormal' and status == 'normal'):
            return {'queued': False, 'reason': '当前推送策略不推送正常日报'}
        try:
            from notify.base import Event
            center = self.notify_factory() if self.notify_factory else None
            if center is None:
                from notify import get_notify_center
                center = get_notify_center()
            if center is None:
                return {'queued': False, 'reason': '通知中心未初始化'}
            event = Event(
                type='agent_report',
                level=status,
                title=title,
                content=content,
                meta={'report_date': report_date, 'agent_id': definition['id']},
            )
            center.dispatch_async(event)
            return {'queued': True, 'level': status}
        except Exception as exc:
            logger.warning('巡检日报通知提交失败: %s', exc)
            return {'queued': False, 'reason': str(exc)}

    # ------------------------------------------------------------------
    # 运行日志 Agent
    # ------------------------------------------------------------------
    def _run_log(self, definition, args) -> Dict[str, Any]:
        settings = definition.get('settings') or {}
        hours = max(1, min(_as_int(args.get('hours') or settings.get('hours') or 24), 720))
        limit = max(50, min(_as_int(args.get('limit') or settings.get('limit') or 500), 2000))
        use_llm = bool(args.get('use_llm', settings.get('use_llm', True)))
        logs = self._load_logs(limit, hours)
        analysis = self._analyze_logs(logs, hours)

        if use_llm:
            polished = self._polish(
                definition,
                '请根据下面的日志统计与错误样本，写一份中文运维分析：先给结论，再给排查顺序，'
                '最后给建议。只依据数据，不编造。不要输出代码围栏。\n\n'
                + json.dumps(analysis['evidence'], ensure_ascii=False, default=str),
                1200,
            )
            if polished:
                analysis['markdown'] = (
                    f"# 运行日志分析（最近 {hours} 小时）\n\n{polished.lstrip('# ').strip()}"
                )

        status = analysis['status']
        return {
            'status': 'ok',
            'summary': analysis['summary'],
            'output': analysis['markdown'],
            'data': {
                'status': status,
                'window_hours': hours,
                'counts': analysis['counts'],
                'top_modules': analysis['top_modules'],
                'error_samples': analysis['samples'],
                'health': 'ok' if status == 'normal' else 'attention',
            },
        }

    def _load_logs(self, limit: int, hours: int) -> List[Dict[str, Any]]:
        try:
            rows = self.db_manager.get_system_logs(limit=limit) or []
        except Exception:
            logger.exception('读取运行日志失败')
            return []
        cutoff = datetime.now() - timedelta(hours=hours)
        result = []
        for row in rows:
            if isinstance(row, dict):
                item = dict(row)
            else:
                values = list(row)
                keys = ['id', 'level', 'message', 'timestamp', 'module', 'device_id',
                        'sync_status', 'sync_timestamp']
                item = dict(zip(keys, values))
            stamp = item.get('timestamp')
            parsed = None
            if isinstance(stamp, datetime):
                parsed = stamp
            else:
                for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
                    try:
                        parsed = datetime.strptime(str(stamp), fmt)
                        break
                    except (TypeError, ValueError):
                        continue
            if parsed is not None and parsed < cutoff:
                continue
            item['level'] = str(item.get('level') or 'INFO').upper()
            result.append(item)
        return result

    def _analyze_logs(self, logs: List[Dict[str, Any]], hours: int) -> Dict[str, Any]:
        levels = Counter(item['level'] for item in logs)
        total = len(logs)
        errors = [item for item in logs if item['level'] in ('ERROR', 'CRITICAL')]
        warnings = [item for item in logs if item['level'] in ('WARNING', 'WARN')]
        module_errors = Counter(str(item.get('module') or '未知') for item in errors)
        module_warnings = Counter(str(item.get('module') or '未知') for item in warnings)
        message_counts = Counter(str(item.get('message') or '')[:180] for item in errors)

        error_ratio = len(errors) / total if total else 0
        if not total:
            status = 'normal'
        elif len(errors) >= 20 or (total >= 20 and error_ratio >= 0.25):
            status = 'critical'
        elif errors:
            status = 'warning'
        else:
            status = 'normal'

        top_modules = [
            {'module': name, 'errors': count, 'warnings': module_warnings.get(name, 0)}
            for name, count in module_errors.most_common(8)
        ]
        samples = [
            {
                'timestamp': item.get('timestamp'),
                'module': item.get('module'),
                'message': str(item.get('message') or '')[:300],
                'count': message_counts.get(str(item.get('message') or '')[:180], 1),
            }
            for item in errors[:10]
        ]

        suggestions = []
        if not total:
            suggestions.append('时间窗内没有日志，确认日志采集与同步是否正常。')
        if errors:
            suggestions.append(f'先看 {top_modules[0]["module"] if top_modules else "错误模块"}，'
                               '按时间排序确认是否为同一原因反复触发。')
        if any('timeout' in str(item.get('message')).lower() or '超时' in str(item.get('message'))
               for item in errors):
            suggestions.append('存在超时类错误，检查网络、云端连通性与同步间隔。')
        if any('camera' in str(item.get('message')).lower() or '摄像' in str(item.get('message'))
               for item in errors):
            suggestions.append('存在摄像头相关错误，检查设备占用、USB 连接与驱动。')
        if any('face' in str(item.get('message')).lower() or '人脸' in str(item.get('message'))
               for item in errors):
            suggestions.append('存在人脸识别相关错误，检查模型加载与底库完整性。')
        if not suggestions:
            suggestions.append('未发现需要立即处理的错误，保持观察。')

        status_text = {'normal': '正常', 'warning': '需要关注', 'critical': '异常'}.get(status, status)
        lines = [
            f'# 运行日志分析（最近 {hours} 小时）',
            '',
            f'**结论：{status_text}**',
            f'- 样本：{total} 条（ERROR {len(errors)} / WARNING {len(warnings)} / '
            f'其他 {total - len(errors) - len(warnings)}）',
            f'- 错误占比：{error_ratio:.1%}',
            '',
            '## 高频错误模块',
        ]
        if top_modules:
            lines.append('| 模块 | ERROR | WARNING |')
            lines.append('| --- | --- | --- |')
            for item in top_modules:
                lines.append(f"| {item['module']} | {item['errors']} | {item['warnings']} |")
        else:
            lines.append('无错误模块。')
        lines += ['', '## 最近错误']
        if samples:
            for item in samples[:8]:
                repeat = f"（重复 {item['count']} 次）" if item['count'] > 1 else ''
                lines.append(f"- `{item.get('timestamp') or ''}` [{item.get('module') or '-'}] "
                             f"{item['message']}{repeat}")
        else:
            lines.append('无错误记录。')
        lines += ['', '## 建议'] + [f'- {item}' for item in suggestions]
        lines.append(f'\n> 本分析由「运行日志 Agent」基于 {total} 条日志自动生成，仅供排查参考。')

        summary = f'最近 {hours} 小时 {total} 条日志，ERROR {len(errors)} 条'
        if top_modules:
            summary += f"，集中在 {top_modules[0]['module']}"
        return {
            'status': status,
            'counts': {'total': total, 'error': len(errors), 'warning': len(warnings)},
            'top_modules': top_modules,
            'samples': samples,
            'suggestions': suggestions,
            'summary': summary,
            'markdown': '\n'.join(lines),
            'evidence': {
                'window_hours': hours,
                'counts': {'total': total, 'error': len(errors), 'warning': len(warnings)},
                'top_modules': top_modules,
                'samples': samples,
                'suggestions': suggestions,
            },
        }

    # ------------------------------------------------------------------
    # 模型润色
    # ------------------------------------------------------------------
    def _polish(self, definition, prompt: str, max_tokens: int) -> str:
        if self.assistant_store is None:
            return ''
        try:
            config = None
            provider_id = definition.get('model_provider_id') or ''
            if provider_id:
                config = self.assistant_store.get_provider(provider_id)
            if not config:
                config = self.assistant_store.get_default_provider()
            if not config or not config.get('model'):
                return ''
            from agent_tools.assistant.providers import ProviderClient
            client = ProviderClient(config)
            answer = self._complete(
                client, config,
                (definition.get('persona') or '') + '\n只输出最终正文，不要解释过程。',
                [{'role': 'user', 'content': prompt}], max_tokens=max_tokens,
                run_id=str(definition.get('_run_id') or ''),
                agent_id=str(definition.get('id') or ''),
            )
            text = (answer or {}).get('text') or ''
            text = re.sub(r'^```[a-zA-Z]*\s*|\s*```$', '', text.strip())
            return text if len(text) >= 40 else ''
        except Exception:
            logger.warning('Agent %s 模型润色失败，使用规则结果', definition.get('id'), exc_info=True)
            return ''

    # ------------------------------------------------------------------
    # 工具封装 / 调度
    # ------------------------------------------------------------------
    def _tool(self, name: str, args: Dict[str, Any]) -> Any:
        if self.tool_registry is None:
            return None
        try:
            body, _code = self.tool_registry.dispatch(name, dict(args))
        except Exception:
            logger.warning('工具 %s 调用失败', name, exc_info=True)
            return None
        if isinstance(body, dict) and body.get('status') == 'ok':
            return body.get('result')
        return None

    def _schedule_text(self, item: Dict[str, Any]) -> str:
        schedule = item.get('schedule') or {}
        if not schedule.get('enabled'):
            return '未启用'
        return f"每天 {schedule.get('time') or '08:30'}"

    def _next_run_text(self, item: Dict[str, Any]) -> str:
        schedule = item.get('schedule') or {}
        if not schedule.get('enabled'):
            return ''
        hour, minute = _parse_time(schedule.get('time'))
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target.strftime('%Y-%m-%d %H:%M')

    def tick(self, now: Optional[datetime] = None) -> List[str]:
        """检查一次定时任务，返回本次触发的 Agent ID。"""
        now = now or datetime.now()
        run_date = now.strftime('%Y-%m-%d')
        fired = []
        for item in self.store.list_agents():
            if not item.get('enabled'):
                continue
            schedule = item.get('schedule') or {}
            if not schedule.get('enabled') or schedule.get('type', 'daily') != 'daily':
                continue
            hour, minute = _parse_time(schedule.get('time'))
            if (now.hour, now.minute) < (hour, minute):
                continue
            if not self.store.claim_schedule(item['id'], run_date):
                continue
            fired.append(item['id'])
            threading.Thread(
                target=self._run_scheduled, args=(item['id'],), daemon=True,
                name=f"agent-schedule-{item['id']}",
            ).start()
        return fired

    def _run_scheduled(self, agent_id: str) -> None:
        with self._lock:
            if agent_id in self._scheduled_running:
                return
            self._scheduled_running.add(agent_id)
        try:
            self.run(agent_id, trigger='schedule')
        finally:
            with self._lock:
                self._scheduled_running.discard(agent_id)

    def _agent_ref(self, definition: Dict[str, Any]) -> Dict[str, Any]:
        return {
            'id': definition.get('id'),
            'display_name': definition.get('display_name'),
            'role': definition.get('role'),
        }

    def _default_summary(self, status: str, result: Dict[str, Any]) -> str:
        if status == 'pending_confirmation':
            return result.get('confirm_hint') or '等待确认'
        if status == 'exists':
            return result.get('summary') or '已存在'
        if status == 'ok':
            return result.get('summary') or '执行完成'
        if status == 'cancelled':
            return result.get('summary') or '已手动停止'
        return result.get('error') or '执行失败'

    def _audit(self, definition: Dict[str, Any], status: str, summary: str, trigger: str) -> None:
        try:
            sensitivity = 'high' if any(
                name in ('add_face', 'delete_face', 'set_config', 'trigger_sync',
                         'trigger_reconcile')
                for name in (definition.get('capabilities') or [])
            ) else 'normal'
            self.db_manager.add_admin_log(
                f'agent:{trigger}', 'agent_run', definition['id'],
                summary[:1500], sensitivity,
            )
        except Exception:
            pass