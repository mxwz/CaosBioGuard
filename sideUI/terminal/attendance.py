"""考勤判定引擎与本地考勤库。

设计目标
--------
现实里的班次远不止「朝九晚六」，所以这里不写死两套算法，而是把班次拆成
四个可以自由组合的要素：

1. **上班窗** ``[in_open, in_close]``：只有落在这个区间里的刷脸才算签到。
   早于 ``in_open`` 提示「未到打卡时间」（不落考勤）；晚于 ``in_close``
   只记一次出入，不算签到（当天可能因此判旷工）。
2. **最晚签到** ``in_deadline``：超过它按迟到计；``judge_late`` 关闭时
   不判迟到（弹性班常用）。
3. **下班窗** ``[out_open, out_close]``：区间内刷脸才算签退；早于
   ``out_open`` 算外出，晚于 ``out_close`` 只算出入（例如「下班卡最晚
   到 23:00」，次日凌晨刷脸就不算签退）。
4. **应满足时长** ``required_hours``：0 表示只看打卡时点（固定班）；
   大于 0 时，实际应签退时间取 ``max(out_open, 签到 + 时长)``，差一秒
   都算早退（``precision=second`` 时按秒比较）。

模式只是三组常用默认值：

- ``fixed``：固定上下班，``required_hours=0``，判迟到/早退；
- ``flexible``：弹性工时，``required_hours>0``，默认不判迟到，只看是否
  上够时长；
- ``hybrid``：固定下班点 + 可选时长，两者取晚，覆盖「到点打卡就行，
  不管待了多久」和「必须待满且过了下班点」两种混合制度。

跨天
----
``day_cutoff`` 决定一个刷脸归属哪个工作日：早于该时刻的凌晨打卡算前一天，
因此「02:00 刷脸」不会变成新一天的签到。下班窗允许跨零点（``out_close``
不晚于 ``out_open`` 时自动顺延到次日）。

状态
----
``pending`` 待打卡 / ``in_progress`` 在岗 / ``normal`` 正常 / ``late`` 迟到 /
``early`` 早退 / ``late_early`` 迟到+早退 / ``absent`` 旷工。

- 早退：有签到、签退早于应签退时间；或到下班窗关闭仍只有签到（缺下班卡）。
- 旷工：过了上班窗仍没有有效签到（全天无卡、只有下班卡、或签到时间落在
  上班窗之外）。
- 迟到/早退都在宽限内时按正常处理；宽限只影响定性，原始秒数仍然入库。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sideUI.kiosk.data import DD_DIR


def _parse_hms(text: str, fallback: dtime) -> dtime:
    """解析 ``HH:MM`` 或 ``HH:MM:SS``。"""
    try:
        parts = [int(p) for p in str(text).strip().split(':')]
        hour = max(0, min(23, parts[0]))
        minute = max(0, min(59, parts[1] if len(parts) > 1 else 0))
        second = max(0, min(59, parts[2] if len(parts) > 2 else 0))
        return dtime(hour, minute, second)
    except Exception:
        return fallback


def _clock(ts: Optional[float], seconds: bool = False) -> str:
    if not ts:
        return '—'
    return datetime.fromtimestamp(ts).strftime('%H:%M:%S' if seconds else '%H:%M')


def _fmt_duration(seconds: float) -> str:
    if not seconds or seconds <= 0:
        return '—'
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if secs:
        return f'{hours}h{minutes:02d}m{secs:02d}s'
    return f'{hours}h{minutes:02d}m'


def _fmt_delta(seconds: float, precise: bool) -> str:
    total = abs(int(round(seconds)))
    if total <= 0:
        return '0 秒'
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f'{hours} 小时 {minutes} 分'
    if precise and secs:
        return f'{minutes} 分 {secs:02d} 秒'
    if minutes:
        return f'{minutes} 分钟'
    return f'{secs} 秒'


@dataclass
class ShiftRule:
    """班次规则，全部来自 ``[Terminal]`` 配置。"""

    shift: str = 'fixed'              # fixed | flexible | hybrid
    in_open: str = '07:00'
    in_deadline: str = '09:00'
    in_close: str = '12:00'
    out_open: str = '18:00'
    out_close: str = '23:59'
    required_hours: float = 0.0
    grace_minutes: int = 10
    early_grace_minutes: int = 0
    day_cutoff: str = '05:00'
    precision: str = 'second'         # second | minute
    judge_late: bool = True
    unlock: bool = False

    @classmethod
    def from_config(cls, config) -> 'ShiftRule':
        def get(key, default=''):
            return config.get('Terminal', key, default)

        shift = str(get('attendance_shift', 'fixed')).strip().lower()
        if shift not in ('fixed', 'flexible', 'hybrid'):
            shift = 'fixed'

        # 兼容 0.4.0 的旧键：start/end/early_minutes/flex_hours。
        legacy_start = str(get('attendance_start', '09:00') or '09:00')
        legacy_end = str(get('attendance_end', '18:00') or '18:00')
        legacy_flex = config.get_float('Terminal', 'attendance_flex_hours', 9.0)
        legacy_early = config.get_int('Terminal', 'attendance_early_minutes', 120)

        in_deadline = str(get('attendance_in_deadline', legacy_start) or legacy_start)
        start_time = _parse_hms(in_deadline, dtime(9, 0))
        open_dt = datetime.combine(date.today(), start_time) - timedelta(minutes=legacy_early)
        in_open_default = open_dt.strftime('%H:%M')
        close_dt = datetime.combine(date.today(), start_time) + timedelta(hours=3)
        in_close_default = close_dt.strftime('%H:%M')

        out_open = str(get('attendance_out_open', legacy_end) or legacy_end)
        end_time = _parse_hms(out_open, dtime(18, 0))
        out_close_default = (datetime.combine(date.today(), end_time)
                             + timedelta(hours=6)).strftime('%H:%M')
        required = config.get_float(
            'Terminal', 'attendance_required_hours',
            legacy_flex if shift == 'flexible' else 0.0)

        precision = str(get('attendance_precision', 'second')).strip().lower()
        judge_late = config.get_bool('Terminal', 'attendance_late_check', shift != 'flexible')

        return cls(
            shift=shift,
            in_open=str(get('attendance_in_open', in_open_default) or in_open_default),
            in_deadline=in_deadline,
            in_close=str(get('attendance_in_close', in_close_default) or in_close_default),
            out_open=out_open,
            out_close=str(get('attendance_out_close', out_close_default) or out_close_default),
            required_hours=max(0.0, required),
            grace_minutes=max(0, config.get_int('Terminal', 'attendance_grace_minutes', 10)),
            early_grace_minutes=max(
                0, config.get_int('Terminal', 'attendance_early_grace_minutes', 0)),
            day_cutoff=str(get('attendance_day_cutoff', '05:00') or '05:00'),
            precision='minute' if precision == 'minute' else 'second',
            judge_late=judge_late,
            unlock=config.get_bool('Terminal', 'attendance_unlock', False),
        )

    # -- 时间换算 ------------------------------------------------------
    @property
    def precise(self) -> bool:
        return self.precision == 'second'

    def _at(self, day: date, text: str, fallback: dtime) -> float:
        return datetime.combine(day, _parse_hms(text, fallback)).timestamp()

    def in_open_ts(self, day: date) -> float:
        return self._at(day, self.in_open, dtime(7, 0))

    def in_deadline_ts(self, day: date) -> float:
        return self._at(day, self.in_deadline, dtime(9, 0))

    def in_close_ts(self, day: date) -> float:
        return self._at(day, self.in_close, dtime(12, 0))

    def out_open_ts(self, day: date) -> float:
        return self._at(day, self.out_open, dtime(18, 0))

    def out_close_ts(self, day: date) -> float:
        close = self._at(day, self.out_close, dtime(23, 59))
        if close <= self.out_open_ts(day):
            close += 86400.0
        return close

    def workday(self, ts: float) -> date:
        """按 ``day_cutoff`` 把凌晨打卡归到前一个工作日。"""
        moment = datetime.fromtimestamp(ts)
        cutoff = _parse_hms(self.day_cutoff, dtime(5, 0))
        if moment.time() < cutoff:
            return moment.date() - timedelta(days=1)
        return moment.date()

    def target_ts(self, day: date, check_in: float) -> float:
        """应签退时刻：下班窗开启与「签到 + 应满足时长」取晚。"""
        target = self.out_open_ts(day)
        if self.required_hours > 0:
            target = max(target, check_in + self.required_hours * 3600.0)
        return target

    # -- 展示 ----------------------------------------------------------
    @property
    def shift_label(self) -> str:
        return {'fixed': '固定班次', 'flexible': '弹性班次',
                'hybrid': '混合班次'}.get(self.shift, '固定班次')

    def summary(self) -> str:
        if self.shift == 'flexible':
            return (f'弹性 · 签到后满 {self.required_hours:g} 小时，'
                    f'{self.out_open} 后可签退')
        if self.shift == 'hybrid':
            return (f'混合 · {self.out_open} 后可签退，'
                    f'且需满 {self.required_hours:g} 小时')
        return f'固定 · {self.in_deadline} 前签到，{self.out_open} 后签退'


@dataclass
class DayStatus:
    code: str
    label: str
    detail: str = ''
    late_seconds: float = 0.0
    early_seconds: float = 0.0
    tone: str = 'info'


def assess(rule: ShiftRule, day: date, check_in: float, check_out: float,
           now: float, passes: int = 0) -> DayStatus:
    """根据当天两张卡与当前时刻给出定性结论（可随刷新实时变化）。"""
    in_open = rule.in_open_ts(day)
    in_close = rule.in_close_ts(day)
    deadline = rule.in_deadline_ts(day)
    out_open = rule.out_open_ts(day)
    out_close = rule.out_close_ts(day)
    precise = rule.precise

    if not check_in and not check_out:
        if now < in_close:
            return DayStatus('pending', '待打卡', f'{rule.in_open} 起可签到')
        return DayStatus('absent', '旷工', '全天无有效上班卡', tone='warn')

    if not check_in:
        return DayStatus('absent', '旷工', '只有下班卡，缺上班卡', tone='warn')

    target = rule.target_ts(day, check_in)

    late_raw = max(0.0, check_in - deadline) if rule.judge_late else 0.0
    late = late_raw if late_raw > rule.grace_minutes * 60 else 0.0

    if not check_out:
        if now < out_close:
            detail = f'已签到 {_clock(check_in, precise)} · 待签退'
            if late:
                detail += f' · 迟到 {_fmt_delta(late, precise)}'
            return DayStatus('in_progress', '在岗', detail, late_seconds=late)
        return DayStatus('early', '早退',
                         f'缺下班卡 · 应 {_clock(target, precise)} 后签退',
                         late_seconds=late, early_seconds=max(0.0, target - out_close),
                         tone='warn')

    early_raw = max(0.0, target - check_out)
    early = early_raw if early_raw > rule.early_grace_minutes * 60 else 0.0

    if late and early:
        return DayStatus('late_early', '迟到+早退',
                         f'迟到 {_fmt_delta(late, precise)}，早退 {_fmt_delta(early, precise)}',
                         late, early, 'warn')
    if late:
        return DayStatus('late', '迟到',
                         f'晚于 {_clock(deadline, precise)} 签到 {_fmt_delta(late, precise)}',
                         late, 0.0, 'warn')
    if early:
        return DayStatus('early', '早退',
                         f'早于应签退 {_clock(target, precise)} 离开 {_fmt_delta(early, precise)}',
                         0.0, early, 'warn')
    return DayStatus('normal', '正常',
                     f'工时 {_fmt_duration(check_out - check_in)}', 0.0, 0.0, 'ok')


@dataclass
class PunchResult:
    """一次刷脸对应的考勤结论，供识别界面直接展示。"""

    kind: str                  # check_in | check_out | out | out_reset | pass | too_early
    subject: str
    ts: float
    title: str = ''
    subtitle: str = ''
    tone: str = 'ok'           # ok | info | warn | idle
    check_in: float = 0.0
    check_out: float = 0.0
    worked: float = 0.0
    late_seconds: float = 0.0
    early_seconds: float = 0.0
    outs: int = 0
    passes: int = 0
    status_code: str = ''
    status_label: str = ''
    status_detail: str = ''
    unlock: bool = False

    @property
    def late_minutes(self) -> int:
        """兼容旧界面：迟到分钟数（不足一分钟按一分钟）。"""
        if self.late_seconds <= 0:
            return 0
        return int(self.late_seconds // 60) + (1 if self.late_seconds % 60 else 0)

    @property
    def state(self) -> str:
        return {
            'check_in': 'in',
            'check_out': 'out',
            'out': 'away',
            'pass': 'away',
            'out_reset': 'reset',
            'too_early': 'away',
        }.get(self.kind, 'away')

    @property
    def caption(self) -> str:
        return {
            'check_in': '签到',
            'check_out': '签退',
            'out': '外出',
            'pass': '出入',
            'out_reset': '更新',
            'too_early': '未开始',
        }.get(self.kind, '')

    def columns(self) -> tuple:
        """竖屏面板三列：上班 / 下班 / 工时。"""
        precise = '%H:%M:%S' if (self.ts % 60) else '%H:%M'
        return (
            ('上班', _clock(self.check_in, precise == '%H:%M:%S')),
            ('下班', _clock(self.check_out, precise == '%H:%M:%S')),
            ('工时', _fmt_duration(self.worked)),
        )


class AttendanceService:
    """考勤判定 + 本地落库（独立 SQLite，避免和门禁事件表互相影响）。"""

    def __init__(self, config, db_path: Optional[Path] = None) -> None:
        self.config = config
        self.rule = ShiftRule.from_config(config)
        self.path = Path(db_path or (DD_DIR / 'attendance.db'))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute('PRAGMA journal_mode=WAL')
        self._conn.execute('''
            CREATE TABLE IF NOT EXISTS attendance_days (
                day TEXT NOT NULL,
                subject TEXT NOT NULL,
                mode TEXT DEFAULT 'fixed',
                check_in REAL DEFAULT 0,
                check_out REAL DEFAULT 0,
                outs INTEGER DEFAULT 0,
                late_minutes INTEGER DEFAULT 0,
                late_seconds REAL DEFAULT 0,
                early_seconds REAL DEFAULT 0,
                passes INTEGER DEFAULT 0,
                status TEXT DEFAULT '',
                status_label TEXT DEFAULT '',
                status_detail TEXT DEFAULT '',
                updated REAL DEFAULT 0,
                PRIMARY KEY(day, subject)
            )''')
        self._conn.execute('''
            CREATE TABLE IF NOT EXISTS attendance_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                day TEXT NOT NULL,
                subject TEXT NOT NULL,
                kind TEXT NOT NULL,
                detail TEXT DEFAULT ''
            )''')
        self._conn.execute('CREATE INDEX IF NOT EXISTS idx_att_ts ON attendance_logs(ts DESC)')
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """0.4.0 的库只有六列，补齐新字段，保留历史数据。"""
        columns = {row['name'] for row in
                   self._conn.execute('PRAGMA table_info(attendance_days)')}
        additions = {
            'late_seconds': 'REAL DEFAULT 0',
            'early_seconds': 'REAL DEFAULT 0',
            'passes': 'INTEGER DEFAULT 0',
            'status': "TEXT DEFAULT ''",
            'status_label': "TEXT DEFAULT ''",
            'status_detail': "TEXT DEFAULT ''",
        }
        for name, decl in additions.items():
            if name not in columns:
                self._conn.execute(
                    f'ALTER TABLE attendance_days ADD COLUMN {name} {decl}')

    # ------------------------------------------------------------------
    def reload(self, config=None) -> ShiftRule:
        if config is not None:
            self.config = config
        self.rule = ShiftRule.from_config(self.config)
        return self.rule

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    def _row(self, day: date, subject: str) -> Optional[Dict]:
        with self._lock:
            row = self._conn.execute(
                'SELECT * FROM attendance_days WHERE day=? AND subject=?',
                (day.isoformat(), subject)).fetchone()
        return dict(row) if row else None

    def state(self, subject: str, now: Optional[float] = None) -> Dict:
        ts = float(now or time.time())
        day = self.rule.workday(ts)
        row = self._row(day, subject)
        if row is None:
            return {'day': day.isoformat(), 'subject': subject, 'mode': self.rule.shift,
                    'check_in': 0.0, 'check_out': 0.0, 'outs': 0, 'passes': 0,
                    'late_minutes': 0, 'late_seconds': 0.0, 'early_seconds': 0.0,
                    'status': 'pending', 'status_label': '待打卡',
                    'status_detail': '', 'updated': 0.0}
        return self._decorate(row, ts)

    def _decorate(self, row: Dict, now: float) -> Dict:
        day = date.fromisoformat(str(row['day']))
        verdict = assess(self.rule, day, float(row.get('check_in') or 0.0),
                         float(row.get('check_out') or 0.0), now,
                         int(row.get('passes') or 0))
        row = dict(row)
        row.update({
            'status': verdict.code,
            'status_label': verdict.label,
            'status_detail': verdict.detail,
            'late_seconds': verdict.late_seconds,
            'early_seconds': verdict.early_seconds,
            'late_minutes': int(verdict.late_seconds // 60),
        })
        return row

    def today_rows(self, now: Optional[float] = None, limit: int = 200) -> List[Dict]:
        ts = float(now or time.time())
        day = self.rule.workday(ts)
        with self._lock:
            rows = self._conn.execute(
                'SELECT * FROM attendance_days WHERE day=? ORDER BY updated DESC LIMIT ?',
                (day.isoformat(), int(limit))).fetchall()
        return [self._decorate(dict(r), ts) for r in rows]

    def day_rows(self, day: date, now: Optional[float] = None,
                 limit: int = 500) -> List[Dict]:
        ts = float(now or time.time())
        with self._lock:
            rows = self._conn.execute(
                'SELECT * FROM attendance_days WHERE day=? ORDER BY updated DESC LIMIT ?',
                (day.isoformat(), int(limit))).fetchall()
        return [self._decorate(dict(r), ts) for r in rows]

    def recent_logs(self, limit: int = 40) -> List[Dict]:
        with self._lock:
            rows = self._conn.execute(
                'SELECT * FROM attendance_logs ORDER BY ts DESC LIMIT ?',
                (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    def punch(self, subject: str, now: Optional[float] = None) -> PunchResult:
        ts = float(now or time.time())
        subject = subject or '未识别人员'
        day = self.rule.workday(ts)
        st = self._row(day, subject) or {}
        check_in = float(st.get('check_in') or 0.0)
        check_out = float(st.get('check_out') or 0.0)
        outs = int(st.get('outs') or 0)
        passes = int(st.get('passes') or 0)
        kind = 'pass'

        in_open = self.rule.in_open_ts(day)
        in_close = self.rule.in_close_ts(day)
        out_open = self.rule.out_open_ts(day)
        out_close = self.rule.out_close_ts(day)
        precise = self.rule.precise

        def clock(value: float) -> str:
            return _clock(value, precise)

        if not check_in:
            if ts < in_open:
                return PunchResult(
                    kind='too_early', subject=subject, ts=ts,
                    title='未到打卡时间',
                    subtitle=f'上班签到 {clock(in_open)} 开始，请稍后再试',
                    tone='idle')
            if ts <= in_close:
                check_in = ts
                kind = 'check_in'
            else:
                passes += 1
                kind = 'pass'
                result = PunchResult(
                    kind=kind, subject=subject, ts=ts,
                    check_in=0.0, check_out=0.0, passes=passes,
                    unlock=bool(self.rule.unlock))
                result.title = '不在打卡时段'
                result.subtitle = (f'{clock(ts)} 已过签到截止 {clock(in_close)}'
                                   f' · 仅记出入')
                result.tone = 'info'
                result.status_code, result.status_label = 'absent', '旷工'
                result.status_detail = '签到时间落在上班窗之外'
                self._save(day, subject, result, precise)
                return result
        elif ts < out_open:
            # 上班后、下班窗开启前的刷脸：外出。
            passes += 1
            outs += 1
            kind = 'out'
        elif ts <= out_close:
            if not check_out:
                check_out = ts
                kind = 'check_out'
            else:
                check_out = ts
                outs += 1
                passes += 1
                kind = 'out_reset'
        else:
            # 下班窗已关：只记出入，不刷新签退时间。
            passes += 1
            kind = 'pass'

        worked = max(0.0, check_out - check_in) if check_out else 0.0
        result = PunchResult(
            kind=kind, subject=subject, ts=ts,
            check_in=check_in, check_out=check_out, worked=worked,
            outs=outs, passes=passes, unlock=bool(self.rule.unlock),
        )
        verdict = assess(self.rule, day, check_in, check_out, ts, passes)
        result.status_code = verdict.code
        result.status_label = verdict.label
        result.status_detail = verdict.detail
        result.late_seconds = verdict.late_seconds
        result.early_seconds = verdict.early_seconds
        result.title, result.subtitle, result.tone = self._describe(result, clock, precise)
        self._save(day, subject, result, precise)
        return result

    def _save(self, day: date, subject: str, result: PunchResult, precise: bool) -> None:
        day_text = day.isoformat()
        with self._lock:
            self._conn.execute(
                'INSERT INTO attendance_days(day,subject,mode,check_in,check_out,outs,'
                'late_minutes,late_seconds,early_seconds,passes,status,status_label,'
                'status_detail,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(day,subject) DO UPDATE SET mode=excluded.mode,'
                'check_in=excluded.check_in,check_out=excluded.check_out,'
                'outs=excluded.outs,late_minutes=excluded.late_minutes,'
                'late_seconds=excluded.late_seconds,early_seconds=excluded.early_seconds,'
                'passes=excluded.passes,status=excluded.status,'
                'status_label=excluded.status_label,status_detail=excluded.status_detail,'
                'updated=excluded.updated',
                (day_text, subject, self.rule.shift, result.check_in, result.check_out,
                 result.outs, int(result.late_seconds // 60), result.late_seconds,
                 result.early_seconds, result.passes, result.status_code,
                 result.status_label, result.status_detail, result.ts))
            self._conn.execute(
                'INSERT INTO attendance_logs(ts,day,subject,kind,detail) VALUES(?,?,?,?,?)',
                (result.ts, day_text, subject, result.kind,
                 f'{result.status_label} · {result.subtitle}'))
            self._conn.commit()

    # ------------------------------------------------------------------
    def _describe(self, result: PunchResult, clock, precise: bool) -> Tuple[str, str, str]:
        when = clock(result.ts)
        status = result.status_label or '—'
        if result.kind == 'check_in':
            if result.late_seconds > 0:
                return ('签到成功',
                        f'上班 {when} · 迟到 {_fmt_delta(result.late_seconds, precise)}',
                        'warn')
            return ('签到成功', f'上班 {when} · 正常', 'ok')
        if result.kind == 'check_out':
            tone = 'warn' if result.status_code in ('early', 'late_early', 'late') else 'ok'
            return ('签退成功',
                    f'下班 {when} · 工时 {_fmt_duration(result.worked)} · {status}',
                    tone)
        if result.kind == 'out_reset':
            return ('下班时间已更新',
                    f'下班 {when} · 工时重算 {_fmt_duration(result.worked)}'
                    f' · 今日第 {result.outs} 次出入',
                    'info')
        if result.kind == 'out':
            return ('外出登记',
                    f'{when} 临时外出 · 今日第 {result.outs} 次',
                    'info')
        return ('已记录出入',
                f'{when} 不在打卡时段 · 今日第 {result.passes} 次',
                'info')
