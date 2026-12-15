"""Agent 执行服务：把名册、能力目录、巡检/日志技能与定时调度串起来。"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from agent_tools.agents.capabilities import CapabilityError, ConfirmationRequired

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

    def __init__(self, store: AgencyStore, agent_system: Any, db_manager: Any,
                 config_manager: Any, tool_registry: Any, base_dir: str = '',
                 assistant_store: Any = None, notify_factory: Any = None):
        self.store = store
        self.system = agent_system
        self.db_manager = db_manager
        self.config_manager = config_manager
        self.tool_registry = tool_registry
        self.base_dir = base_dir
        self.assistant_store = assistant_store
        self.notify_factory = notify_factory
        self._stop = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None
        self._scheduled_running: set = set()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # 生命周期 / 外部依赖
    # ------------------------------------------------------------------
    def attach_providers(self, assistant_store: Any) -> None:
        self.assistant_store = assistant_store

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
            catalog = self.system.catalog.list()
        except Exception:
            catalog = []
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
    def run(self, agent_id: str, goal: str = '', arguments: Optional[Dict[str, Any]] = None,
            trigger: str = 'manual', confirmed: bool = False, intent: str = '',
            force: bool = False) -> Dict[str, Any]:
        definition = self.store.get_agent(agent_id)
        if definition is None:
            return {'status': 'error', 'error': f'Agent 不存在：{agent_id}'}
        if not definition.get('enabled'):
            return {'status': 'error', 'error': f"{definition['display_name']} 已禁用"}

        args = dict(arguments or {})
        if force:
            args['force'] = True
        run_id = self.store.start_run(
            agent_id, definition['display_name'], trigger, goal, intent, args,
        )
        started = time.time()
        try:
            result = self._execute(definition, goal, args, trigger, confirmed, intent)
        except Exception as exc:
            logger.exception('Agent %s 执行失败', agent_id)
            duration = int((time.time() - started) * 1000)
            self.store.finish_run(run_id, 'error', error=str(exc), duration_ms=duration)
            self._audit(definition, 'error', str(exc), trigger)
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
            'error': 'error',
        }.get(status, status)
        self.store.finish_run(
            run_id, run_status, output=output[:120000], summary=summary[:2000],
            error=result.get('error', ''), duration_ms=duration,
        )
        self._audit(definition, run_status, summary, trigger)
        result['run_id'] = run_id
        result['agent'] = self._agent_ref(definition)
        result['duration_ms'] = duration
        return result

    def dispatch(self, goal: str, agent_id: str = '',
                 arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """主 Agent 派单：显式指定优先，其次关键词规则，最后让模型选。"""
        text = str(goal or '')
        if not agent_id:
            agent_id = self._rule_pick(text)
        if not agent_id:
            agent_id = self._llm_pick(text)
        if not agent_id:
            return {
                'status': 'error',
                'error': '没有匹配到合适的 Agent，请显式选择或换一种说法',
                'agents': self.roster(),
            }
        result = self.run(agent_id, goal=goal, arguments=arguments, trigger='dispatch')
        result['dispatched_to'] = agent_id
        return result

    def _rule_pick(self, goal: str) -> str:
        text = goal or ''
        if '巡检' in text or ('日报' in text and '考勤' not in text):
            return 'inspection_agent'
        if '日志' in text and any(word in text for word in ('分析', '异常', '排查', '巡检')):
            return 'log_agent'
        try:
            intent = self.system.orchestrator.planner.plan(text, {})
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
            answer = client.complete('你是严谨的任务路由器，只输出 JSON。',
                                     [{'role': 'user', 'content': prompt}], max_tokens=80)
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
        agent_id = definition['id']
        if agent_id == 'inspection_agent':
            return self._run_inspection(definition, args)
        if agent_id == 'log_agent':
            return self._run_log(definition, args)
        if agent_id == 'orchestrator' or definition.get('role') == 'orchestrator':
            return self._run_orchestrator(definition, goal, args, confirmed, intent)
        return self._run_generic(definition, goal, args, confirmed, intent)

    def _run_orchestrator(self, definition, goal, args, confirmed, intent) -> Dict[str, Any]:
        result = self.system.frontstage.submit(
            goal=goal, intent=intent, arguments=args, confirmed=confirmed,
            sender='agency',
        )
        body = result.to_dict()
        status = body.get('status')
        if status == 'pending_confirmation':
            return {
                'status': 'pending_confirmation',
                'confirm_hint': body.get('confirm_hint') or '该操作需要确认',
                'pending': body.get('pending') or {},
                'data': body.get('data'),
                'summary': body.get('confirm_hint') or '等待确认',
            }
        if status != 'ok':
            message = ''
            if body.get('messages'):
                message = body['messages'][0].get('text') or ''
            return {'status': 'error', 'error': message or '主 Agent 执行失败', 'data': body.get('data')}
        return {
            'status': 'ok',
            'data': body.get('data'),
            'summary': f"{definition['display_name']} 已完成任务",
            'output': json.dumps(body.get('data'), ensure_ascii=False, indent=2, default=str),
        }

    def _run_generic(self, definition, goal, args, confirmed, intent) -> Dict[str, Any]:
        intents = list(definition.get('intents') or [])
        capability = intent
        if not capability:
            if len(intents) == 1:
                capability = intents[0]
            elif goal:
                try:
                    planned = self.system.orchestrator.planner.plan(goal, args)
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
            data = self.system.catalog.invoke(capability, args, confirmed=confirmed)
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
        status = self._inspection_status(data)
        content = self._render_inspection(report_date, data, status)
        if use_llm:
            polished = self._polish(
                definition,
                '请把下面的巡检数据写成一份中文 Markdown 巡检日报，保留所有关键数字，'
                '不要编造不存在的数据。结构：结论、设备、门禁、考勤、日志、建议。'
                '不要输出代码围栏。\n\n' + json.dumps(data, ensure_ascii=False, default=str),
                1800,
            )
            if polished:
                content = f'# 巡检日报 {report_date}\n\n{polished.lstrip("# ").strip()}'

        title = f'巡检日报 {report_date}'
        saved = False
        try:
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
                'saved': saved,
                'notify': notify,
                'metrics': data.get('metrics', {}),
            },
        }

    def _collect_inspection(self, report_date: str) -> Dict[str, Any]:
        start = f'{report_date} 00:00:00'
        end = f'{report_date} 23:59:59'
        health = self._tool('health_check', {}) or {}
        devices = self._tool('query_devices', {}) or {}
        denied = self._tool('query_access', {
            'status': 'Denied', 'start_date': start, 'end_date': end, 'limit': 300,
        }) or {}
        attendance = self._tool('query_attendance', {
            'start_date': start, 'end_date': end, 'limit': 800,
        }) or {}
        stats = self._tool('query_statistics', {
            'start_date': start, 'end_date': end,
        }) or {}
        logs = self._tool('query_system_logs', {'limit': 300}) or {}

        device_list = devices.get('devices') or []
        online = [d for d in device_list if d.get('is_online')]
        offline = [d for d in device_list if not d.get('is_online')]
        denied_records = denied.get('records') or []
        denied_users = Counter(str(r.get('user_name') or '未知') for r in denied_records)
        attendance_records = attendance.get('records') or []
        attendance_status = Counter(str(r.get('status') or '未知') for r in attendance_records)
        log_records = logs.get('records') or []
        log_levels = Counter(str(r.get('level') or 'INFO').upper() for r in log_records)
        error_logs = [r for r in log_records if str(r.get('level') or '').upper() == 'ERROR']

        return {
            'report_date': report_date,
            'health': health,
            'devices': device_list,
            'online': len(online),
            'offline': offline,
            'denied_total': len(denied_records),
            'denied_users': denied_users.most_common(8),
            'attendance_total': len(attendance_records),
            'attendance_status': dict(attendance_status),
            'statistics': stats,
            'logs': log_records,
            'log_levels': dict(log_levels),
            'errors': error_logs[:10],
            'metrics': {
                'devices_total': len(device_list),
                'devices_online': len(online),
                'devices_offline': len(offline),
                'denied_total': len(denied_records),
                'attendance_total': len(attendance_records),
                'error_count': _as_int((stats.get('system') or {}).get('error_count'))
                or len(error_logs),
            },
        }

    def _inspection_status(self, data: Dict[str, Any]) -> str:
        health = data.get('health') or {}
        metrics = data.get('metrics') or {}
        total = _as_int(metrics.get('devices_total'))
        offline = _as_int(metrics.get('devices_offline'))
        errors = _as_int(metrics.get('error_count'))
        if health.get('service') != 'ok':
            return 'critical'
        if total >= 3 and offline / max(total, 1) >= 0.5:
            return 'critical'
        if errors >= 10:
            return 'critical'
        if offline or _as_int(metrics.get('denied_total')) or errors:
            return 'warning'
        return 'normal'

    def _render_inspection(self, report_date: str, data: Dict[str, Any], status: str) -> str:
        labels = {'normal': '正常', 'warning': '告警', 'critical': '严重'}
        health = data.get('health') or {}
        metrics = data.get('metrics') or {}
        devices = data.get('devices') or []
        offline = data.get('offline') or []
        denied_users = data.get('denied_users') or []
        attendance_status = data.get('attendance_status') or {}
        errors = data.get('errors') or []

        lines = [
            f'# 巡检日报 {report_date}',
            '',
            f"**总体结论：{labels.get(status, status)}**　生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            '',
            '## 一、系统健康',
            f"- 服务状态：{health.get('service') or '未知'}",
            f"- 云端同步：{'已启用' if health.get('cloud_enabled') else '未启用'}",
            f"- MySQL：{'可连接' if health.get('mysql_connectable') else '未连接/未配置'}",
            f"- 对象存储：{'已配置' if health.get('s3_configured') else '未配置'}",
            '',
            '## 二、设备在线',
            f"- 设备总数：{_as_int(metrics.get('devices_total'))}，在线 {_as_int(metrics.get('devices_online'))}，"
            f"离线 {_as_int(metrics.get('devices_offline'))}",
        ]
        if offline:
            lines.append('- 离线清单：')
            for device in offline[:10]:
                lines.append(
                    f"  - `{device.get('device_id') or device.get('machine_code') or '未知'}`"
                    f"（最近心跳：{device.get('last_seen') or '无'}）"
                )
        else:
            lines.append('- 离线清单：无')
        lines += [
            '',
            '## 三、门禁异常',
            f"- 拒绝通行：{_as_int(metrics.get('denied_total'))} 次",
        ]
        if denied_users:
            lines.append('- 高频被拒人员：')
            for name, count in denied_users:
                lines.append(f'  - {name}：{count} 次')
        else:
            lines.append('- 高频被拒人员：无')
        lines += [
            '',
            '## 四、考勤概览',
            f"- 今日考勤记录：{_as_int(metrics.get('attendance_total'))} 条",
        ]
        if attendance_status:
            for name, count in sorted(attendance_status.items(), key=lambda item: -item[1])[:8]:
                lines.append(f'  - {name}：{count}')
        else:
            lines.append('  - 暂无记录')
        lines += [
            '',
            '## 五、运行日志',
            f"- ERROR：{_as_int((data.get('log_levels') or {}).get('ERROR'))} 条，"
            f"WARNING：{_as_int((data.get('log_levels') or {}).get('WARNING'))} 条",
        ]
        if errors:
            lines.append('- 最近错误：')
            for item in errors[:6]:
                lines.append(f"  - `{item.get('timestamp') or ''}` [{item.get('module') or '-'}] "
                             f"{str(item.get('message') or '')[:160]}")
        else:
            lines.append('- 最近错误：无')
        lines += ['', '## 六、建议']
        suggestions = []
        if health.get('service') != 'ok':
            suggestions.append('服务健康检查未通过，先检查后台进程与数据库连接。')
        if offline:
            suggestions.append(f'有 {len(offline)} 台设备离线，检查网络、电源与心跳服务。')
        if _as_int(metrics.get('denied_total')):
            suggestions.append('存在拒绝通行，核对被拒人员权限与黑名单设置。')
        if _as_int(metrics.get('error_count')):
            suggestions.append('运行日志有错误，按「运行日志 → Agent 分析」定位高频模块。')
        if not suggestions:
            suggestions.append('各项指标正常，保持当前巡检频率。')
        lines += [f'- {item}' for item in suggestions]
        lines.append(f"\n> 本报告由「{data.get('agent_name') or '巡检日报 Agent'}」自动生成，"
                     '数据来自考勤/门禁/设备/日志只读查询。')
        return '\n'.join(lines)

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
            answer = client.complete(
                (definition.get('persona') or '') + '\n只输出最终正文，不要解释过程。',
                [{'role': 'user', 'content': prompt}],
                max_tokens=max_tokens,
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