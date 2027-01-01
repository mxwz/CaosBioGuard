"""认知运行时服务：观察 → 打分 → 审议 → 账本 / 记忆 / 复盘 / 反馈。

常驻循环本身仍是观察模式（不自动执行任何动作）；管理员显式触发的 L1/L2 动作
（生成式语音播报、通知管理员）由 :class:`~agent_tools.mind.actions.ActionService` 执行并记入动作账本。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from .actions import ACTION_CATALOG, RISK_LEVELS, ActionService
from .autonomy import MindAutonomy
from .bus import EventBus, get_global_bus
from .events import MindEvent, event_label, new_event
from .learning import MindLearner
from .salience import (
    DEFAULT_THRESHOLDS, DEFAULT_WEIGHTS, HABITUATION_WINDOW_SECONDS,
    compute_salience, route_lane,
)
from .store import MindStore, format_ts
from .voice import SpeechService

logger = logging.getLogger('mind')

DEFAULT_SETTINGS: Dict[str, Any] = {
    'enabled': True,
    'paused': False,
    'weights': dict(DEFAULT_WEIGHTS),
    'thresholds': dict(DEFAULT_THRESHOLDS),
    'max_deliberations_per_hour': 12,
    'reflection_interval_seconds': 3600,
    'device_probe_interval_seconds': 60,
    'llm_deliberation': True,
    'llm_reflection': True,
    'llm_max_tokens': 700,
    'feedback_bias': {},
    'risk_overrides': {},
    'device_states': {},
    # 生成式表达层（发言文本由模型现场生成，不存任何固定话术）
    'tts_voice': '',
    'speech_max_chars': 160,
    'speech_timeout_seconds': 30,
    'speech_loud_level': 100,
    # 管理员授权（默认普通用户；授权后持久启用管理员权限，可收回）
    'admin_grant': {},
    # 自学习（回放评测 / 阈值自适应 / 技能提炼影子提案）
    'learning_interval_seconds': 21600,
    # 反证检查与现场多轮对话（阶段 5）
    'counter_evidence_window_seconds': 120,
    'live_max_turns': 4,
    'live_max_seconds': 120,
    # P6：常设目标、治理策略、通知值班与健康检查
    'goals': [],
    'dual_control_actions': ['speak.live'],
    'quiet_hours': {'enabled': False, 'start': 22, 'end': 7, 'critical_bypass': True},
    'on_call_schedule': [],
    'on_site_roster': [],
    'daily_report_enabled': True,
    'daily_report_hour': 9,
    'health_interval_seconds': 300,
    'log_error_threshold': 20,
    'llm_skill_induction': True,
    'qt_events_enabled': True,
    # 现场录音留存：0 表示不落盘；1-30 天内的 WAV 写入私有目录并由健康检查清理过期文件
    'live_audio_retention_days': 0,
    # P7：空闲自主审议 / 内驱目标提案 / 跨天计划 / 只读假设验证
    'autonomy_enabled': True,
    'autonomy_interval_seconds': 1800,
    'autonomy_llm': True,
    'autonomy_max_goals': 2,
    'autonomy_max_hypotheses': 4,
    'autonomy_plan_horizon_days': 7,
}

_DICT_MERGE_KEYS = ('weights', 'thresholds')
_UNKNOWN_SUBJECTS = {'', '未注册人员', '未知', 'unknown', 'Unknown', '—'}
_VALID_RISKS = ('L0', 'L1', 'L2', 'L3')

_THINK_SYSTEM_PROMPT = (
    '你是 CaosBioGuard 的常驻认知运行时，当前处于【观察模式】：你只能看、想、建议，'
    '没有任何执行器权限，不要声称你已经执行了任何动作。\n'
    '你会收到一条经过注意力筛选的事件，以及相关上下文（同主题近期事件、基线统计、相关记忆）。\n'
    '请给出：1) 一句话解释可能发生了什么；2) 2–4 个假设及置信度；3) 还需要什么证据；'
    '4) 建议动作（每条带风险级别 L0 只读 / L1 轻可逆 / L2 可逆有影响 / L3 不可逆或高影响）；'
    '5) 是否值得让管理员关注（needs_human）。\n'
    '不要泄露个人隐私，不要编造上下文里没有的数据。只输出一个 JSON 对象，不要代码围栏：\n'
    '{"thought":"...","hypotheses":[{"text":"...","confidence":0.0}],'
    '"suggested_actions":[{"action":"...","risk":"L0","needs_human":false}],'
    '"needs_human":false,"confidence":0.0}'
)

_REFLECT_SYSTEM_PROMPT = (
    '你是 CaosBioGuard 的常驻认知运行时（观察模式）。下面是你最近一个观察窗口的事件统计与摘要。\n'
    '请用第一人称写 2–4 句复盘：发生了什么、有什么值得明天继续留意的问题。'
    '不要编造未出现的数据，不要声称执行了任何动作。只输出 JSON：'
    '{"summary":"...","questions":["..."]}'
)


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    raw = str(text or '').strip()
    if not raw:
        return None
    if raw.startswith('```'):
        raw = raw.strip('`')
        if raw.lower().startswith('json'):
            raw = raw[4:]
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (TypeError, ValueError):
        pass
    start = raw.find('{')
    end = raw.rfind('}')
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
        return data if isinstance(data, dict) else None
    except (TypeError, ValueError):
        return None


def _clean_hypotheses(raw: Any) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str):
            text, confidence = item, 0.5
        elif isinstance(item, dict):
            text = str(item.get('text') or '').strip()
            try:
                confidence = float(item.get('confidence', 0.5))
            except (TypeError, ValueError):
                confidence = 0.5
        else:
            continue
        if not text:
            continue
        result.append({'text': text[:300], 'confidence': round(max(0.0, min(1.0, confidence)), 2)})
        if len(result) >= 5:
            break
    return result


def _clean_actions(raw: Any) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str):
            action, risk, needs_human = item, 'L0', False
        elif isinstance(item, dict):
            action = str(item.get('action') or '').strip()
            risk = str(item.get('risk') or 'L0').strip().upper()
            needs_human = bool(item.get('needs_human'))
        else:
            continue
        if not action:
            continue
        if risk not in _VALID_RISKS:
            risk = 'L2'
        result.append({
            'action': action[:300], 'risk': risk,
            'needs_human': needs_human, 'executed': False,
        })
        if len(result) >= 5:
            break
    return result


class MindService:
    """常驻认知运行时的业务服务。"""

    def __init__(self, store: MindStore, bus: Optional[EventBus] = None, *,
                 db_manager: Any = None, assistant_store: Any = None,
                 llm_caller: Optional[Callable[[str, str], str]] = None,
                 telemetry: Any = None, base_dir: str = '',
                 sync_store: Any = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.bus = bus or get_global_bus()
        self.db_manager = db_manager
        self.assistant_store = assistant_store
        self._llm_caller = llm_caller
        self.telemetry = telemetry
        self.base_dir = base_dir
        self.sync_store = sync_store
        self._clock = clock
        self.loop_running = False
        self._loop: Any = None
        self._lifecycle_lock = threading.Lock()
        self.actions = ActionService(self)
        self.learning = MindLearner(self)
        self.autonomy = MindAutonomy(self)
        try:
            from .health import HealthMonitor
            self.health = HealthMonitor(self, base_dir=base_dir)
        except Exception:  # noqa: BLE001
            logger.warning('健康检查组件初始化失败', exc_info=True)
            self.health = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> bool:
        """启动常驻循环；环境变量 CAOS_DISABLE_MIND_RUNTIME=1 可关闭。"""
        if os.environ.get('CAOS_DISABLE_MIND_RUNTIME', '').lower() in ('1', 'true', 'yes'):
            logger.info('认知运行时已被 CAOS_DISABLE_MIND_RUNTIME 禁用')
            return False
        with self._lifecycle_lock:
            if self._loop is not None and self.loop_running:
                return True
            from .loop import MindLoop
            self._loop = MindLoop(self)
            self._loop.start()
            return True

    def shutdown(self) -> None:
        with self._lifecycle_lock:
            loop, self._loop = self._loop, None
        if loop is not None:
            try:
                loop.stop()
            except Exception:  # noqa: BLE001
                logger.warning('认知循环停止异常', exc_info=True)
        self.loop_running = False

    def attach_provider_store(self, assistant_store: Any) -> None:
        self.assistant_store = assistant_store

    # ------------------------------------------------------------------
    # 设置
    # ------------------------------------------------------------------
    def _get(self, key: str) -> Any:
        default = DEFAULT_SETTINGS.get(key)
        value = self.store.get_setting(key, default)
        if value is None:
            return default
        if isinstance(default, dict) and isinstance(value, dict):
            if key in _DICT_MERGE_KEYS:
                merged = dict(default)
                merged.update(value)
                return merged
            return value
        return value

    def _set(self, key: str, value: Any) -> None:
        self.store.set_setting(key, value, now=self._clock())

    # ------------------------------------------------------------------
    # 常设目标 / 治理策略 / 通知静默与值班
    # ------------------------------------------------------------------
    def compute_goal_relevance(self, event: MindEvent) -> float:
        """按管理员配置的常设目标 + 已批准的内驱目标计算事件相关性；均未配置时保持中性 0.5。"""
        goals = self._get('goals')
        goals = list(goals) if isinstance(goals, list) else []
        try:
            for item in self.store.list_goals(status='active', limit=30):
                goals.append({
                    'text': str(item.get('title') or ''),
                    'keywords': item.get('keywords') or [],
                    'weight': item.get('priority', 0.8),
                })
        except Exception:  # noqa: BLE001
            logger.debug('读取自主生效目标失败', exc_info=True)
        if not goals:
            return 0.5
        try:
            payload = event.payload or {}
            hay = ' '.join([
                str(event.type or ''), str(event.node or ''),
                str(payload.get('subject') or ''), str(payload.get('detail') or ''),
                str(payload.get('purpose') or ''),
            ]).lower()
        except Exception:  # noqa: BLE001
            hay = str(getattr(event, 'type', '') or '').lower()
        best = 0.0
        for goal in goals[:60]:
            if isinstance(goal, str):
                text, keywords, weight = goal, [], 0.8
            elif isinstance(goal, dict):
                text = str(goal.get('text') or '').strip()
                raw_kw = goal.get('keywords')
                if isinstance(raw_kw, str):
                    keywords = [k.strip() for k in raw_kw.replace('，', ',').split(',') if k.strip()]
                elif isinstance(raw_kw, list):
                    keywords = [str(k).strip() for k in raw_kw if str(k).strip()]
                else:
                    keywords = []
                try:
                    weight = float(goal.get('weight', 0.8))
                except (TypeError, ValueError):
                    weight = 0.8
            else:
                continue
            weight = max(0.1, min(1.0, weight))
            tokens = list(keywords)
            if text:
                for sep in (' ', ',', '，', '/', '、', ';', '；'):
                    text = text.replace(sep, ' ')
                tokens.extend([t for t in text.split() if t])
                tokens.append(text.strip().lower())
            if any(tok and tok.lower() in hay for tok in tokens):
                best = max(best, weight)
        return round(best if best > 0 else 0.1, 4)

    def quiet_hours_status(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = float(now if now is not None else self._clock())
        cfg = self._get('quiet_hours')
        if not isinstance(cfg, dict) or not bool(cfg.get('enabled')):
            return {'active': False, 'enabled': False}
        try:
            start = int(cfg.get('start', 22)) % 24
            end = int(cfg.get('end', 7)) % 24
        except (TypeError, ValueError):
            return {'active': False, 'enabled': False, 'error': 'invalid quiet_hours'}
        dt = datetime.fromtimestamp(now)
        hour = dt.hour
        active = (start <= hour < end) if start < end else (hour >= start or hour < end)
        if start == end:
            active = False
        deliver_at = now
        if active:
            try:
                target = dt.replace(hour=end, minute=0, second=0, microsecond=0)
                if target.timestamp() <= now:
                    target = datetime.fromtimestamp(now + 86400).replace(
                        hour=end, minute=0, second=0, microsecond=0)
                deliver_at = float(target.timestamp())
            except Exception:  # noqa: BLE001
                deliver_at = now + 3600
        return {
            'active': bool(active), 'enabled': True, 'start': start, 'end': end,
            'critical_bypass': bool(cfg.get('critical_bypass', True)),
            'deliver_at': float(deliver_at),
            'deliver_at_text': datetime.fromtimestamp(deliver_at).strftime('%Y-%m-%d %H:%M'),
        }

    def current_on_call(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = float(now if now is not None else self._clock())
        schedule = self._get('on_call_schedule')
        if not isinstance(schedule, list):
            return {}
        dt = datetime.fromtimestamp(now)
        hour, weekday = dt.hour, dt.weekday()
        for item in schedule:
            if not isinstance(item, dict):
                continue
            name = str(item.get('name') or '').strip()
            if not name:
                continue
            days = item.get('days')
            if isinstance(days, list) and days and weekday not in [int(d) for d in days if str(d).isdigit()]:
                continue
            try:
                start = int(item.get('start', 0)) % 24
                end = int(item.get('end', 24)) % 24
            except (TypeError, ValueError):
                continue
            if start == end:
                active = True
            elif start < end:
                active = start <= hour < end
            else:
                active = hour >= start or hour < end
            if active:
                return {'name': name, 'start': start, 'end': end}
        return {}

    def update_governance(self, payload: Dict[str, Any], actor: str = 'admin') -> Dict[str, Any]:
        """管理员更新常设目标 / 双人审批 / 静默时段 / 值班表 / 现场名册 / 日报策略。"""
        data = payload if isinstance(payload, dict) else {}
        changed: Dict[str, Any] = {}
        before: Dict[str, Any] = {}
        if 'goals' in data:
            raw = data.get('goals')
            goals: List[Dict[str, Any]] = []
            if isinstance(raw, str):
                raw = [line.strip() for line in raw.splitlines() if line.strip()]
            if isinstance(raw, list):
                for item in raw[:30]:
                    if isinstance(item, str):
                        text, keywords, weight = item.strip(), [], 0.8
                    elif isinstance(item, dict):
                        text = str(item.get('text') or '').strip()
                        kws = item.get('keywords')
                        keywords = ([str(k).strip() for k in kws if str(k).strip()]
                                    if isinstance(kws, list) else [])
                        try:
                            weight = float(item.get('weight', 0.8))
                        except (TypeError, ValueError):
                            weight = 0.8
                    else:
                        continue
                    if not text and not keywords:
                        continue
                    goals.append({'text': text[:200], 'keywords': keywords[:12],
                                  'weight': round(max(0.1, min(1.0, weight)), 2)})
            before['goals'] = self._get('goals')
            changed['goals'] = goals
        if 'dual_control_actions' in data:
            raw = data.get('dual_control_actions')
            allowed = {'speak.warn', 'speak.live'}
            values = raw if isinstance(raw, list) else []
            before['dual_control_actions'] = self._get('dual_control_actions')
            changed['dual_control_actions'] = sorted({str(v) for v in values if str(v) in allowed})
        if 'quiet_hours' in data and isinstance(data.get('quiet_hours'), dict):
            raw = data['quiet_hours']
            try:
                start = int(raw.get('start', 22)) % 24
                end = int(raw.get('end', 7)) % 24
            except (TypeError, ValueError):
                return {'ok': False, 'error': '静默时段起止小时必须是 0-23 的整数'}
            before['quiet_hours'] = self._get('quiet_hours')
            changed['quiet_hours'] = {
                'enabled': bool(raw.get('enabled', False)), 'start': start, 'end': end,
                'critical_bypass': bool(raw.get('critical_bypass', True)),
            }
        if 'on_call_schedule' in data:
            raw = data.get('on_call_schedule') if isinstance(data.get('on_call_schedule'), list) else []
            schedule: List[Dict[str, Any]] = []
            for item in raw[:30]:
                if not isinstance(item, dict):
                    continue
                name = str(item.get('name') or '').strip()[:40]
                if not name:
                    continue
                try:
                    start = int(item.get('start', 0)) % 24
                    end = int(item.get('end', 24)) % 24
                except (TypeError, ValueError):
                    continue
                entry: Dict[str, Any] = {'name': name, 'start': start, 'end': end}
                days = item.get('days')
                if isinstance(days, list):
                    entry['days'] = sorted({int(d) for d in days if str(d).isdigit() and 0 <= int(d) <= 6})
                schedule.append(entry)
            before['on_call_schedule'] = self._get('on_call_schedule')
            changed['on_call_schedule'] = schedule
        if 'on_site_roster' in data:
            raw = data.get('on_site_roster') if isinstance(data.get('on_site_roster'), list) else []
            roster: List[Dict[str, Any]] = []
            for item in raw[:200]:
                if not isinstance(item, dict):
                    continue
                subject = str(item.get('subject') or '').strip()[:80]
                if not subject:
                    continue
                entry = {'subject': subject, 'node': str(item.get('node') or '').strip()[:60]}
                for key in ('start', 'end'):
                    if item.get(key) is not None:
                        try:
                            entry[key] = int(item.get(key)) % 24
                        except (TypeError, ValueError):
                            pass
                days = item.get('days')
                if isinstance(days, list):
                    entry['days'] = sorted({int(d) for d in days if str(d).isdigit() and 0 <= int(d) <= 6})
                roster.append(entry)
            before['on_site_roster'] = self._get('on_site_roster')
            changed['on_site_roster'] = roster
        if 'daily_report_enabled' in data:
            before['daily_report_enabled'] = self._get('daily_report_enabled')
            changed['daily_report_enabled'] = bool(data.get('daily_report_enabled'))
        if 'daily_report_hour' in data:
            try:
                hour = int(data.get('daily_report_hour'))
            except (TypeError, ValueError):
                return {'ok': False, 'error': '日报小时必须是 0-23 的整数'}
            before['daily_report_hour'] = self._get('daily_report_hour')
            changed['daily_report_hour'] = max(0, min(23, hour))
        if 'health_interval_seconds' in data:
            try:
                interval = int(data.get('health_interval_seconds'))
            except (TypeError, ValueError):
                return {'ok': False, 'error': '健康检查间隔必须是整数秒'}
            before['health_interval_seconds'] = self._get('health_interval_seconds')
            changed['health_interval_seconds'] = max(30, min(86400, interval))
        if 'log_error_threshold' in data:
            try:
                threshold = int(data.get('log_error_threshold'))
            except (TypeError, ValueError):
                return {'ok': False, 'error': '日志错误阈值必须是整数'}
            before['log_error_threshold'] = self._get('log_error_threshold')
            changed['log_error_threshold'] = max(5, min(10000, threshold))
        if 'llm_skill_induction' in data:
            before['llm_skill_induction'] = self._get('llm_skill_induction')
            changed['llm_skill_induction'] = bool(data.get('llm_skill_induction'))
        if 'qt_events_enabled' in data:
            before['qt_events_enabled'] = self._get('qt_events_enabled')
            changed['qt_events_enabled'] = bool(data.get('qt_events_enabled'))
        if 'live_audio_retention_days' in data:
            try:
                days = float(data.get('live_audio_retention_days'))
            except (TypeError, ValueError):
                return {'ok': False, 'error': '现场录音保留天数必须是 0-30 的数字'}
            before['live_audio_retention_days'] = self._get('live_audio_retention_days')
            changed['live_audio_retention_days'] = max(0.0, min(30.0, days))
        if 'autonomy_enabled' in data:
            before['autonomy_enabled'] = self._get('autonomy_enabled')
            changed['autonomy_enabled'] = bool(data.get('autonomy_enabled'))
        if 'autonomy_llm' in data:
            before['autonomy_llm'] = self._get('autonomy_llm')
            changed['autonomy_llm'] = bool(data.get('autonomy_llm'))
        if 'autonomy_interval_seconds' in data:
            try:
                interval = int(data.get('autonomy_interval_seconds'))
            except (TypeError, ValueError):
                return {'ok': False, 'error': '自主审议间隔必须是整数秒'}
            before['autonomy_interval_seconds'] = self._get('autonomy_interval_seconds')
            changed['autonomy_interval_seconds'] = max(60, min(86400, interval))
        if 'autonomy_max_goals' in data:
            try:
                max_goals = int(data.get('autonomy_max_goals'))
            except (TypeError, ValueError):
                return {'ok': False, 'error': '每轮最多候选目标数必须是整数'}
            before['autonomy_max_goals'] = self._get('autonomy_max_goals')
            changed['autonomy_max_goals'] = max(1, min(5, max_goals))
        if 'autonomy_max_hypotheses' in data:
            try:
                max_hyps = int(data.get('autonomy_max_hypotheses'))
            except (TypeError, ValueError):
                return {'ok': False, 'error': '每轮最多假设数必须是整数'}
            before['autonomy_max_hypotheses'] = self._get('autonomy_max_hypotheses')
            changed['autonomy_max_hypotheses'] = max(1, min(10, max_hyps))
        if 'autonomy_plan_horizon_days' in data:
            try:
                days = int(data.get('autonomy_plan_horizon_days'))
            except (TypeError, ValueError):
                return {'ok': False, 'error': '跨天计划跨度必须是整数天'}
            before['autonomy_plan_horizon_days'] = self._get('autonomy_plan_horizon_days')
            changed['autonomy_plan_horizon_days'] = max(1, min(30, days))
        if not changed:
            return {'ok': False, 'code': 'invalid', 'error': '没有可更新的治理字段'}
        for key, value in changed.items():
            self._set(key, value)
        audit = self.store.add_rule_audit(
            'governance', 'update', actor=actor, before=before, after=changed,
            note='更新治理策略', ts=self._clock(),
        )
        return {'ok': True, 'settings': self.public_settings(), 'updated': list(changed.keys()),
                'audit': audit}

    # ------------------------------------------------------------------
    # 健康检查 / 运行指标 / 日报
    # ------------------------------------------------------------------
    def run_health(self, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        if self.health is None:
            return None
        return self.health.maybe_run(now)

    def health_snapshot(self) -> Optional[Dict[str, Any]]:
        value = self.store.get_setting('last_health', None)
        return value if isinstance(value, dict) else None

    def metrics(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = float(now if now is not None else self._clock())
        base = self.store.count_action_eval_metrics(now=now)
        latest = ((base.get('evals') or {}).get('last') or {}).get('metrics') or {}
        replay = {
            'accuracy': latest.get('accuracy'), 'precision': latest.get('precision'),
            'recall': latest.get('recall'), 'f1': latest.get('f1'),
            'missed': latest.get('missed'), 'disturbed': latest.get('disturbed'),
            'labeled': latest.get('labeled'), 'eval_ts': ((base.get('evals') or {}).get('last') or {}).get('ts'),
        }
        return {
            'ts': now,
            'replay': replay,
            **base,
            'runtime': {
                'loop_running': bool(self.loop_running),
                'paused': self.paused,
                'bus_size': self.bus.qsize(),
                'bus_dropped': self.bus.dropped,
                'on_call': self.current_on_call(now).get('name', ''),
                'quiet_hours': self.quiet_hours_status(now),
            },
        }

    def maybe_send_daily_report(self, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        now = float(now if now is not None else self._clock())
        if not bool(self._get('daily_report_enabled')):
            return None
        try:
            hour = int(self._get('daily_report_hour') if self._get('daily_report_hour') is not None else 9) % 24
        except (TypeError, ValueError):
            hour = 9
        dt = datetime.fromtimestamp(now)
        if dt.hour < hour:
            return None
        date_text = dt.strftime('%Y-%m-%d')
        if str(self.store.get_setting('last_daily_report_date', '') or '') == date_text:
            return None
        # 没有配置通知中心时不创建动作/通知，等管理员配置后再补发当天日报
        try:
            if self.actions._notify() is None:
                return {'skipped': True, 'reason': 'no_notify_center', 'date': date_text}
        except Exception:  # noqa: BLE001
            return {'skipped': True, 'reason': 'no_notify_center', 'date': date_text}
        events = self.store.events_between(now - 86400, now, limit=5000)
        stats = self._summarize_events(events)
        metrics = self.metrics(now)
        health = self.health_snapshot() or {}
        on_call = self.current_on_call(now)
        lines = [
            f'观察窗口：{date_text}（近 24 小时）',
            f'事件 {len(events)} 条：认证通过 {int(stats["by_type"].get("auth.passed") or 0)} 次，'
            f'拒绝 {int(stats["by_type"].get("auth.denied") or 0)} 次，'
            f'离线 {int(stats["by_type"].get("device.offline") or 0)} 次。',
            f'动作账本：共 {metrics["actions"]["total"]} 条，失败 {metrics["actions"]["failed"]} 条；'
            f'通知 {metrics["notifications"]["total"]} 条，升级 {metrics["notifications"]["escalated"]} 条。',
            f'现场对话 {metrics["live_sessions"]["total"]} 次（交回 {metrics["live_sessions"]["handback"]} 次）。',
            f'健康检查：{"正常" if health.get("ok", True) else "发现异常 " + str(len(health.get("anomalies") or [])) + " 项"}'
            + (f'；值班人：{on_call["name"]}' if on_call.get('name') else ''),
        ]
        content = '\n'.join(lines)
        result = self.actions.notify_admin(
            title=f'认知运行时日报 {date_text}', content=content,
            level='info', require_receipt=False, requested_by='mind.daily_report',
        )
        if result.get('ok'):
            self.store.set_setting('last_daily_report_date', date_text, now=now)
        return {'date': date_text, 'content': content, 'result': result}

    @property
    def paused(self) -> bool:
        return bool(self._get('paused'))

    def pause(self) -> Dict[str, Any]:
        self._set('paused', True)
        aborted: List[Dict[str, Any]] = []
        try:
            # 急停必须立即结束正在进行的 L3 现场对话并恢复音量/释放租约
            aborted = self.actions.abort_active_live_sessions('paused', now=self._clock())
        except Exception:  # noqa: BLE001
            logger.warning('急停收口现场对话失败', exc_info=True)
        status = self.status()
        status['live_aborted'] = aborted
        return status

    def resume(self) -> Dict[str, Any]:
        self._set('paused', False)
        return self.status()

    # ------------------------------------------------------------------
    # 事件入口
    # ------------------------------------------------------------------
    def ingest(self, event_type: str, payload: Optional[Dict[str, Any]] = None, *,
               node: str = '', source: str = 'api', ts: Optional[float] = None,
               dedupe_key: str = '', causality_id: str = '',
               confidence: float = 1.0) -> Dict[str, Any]:
        event = new_event(
            event_type, payload, node=node, source=source, ts=ts,
            dedupe_key=dedupe_key, causality_id=causality_id, confidence=confidence,
        )
        result = self.observe(event)
        return result or {'duplicate': True, 'event_id': event.event_id, 'lane': 'duplicate'}

    def observe(self, event: MindEvent) -> Optional[Dict[str, Any]]:
        """记录一条事件并完成注意力路由；重复事件返回 None。"""
        if not isinstance(event, MindEvent):
            event = MindEvent.from_dict(event)
        now = self._clock()
        if not bool(self._get('enabled')):
            return None
        if not self.store.add_event(event, now=now):
            return None

        key = event.baseline_key
        baseline = self.store.get_baseline(key)
        repeats = self.store.count_recent_fingerprint(
            event.fingerprint, since=event.ts - HABITUATION_WINDOW_SECONDS,
            exclude_event_id=event.event_id,
        )
        bias_all = self._get('feedback_bias') or {}
        bias = bias_all.get(event.type) if isinstance(bias_all, dict) else None
        goal_relevance = self.compute_goal_relevance(event)
        result = compute_salience(
            event, baseline=baseline, repeats=repeats,
            weights=self._get('weights'), risk_overrides=self._get('risk_overrides'),
            feedback_bias=bias if isinstance(bias, dict) else None,
            goal_relevance=goal_relevance,
        )
        self.store.bump_baseline(key, event.hour, now=now)

        if self.paused:
            return {'event_id': event.event_id, 'lane': 'paused', 'salience': result.score,
                    'components': result.components}

        lane = route_lane(result.score, self._get('thresholds'))
        reason = ''
        if lane == 'deliberate':
            limit = int(self._get('max_deliberations_per_hour') or 12)
            used = self.store.count_journal(lane='deliberate', since=now - 3600)
            if used >= limit:
                lane, reason = 'archive', 'budget'

        base_entry: Dict[str, Any] = {
            'ts': now,
            'event_id': event.event_id,
            'event_type': event.type,
            'node': event.node,
            'lane': lane,
            'salience': result.score,
            'components': result.components,
            'needs_human': False,
            'confidence': 0.5,
            'engine': 'rule',
        }

        if lane == 'drop':
            return {'event_id': event.event_id, 'lane': lane, 'salience': result.score,
                    'components': result.components}

        if lane == 'archive':
            label = event_label(event.type)
            why = '（注意力预算已满，降级归档）' if reason == 'budget' else ''
            base_entry.update({
                'thought': f'归档：{label} @ {event.node or "云端/本机"}'
                           f'（显著度 {result.score:.2f}）{why}',
                'hypotheses': [],
                'suggested_actions': [],
            })
            journal_id = self.store.add_journal(base_entry)
            return {'event_id': event.event_id, 'lane': lane, 'salience': result.score,
                    'components': result.components, 'journal_id': journal_id, 'reason': reason}

        thinking = self._think(event, result, baseline)
        base_entry.update(thinking)
        journal_id = self.store.add_journal(base_entry)
        # 常设规则：只有经过审议（deliberate）的事件才评估，命中按管理员预先建立的规则自动处置
        rule_results: List[Dict[str, Any]] = []
        try:
            rule_results = self.actions.evaluate_rules(
                event, result,
                {'thought': thinking.get('thought', ''),
                 'journal_id': journal_id,
                 'needs_human': thinking.get('needs_human', False)},
            )
        except Exception:  # noqa: BLE001
            logger.warning('评估常设规则失败', exc_info=True)
        return {
            'event_id': event.event_id, 'lane': 'deliberate', 'salience': result.score,
            'components': result.components, 'journal_id': journal_id,
            'thought': thinking.get('thought', ''), 'needs_human': thinking.get('needs_human', False),
            'engine': thinking.get('engine', 'rule'), 'rule_results': rule_results,
        }

    # ------------------------------------------------------------------
    # 审议
    # ------------------------------------------------------------------
    def _build_context(self, event: MindEvent,
                       baseline: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        # 基线必须在 bump 之前读取：审议时说的是「此前」的基线，和显著度分量保持一致
        if baseline is None:
            baseline = self.store.get_baseline(event.baseline_key)
        subject_events: List[Dict[str, Any]] = []
        if event.subject:
            subject_events = self.store.recent_by_subject(
                event.subject, limit=5, exclude_event_id=event.event_id,
            )
        repeats = self.store.count_recent_fingerprint(
            event.fingerprint, since=event.ts - HABITUATION_WINDOW_SECONDS,
            exclude_event_id=event.event_id,
        )
        memories = self.store.search_memories(event.node or event.type, limit=3)
        return {
            'baseline': baseline,
            'subject_events': subject_events,
            'repeats': repeats,
            'memories': memories,
        }

    def _rule_think(self, event: MindEvent, salience: Any, context: Dict[str, Any]) -> Dict[str, Any]:
        etype = event.type
        payload = event.payload
        node = event.node or '云端/本机'
        when = format_ts(event.ts)
        subject = event.subject
        modality = str(payload.get('modality') or '').strip()
        mod_text = f'（{modality}）' if modality else ''
        base = context.get('baseline') or {'total': 0, 'hours': [0] * 24}
        total = int(base.get('total') or 0)
        hours = base.get('hours') or [0] * 24
        hour = event.hour
        hour_count = int(hours[hour]) if 0 <= hour < 24 and hour < len(hours) else 0
        rarity = ('此前该节点没有同类事件基线。' if total <= 0
                  else f'此前该节点同类事件共 {total} 次，其中此时段 {hour_count} 次。')

        hypotheses: List[Dict[str, Any]] = []
        actions: List[Dict[str, Any]] = []
        needs_human = False
        confidence = 0.4

        if etype == 'auth.denied':
            unknown = subject in _UNKNOWN_SUBJECTS
            prior = [e for e in context.get('subject_events') or [] if e.get('type') == 'auth.passed']
            if unknown:
                hypotheses.append({'text': '未注册人员尝试通行', 'confidence': 0.55})
                hypotheses.append({'text': '已注册人员的特征未匹配（角度/光线/遮挡）', 'confidence': 0.30})
            elif prior:
                hypotheses.append({
                    'text': f'{subject} 此前多次正常通过（近期 {len(prior)} 次），'
                            '本次更可能是识别质量下降或权限/策略变化',
                    'confidence': 0.55,
                })
                hypotheses.append({'text': '本人无误但当前策略不允许通行', 'confidence': 0.30})
                hypotheses.append({'text': '他人冒用或试探', 'confidence': 0.15})
            else:
                hypotheses.append({
                    'text': f'{subject} 近期没有通过记录：可能是新权限未生效、策略变化或非本人',
                    'confidence': 0.50,
                })
                hypotheses.append({'text': '识别质量不足导致拒识', 'confidence': 0.35})
            if int(context.get('repeats') or 0) >= 2:
                hypotheses.append({
                    'text': f'10 分钟内同一对象已重复触发（含本次共 {int(context["repeats"]) + 1} 次）：'
                            '操作不熟、设备异常或试探',
                    'confidence': 0.50,
                })
            top = max(hypotheses, key=lambda h: h['confidence'])
            thought = (f'{when}，节点 {node} 发生认证拒绝：{subject or "未知对象"}{mod_text}。{rarity}'
                       f'较可能的解释：{top["text"]}（置信度 {int(round(top["confidence"] * 100))}%）。')
            actions = [
                {'action': '回看该事件前后的抓拍与设备日志，确认是否本人、是否策略变化',
                 'risk': 'L0', 'needs_human': False},
                {'action': '若同一对象 10 分钟内重复 ≥3 次或发生在深夜，建议管理员关注',
                 'risk': 'L1', 'needs_human': True},
            ]
            night = hour < 6 or hour >= 23
            needs_human = bool(int(context.get('repeats') or 0) >= 2 or (unknown and night))
            confidence = 0.45

        elif etype == 'auth.passed':
            unknown = subject in _UNKNOWN_SUBJECTS
            if unknown:
                thought = (f'{when}，节点 {node} 记录到一次“认证通过”但对象未署名/未注册，'
                           f'需要核对记录来源。{rarity}')
                hypotheses = [
                    {'text': '记录字段缺失或同步载荷不完整', 'confidence': 0.45},
                    {'text': '未注册人员被放行（策略异常）', 'confidence': 0.35},
                ]
                actions = [{'action': '核对本次通行的原始记录与策略', 'risk': 'L0', 'needs_human': True}]
                needs_human = True
            else:
                thought = f'{when}，节点 {node} 正常放行：{subject}{mod_text}。{rarity}'
                hypotheses = [{'text': f'{subject} 正常通行', 'confidence': 0.90}]
            confidence = 0.7

        elif etype == 'device.offline':
            last_seen = str(payload.get('last_seen') or '—')
            thought = f'{when}，节点 {node} 离线（最后在线：{last_seen}）。{rarity}'
            hypotheses = [
                {'text': '网络中断', 'confidence': 0.35},
                {'text': '断电或设备关机', 'confidence': 0.30},
                {'text': '设备/服务故障', 'confidence': 0.20},
                {'text': '计划内维护', 'confidence': 0.15},
            ]
            actions = [
                {'action': '确认设备电源与网络，查看该节点最近日志', 'risk': 'L0', 'needs_human': False},
                {'action': '若离线持续，通知设备负责人', 'risk': 'L1', 'needs_human': True},
            ]
            needs_human = True
            confidence = 0.5

        elif etype == 'device.online':
            last_seen = str(payload.get('last_seen') or '—')
            thought = f'{when}，节点 {node} 恢复在线（最后记录：{last_seen}）。{rarity}'
            hypotheses = [{'text': '设备已恢复上报', 'confidence': 0.85}]
            confidence = 0.7

        else:
            compact = json.dumps(payload, ensure_ascii=False)[:220]
            thought = (f'{when}，节点 {node} 出现「{event_label(etype)}」（{etype}）：{compact}。'
                       f'{rarity}暂无对应规则，先记录待归因。')
            hypotheses = [{'text': '未归类信号，原因待确认', 'confidence': 0.30}]
            actions = [{'action': '查看原始载荷与来源，补充事件类型规则',
                        'risk': 'L0', 'needs_human': False}]
            confidence = 0.3

        return {
            'thought': thought,
            'hypotheses': _clean_hypotheses(hypotheses),
            'suggested_actions': _clean_actions(actions),
            'needs_human': bool(needs_human),
            'confidence': confidence,
            'engine': 'rule',
        }

    def _llm_think(self, event: MindEvent, salience: Any, context: Dict[str, Any],
                   rule: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        digest = {
            'event': {
                'type': event.type, 'label': event_label(event.type),
                'node': event.node, 'ts': format_ts(event.ts), 'payload': event.payload,
                'source': event.source, 'confidence': event.confidence,
            },
            'salience': {'score': salience.score, 'components': salience.components},
            'baseline': context.get('baseline'),
            'repeats_in_10min': context.get('repeats'),
            'recent_subject_events': [
                {'type': e.get('type'), 'ts': format_ts(e.get('ts')),
                 'payload': e.get('payload')}
                for e in (context.get('subject_events') or [])[:5]
            ],
            'related_memories': [
                {'kind': m.get('kind'), 'content': m.get('content'),
                 'confidence': m.get('confidence')}
                for m in (context.get('memories') or [])[:3]
            ],
            'rule_draft': {
                'thought': rule.get('thought'),
                'hypotheses': rule.get('hypotheses'),
            },
            'mode': 'observe_only',
        }
        raw = self._call_llm(
            _THINK_SYSTEM_PROMPT, json.dumps(digest, ensure_ascii=False, default=str),
            max_tokens=int(self._get('llm_max_tokens') or 700),
        )
        data = _extract_json(raw)
        if not data:
            return None
        thought = str(data.get('thought') or '').strip()
        if len(thought) < 4:
            return None
        hypotheses = _clean_hypotheses(data.get('hypotheses'))
        actions = _clean_actions(data.get('suggested_actions'))
        try:
            confidence = max(0.0, min(1.0, float(data.get('confidence', 0.5))))
        except (TypeError, ValueError):
            confidence = 0.5
        return {
            'thought': thought[:1200],
            'hypotheses': hypotheses or rule.get('hypotheses') or [],
            'suggested_actions': actions,
            'needs_human': bool(data.get('needs_human')),
            'confidence': round(confidence, 2),
            'engine': 'llm',
        }

    def _think(self, event: MindEvent, salience: Any,
               baseline: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        context = self._build_context(event, baseline)
        rule = self._rule_think(event, salience, context)
        if bool(self._get('llm_deliberation')):
            try:
                llm = self._llm_think(event, salience, context, rule)
            except Exception:  # noqa: BLE001 - 模型失败不能影响入账
                logger.warning('LLM 审议异常，回退规则审议', exc_info=True)
                llm = None
            if llm:
                return llm
        return rule

    def _call_llm(self, system_prompt: str, user_prompt: str, *, max_tokens: int = 700) -> str:
        if self._llm_caller is not None:
            try:
                return str(self._llm_caller(system_prompt, user_prompt) or '')
            except Exception:  # noqa: BLE001
                logger.warning('注入的 LLM 调用器失败', exc_info=True)
                return ''
        if self.assistant_store is None:
            return ''
        try:
            config = None
            if getattr(self, 'provider_id', ''):
                config = self.assistant_store.get_provider(self.provider_id)
            if not config:
                config = self.assistant_store.get_default_provider()
            if not config or not config.get('model'):
                return ''
            from agent_tools.assistant.providers import ProviderClient
            client = ProviderClient(config)
            answer = client.complete(
                system_prompt, [{'role': 'user', 'content': user_prompt}],
                max_tokens=max_tokens,
            )
            if self.telemetry is not None and isinstance(answer, dict):
                try:
                    self.telemetry.record_usage(
                        source='mind', provider_id=config.get('id') or '',
                        provider_name=config.get('name') or '',
                        model=config.get('model') or '', usage=answer.get('usage'),
                    )
                except Exception:  # noqa: BLE001
                    pass
            return str((answer or {}).get('text') or '')
        except Exception:  # noqa: BLE001
            logger.warning('模型服务调用失败，回退规则审议', exc_info=True)
            return ''

    # ------------------------------------------------------------------
    # 反馈（让「上心程度」从管理员反馈里学）
    # ------------------------------------------------------------------
    def feedback(self, journal_id: int, verdict: str, note: str = '') -> Optional[Dict[str, Any]]:
        verdict = str(verdict or '').strip()
        if verdict not in ('important', 'not_important'):
            raise ValueError('feedback 只能是 important 或 not_important')
        entry = self.store.get_journal(int(journal_id))
        if not entry:
            return None
        updated = self.store.update_feedback(int(journal_id), verdict, note, now=self._clock())
        if updated and entry.get('lane') == 'deliberate' and entry.get('event_type'):
            bias = dict(self._get('feedback_bias') or {})
            item = dict(bias.get(entry['event_type']) or {})
            item[verdict] = int(item.get(verdict) or 0) + 1
            bias[entry['event_type']] = item
            self._set('feedback_bias', bias)
        return updated

    # ------------------------------------------------------------------
    # 设备探针（世界模型）
    # ------------------------------------------------------------------
    def probe_devices(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = float(now if now is not None else self._clock())
        if self.db_manager is None:
            return {'ok': False, 'reason': 'no db_manager'}
        try:
            devices = self.db_manager.get_all_devices() or []
        except Exception:  # noqa: BLE001
            logger.warning('设备状态探测失败', exc_info=True)
            return {'ok': False, 'reason': 'probe_failed'}
        prev = self._get('device_states') or {}
        if not isinstance(prev, dict):
            prev = {}
        states = dict(prev)
        changes: List[Dict[str, Any]] = []
        for item in devices:
            if not isinstance(item, dict):
                continue
            device_id = str(item.get('device_id') or '').strip()
            if not device_id:
                continue
            online = bool(item.get('is_online'))
            old = prev.get(device_id)
            states[device_id] = online
            if old is not None and bool(old) != online:
                event_type = 'device.online' if online else 'device.offline'
                event = new_event(
                    event_type,
                    {'last_seen': str(item.get('last_seen') or ''),
                     'machine_code': str(item.get('machine_code') or '')},
                    node=device_id, source='probe', ts=now,
                    dedupe_key=f'probe:{event_type}:{device_id}:{int(now)}',
                )
                result = self.observe(event)
                if result:
                    changes.append(result)
        self._set('device_states', states)
        return {'ok': True, 'devices': len(states), 'events': changes}

    # ------------------------------------------------------------------
    # 慢循环：复盘与记忆沉淀
    # ------------------------------------------------------------------
    def _summarize_events(self, events: List[Dict[str, Any]]) -> Dict[str, Any]:
        by_type: Counter = Counter()
        by_node: Dict[str, Counter] = defaultdict(Counter)
        denied_hours: Dict[str, Counter] = defaultdict(Counter)
        for item in events:
            etype = str(item.get('type') or '')
            node = str(item.get('node') or '云端/本机')
            by_type[etype] += 1
            by_node[node][etype] += 1
            if etype == 'auth.denied':
                try:
                    hour = time.localtime(float(item.get('ts') or 0)).tm_hour
                except (TypeError, ValueError, OSError):
                    hour = 0
                denied_hours[node][hour] += 1
        return {
            'total': len(events),
            'by_type': dict(by_type),
            'by_node': {node: dict(counter) for node, counter in by_node.items()},
            'denied_hours': {node: dict(counter) for node, counter in denied_hours.items()},
        }

    def reflect(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = float(now if now is not None else self._clock())
        last = float(self.store.get_setting('last_reflection_at', 0) or 0)
        start = last if (0 < last <= now and now - last <= 7 * 86400) else now - 86400
        events = self.store.events_between(start, now, limit=5000)
        stats = self._summarize_events(events)
        date_text = datetime.fromtimestamp(now).strftime('%Y-%m-%d')
        memories_created = 0
        memories_before = self.store.count_memories()

        if events:
            # 1) 每节点当日摘要
            for node, counts in stats['by_node'].items():
                node_events = [e for e in events if (e.get('node') or '云端/本机') == node]
                passed = int(counts.get('auth.passed') or 0)
                denied = int(counts.get('auth.denied') or 0)
                offline = int(counts.get('device.offline') or 0)
                content = (f'{date_text} 节点 {node}：事件 {len(node_events)} 条，'
                           f'认证通过 {passed} 次、拒绝 {denied} 次、离线 {offline} 次。')
                top_hours = Counter(stats['denied_hours'].get(node) or {}).most_common(3)
                if top_hours:
                    content += '拒绝集中在 ' + '、'.join(f'{int(h):02d} 点' for h, _ in top_hours) + '。'
                self.store.upsert_memory(
                    'semantic', f'daily:{date_text}:{node}', content,
                    confidence=0.6, evidence=[e['event_id'] for e in node_events[:30]],
                    now=now,
                )
            # 2) 近 7 天时段规律
            week_events = self.store.events_between(now - 7 * 86400, now, limit=5000)
            bucket: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
            for item in week_events:
                etype = str(item.get('type') or '')
                if etype not in ('auth.passed', 'auth.denied', 'device.offline'):
                    continue
                try:
                    hour = time.localtime(float(item.get('ts') or 0)).tm_hour
                except (TypeError, ValueError, OSError):
                    continue
                bucket[(etype, str(item.get('node') or ''), hour)].append(item)
            for (etype, node, hour), items in bucket.items():
                count = len(items)
                if count < 3:
                    continue
                self.store.upsert_memory(
                    'semantic', f'pattern:hour:{etype}:{node}:{hour}',
                    f'近 7 天，节点 {node or "云端/本机"} 的「{event_label(etype)}」多发生在 '
                    f'{hour:02d}:00–{(hour + 1) % 24:02d}:00（{count} 次）。',
                    confidence=min(0.9, 0.3 + 0.1 * count),
                    evidence=[e['event_id'] for e in items[:20]],
                    meta={'hour': hour, 'window_days': 7}, now=now,
                )
            # 3) 自我状态
            first_row = self.store.events_between(0, now, limit=1)
            first_ts = float(first_row[0]['ts']) if first_row else now
            days = max(1, int((now - first_ts) // 86400) + 1)
            self.store.upsert_memory(
                'self', 'self.state',
                f'我已在云端持续观察 {days} 天：累计记录事件 {self.store.count_events()} 条，'
                f'长期记忆 {self.store.count_memories()} 条；最近一次复盘：{date_text}。',
                confidence=0.9, now=now, conflict_guard=True,
            )

        memories_created = max(0, self.store.count_memories() - memories_before)

        passed_total = int(stats['by_type'].get('auth.passed') or 0)
        denied_total = int(stats['by_type'].get('auth.denied') or 0)
        offline_total = int(stats['by_type'].get('device.offline') or 0)
        if events:
            content = (f'{date_text} 复盘：窗口内 {len(events)} 条事件，认证通过 {passed_total} 次、'
                       f'拒绝 {denied_total} 次、设备离线 {offline_total} 次；写入 {memories_created} 条记忆。')
        else:
            content = f'{date_text} 复盘：窗口内没有新事件，保持待机观察。'
        engine = 'rule'
        questions: List[str] = []
        if events and bool(self._get('llm_reflection')):
            digest = {
                'date': date_text, 'stats': stats,
                'samples': [
                    {'type': e.get('type'), 'node': e.get('node'), 'ts': format_ts(e.get('ts')),
                     'payload': e.get('payload')}
                    for e in events[-20:]
                ],
            }
            raw = self._call_llm(
                _REFLECT_SYSTEM_PROMPT, json.dumps(digest, ensure_ascii=False, default=str),
                max_tokens=int(self._get('llm_max_tokens') or 700),
            )
            data = _extract_json(raw)
            summary = str((data or {}).get('summary') or '').strip()
            if len(summary) >= 4:
                content = summary[:1200]
                engine = 'llm'
                raw_questions = (data or {}).get('questions')
                if isinstance(raw_questions, list):
                    questions = [str(q).strip()[:200] for q in raw_questions if str(q).strip()][:3]
                if questions:
                    content += '\n待查：' + '；'.join(questions)

        self.store.add_reflection(now, content, dict(stats, questions=questions),
                                  memories_created, engine)
        self._set('last_reflection_at', now)
        logger.info('认知复盘完成：%d 条事件，%d 条新记忆（%s）', len(events), memories_created, engine)
        return {'ts': now, 'events': len(events), 'memories_created': memories_created,
                'content': content, 'engine': engine, 'stats': stats, 'questions': questions}

    # ------------------------------------------------------------------
    # 慢循环调度（由 MindLoop 调用，也可单测直接调用）
    # ------------------------------------------------------------------
    def tick_idle(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = float(now if now is not None else self._clock())
        # 先收口超时的现场对话（恢复音量、释放租约、交回管理员），再处理过期租约兜底
        try:
            live_expired = self.actions.expire_live_sessions(now)
        except Exception:  # noqa: BLE001
            logger.warning('超时现场对话收口失败', exc_info=True)
            live_expired = []
        # 收口过期租约：进程若在播报/对话中途退出，按快照把现场音量/静音恢复回来
        try:
            recovered = self.actions.recover_expired_leases(now)
        except Exception:  # noqa: BLE001
            logger.warning('过期租约恢复检查失败', exc_info=True)
            recovered = []
        if not bool(self._get('enabled')) or self.paused:
            live_aborted: List[Dict[str, Any]] = []
            if self.paused:
                try:
                    # 兜底：若会话在急停设置生效后才创建，也在慢循环里立即收口并恢复现场
                    live_aborted = self.actions.abort_active_live_sessions('paused', now=now)
                except Exception:  # noqa: BLE001
                    logger.warning('急停收口残留现场对话失败', exc_info=True)
            return {'ok': False, 'paused': True, 'lease_recovery': recovered,
                    'live_expired': live_expired, 'live_aborted': live_aborted}
        result: Dict[str, Any] = {'ok': True, 'probe': None, 'reflection': None,
                                  'lease_recovery': recovered, 'live_expired': live_expired,
                                  'notification_escalations': [], 'learning': None,
                                  'deferred_deliveries': [], 'remote_poll': [],
                                  'health': None, 'daily_report': None, 'qt_events': None,
                                  'autonomy': None}
        # 静默时段延迟通知：到点后补发
        try:
            result['deferred_deliveries'] = self.actions.deliver_deferred_notifications(now)
        except Exception:  # noqa: BLE001
            logger.warning('延迟通知补发失败', exc_info=True)
        # 远端边缘节点命令结果回填
        try:
            result['remote_poll'] = self.actions.poll_remote_commands(now)
        except Exception:  # noqa: BLE001
            logger.warning('远端命令回填失败', exc_info=True)
        # 通知回执：超时未确认的逐级升级重发
        try:
            result['notification_escalations'] = self.actions.escalate_notifications(now)
        except Exception:  # noqa: BLE001
            logger.warning('通知回执升级检查失败', exc_info=True)
        # 边缘 Qt 旁路事件
        if self.health is not None:
            try:
                result['qt_events'] = self.health.drain_qt(now)
            except Exception:  # noqa: BLE001
                logger.warning('Qt 旁路事件消费失败', exc_info=True)
        # 健康检查（磁盘 / 存储 / 日志错误突增）
        if self.health is not None:
            try:
                result['health'] = self.run_health(now)
            except Exception:  # noqa: BLE001
                logger.warning('慢循环健康检查失败', exc_info=True)
        # 每日运行日报
        try:
            result['daily_report'] = self.maybe_send_daily_report(now)
        except Exception:  # noqa: BLE001
            logger.warning('每日运行日报发送失败', exc_info=True)
        probe_interval = float(self._get('device_probe_interval_seconds') or 60)
        last_probe = float(self.store.get_setting('last_probe_at', 0) or 0)
        if now - last_probe >= probe_interval:
            try:
                result['probe'] = self.probe_devices(now)
            finally:
                self._set('last_probe_at', now)
        reflect_interval = float(self._get('reflection_interval_seconds') or 3600)
        last_reflect = float(self.store.get_setting('last_reflection_at', 0) or 0)
        if now - last_reflect >= reflect_interval:
            try:
                result['reflection'] = self.reflect(now)
            except Exception:  # noqa: BLE001
                logger.warning('慢循环复盘失败', exc_info=True)
        # 自学习：按间隔跑回放评测 / 阈值与技能影子提案（只生成 shadow，不自动生效）
        try:
            result['learning'] = self.learning.maybe_run(now)
        except Exception:  # noqa: BLE001
            logger.warning('慢循环自学习失败', exc_info=True)
        # 空闲自主审议：无信号时继续思考、提出候选目标/只读假设，并验证开放假设
        try:
            result['autonomy'] = self.autonomy.maybe_run(now)
        except Exception:  # noqa: BLE001
            logger.warning('空闲自主审议失败', exc_info=True)
        return result

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def status(self) -> Dict[str, Any]:
        stats = self.store.stats(now=self._clock())
        return {
            'running': bool(self.loop_running),
            'paused': self.paused,
            'enabled': bool(self._get('enabled')),
            'bus_size': self.bus.qsize(),
            'bus_dropped': self.bus.dropped,
            **stats,
        }

    def public_settings(self) -> Dict[str, Any]:
        return {
            'thresholds': self._get('thresholds'),
            'weights': self._get('weights'),
            'max_deliberations_per_hour': self._get('max_deliberations_per_hour'),
            'reflection_interval_seconds': self._get('reflection_interval_seconds'),
            'device_probe_interval_seconds': self._get('device_probe_interval_seconds'),
            'llm_deliberation': self._get('llm_deliberation'),
            'llm_reflection': self._get('llm_reflection'),
            'feedback_bias': self._get('feedback_bias'),
            'risk_overrides': self._get('risk_overrides'),
            'tts_voice': self._get('tts_voice'),
            'speech_max_chars': self._get('speech_max_chars'),
            'speech_timeout_seconds': self._get('speech_timeout_seconds'),
            'speech_loud_level': self._get('speech_loud_level'),
            'learning_interval_seconds': self._get('learning_interval_seconds'),
            'counter_evidence_window_seconds': self._get('counter_evidence_window_seconds'),
            'live_max_turns': self._get('live_max_turns'),
            'live_max_seconds': self._get('live_max_seconds'),
            'goals': self._get('goals'),
            'dual_control_actions': self._get('dual_control_actions'),
            'quiet_hours': self._get('quiet_hours'),
            'on_call_schedule': self._get('on_call_schedule'),
            'on_site_roster': self._get('on_site_roster'),
            'daily_report_enabled': self._get('daily_report_enabled'),
            'daily_report_hour': self._get('daily_report_hour'),
            'health_interval_seconds': self._get('health_interval_seconds'),
            'log_error_threshold': self._get('log_error_threshold'),
            'llm_skill_induction': self._get('llm_skill_induction'),
            'qt_events_enabled': self._get('qt_events_enabled'),
            'live_audio_retention_days': self._get('live_audio_retention_days'),
            'on_call_now': self.current_on_call().get('name', ''),
            'autonomy_enabled': self._get('autonomy_enabled'),
            'autonomy_interval_seconds': self._get('autonomy_interval_seconds'),
            'autonomy_llm': self._get('autonomy_llm'),
            'autonomy_max_goals': self._get('autonomy_max_goals'),
            'autonomy_max_hypotheses': self._get('autonomy_max_hypotheses'),
            'autonomy_plan_horizon_days': self._get('autonomy_plan_horizon_days'),
        }

    def voice_status(self) -> Dict[str, Any]:
        try:
            return SpeechService(self.assistant_store).describe_backends()
        except Exception:  # noqa: BLE001
            return {'error': 'unavailable'}

    def snapshot(self) -> Dict[str, Any]:
        return {
            'runtime': self.status(),
            'settings': self.public_settings(),
            'journal': self.store.list_journal(limit=30),
            'memories': self.store.list_memories(limit=20),
            'reflections': self.store.list_reflections(limit=5),
            'events': self.store.list_events(limit=20),
            'voice': self.voice_status(),
            'voice_policy': (
                '无预设话术：发言文本由模型按当下情境现场生成（或管理员直接给出），'
                'TTS 现场合成；L2 播报须取设备租约、快照音量/静音，播完自动恢复并记入动作账本。'
                'L3（现场警示喊话、现场多轮对话）默认普通用户不可执行：需管理员授权持久启用管理员权限，'
                '且仅限管理员在页面直接发起、命中的常设规则自动触发或逐条人工批准；自动处置前先做反证检查，命中则阻止动作并降级通知管理员。'
                '需要回执的通知超时未确认会逐级升级；现场对话遇授权人员声明、求助/紧急情况、超时或达轮次上限立即结束并交回管理员。'
            ),
            'actions': self.store.list_actions(limit=20),
            'leases': self.store.list_active_leases(now=self._clock()),
            'rules': self.store.list_rules(limit=50),
            'privileges': self.actions.privilege_status(),
            'learning': self.learning.snapshot(),
            'notifications': self.store.list_notifications(limit=20),
            'live_sessions': self.store.list_live_sessions(limit=10),
            'catalog': ACTION_CATALOG,
            'risk_levels': RISK_LEVELS,
            'metrics': self.metrics(),
            'health': self.health_snapshot(),
            'rule_audits': self.store.list_rule_audits(limit=30),
            'autonomy': self.autonomy.snapshot(),
        }
