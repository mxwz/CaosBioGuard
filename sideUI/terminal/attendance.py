"""考勤规则与本地考勤库。

同一台终端可以跑「门禁」或「考勤」两种用途，切换只影响识别结果的解释与
是否驱动继电器，采集/识别/人员库完全共用。这里只负责考勤判定与落库。

判定规则
--------
固定班次（``shift=fixed``）：

- 上班窗口内（``start - early_minutes`` 起）首次刷脸 = 签到；晚于
  ``start + grace_minutes`` 记迟到；
- 签到后、下班时间前的刷脸 = 外出；
- 到下班时间后首次刷脸 = 签退；之后再刷脸会把签退时间改成当前时间，
  同时记一次外出（用于「加班到更晚」或「下班后又出门」）。

弹性班次（``shift=flexible``）：

- 当天首次刷脸 = 签到，不判迟到；
- 签到满 ``flex_hours`` 小时后刷脸 = 签退；
- 之后再刷脸会重置签退时间并记一次外出。

所有判定结果都会写入 ``attendance_logs``，当日状态写在 ``attendance_days``，
管理台按日期直接查表。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Dict, List, Optional

from sideUI.kiosk.data import DD_DIR


def _parse_hhmm(text: str, fallback: dtime) -> dtime:
    try:
        hour, minute = (int(part) for part in str(text).strip().split(':')[:2])
        return dtime(hour=max(0, min(23, hour)), minute=max(0, min(59, minute)))
    except Exception:
        return fallback


def _fmt_hm(ts: Optional[float]) -> str:
    if not ts:
        return '—'
    return datetime.fromtimestamp(ts).strftime('%H:%M')


def _fmt_duration(seconds: float) -> str:
    if not seconds or seconds <= 0:
        return '—'
    minutes = int(seconds // 60)
    return f'{minutes // 60}h{minutes % 60:02d}m'


@dataclass
class ShiftRule:
    """班次规则，全部来自 ``[Terminal]`` 配置。"""

    shift: str = 'fixed'          # fixed | flexible
    start: str = '09:00'
    end: str = '18:00'
    flex_hours: float = 9.0
    grace_minutes: int = 10
    early_minutes: int = 120
    unlock: bool = False

    @classmethod
    def from_config(cls, config) -> 'ShiftRule':
        def get(key, default):
            return config.get('Terminal', key, default)

        shift = str(get('attendance_shift', 'fixed')).strip().lower()
        return cls(
            shift=shift if shift in ('fixed', 'flexible') else 'fixed',
            start=str(get('attendance_start', '09:00')),
            end=str(get('attendance_end', '18:00')),
            flex_hours=config.get_float('Terminal', 'attendance_flex_hours', 9.0),
            grace_minutes=config.get_int('Terminal', 'attendance_grace_minutes', 10),
            early_minutes=config.get_int('Terminal', 'attendance_early_minutes', 120),
            unlock=config.get_bool('Terminal', 'attendance_unlock', False),
        )

    @property
    def start_time(self) -> dtime:
        return _parse_hhmm(self.start, dtime(9, 0))

    @property
    def end_time(self) -> dtime:
        return _parse_hhmm(self.end, dtime(18, 0))

    def start_ts(self, day: date) -> float:
        return datetime.combine(day, self.start_time).timestamp()

    def end_ts(self, day: date) -> float:
        return datetime.combine(day, self.end_time).timestamp()


@dataclass
class PunchResult:
    """一次刷脸对应的考勤结论，供识别界面直接展示。"""

    kind: str                  # check_in | check_out | out | out_reset | too_early
    subject: str
    ts: float
    title: str = ''
    subtitle: str = ''
    tone: str = 'ok'           # ok | info | warn | idle
    check_in: float = 0.0
    check_out: float = 0.0
    worked: float = 0.0
    late_minutes: int = 0
    outs: int = 0
    unlock: bool = False

    @property
    def state(self) -> str:
        return {
            'check_in': 'in',
            'check_out': 'out',
            'out': 'away',
            'out_reset': 'reset',
            'too_early': 'away',
        }.get(self.kind, 'away')

    @property
    def caption(self) -> str:
        return {
            'check_in': '签到',
            'check_out': '签退',
            'out': '外出',
            'out_reset': '更新',
            'too_early': '未开始',
        }.get(self.kind, '')

    def columns(self) -> tuple:
        """竖屏面板三列：上班 / 下班 / 工时。"""
        return (
            ('上班', _fmt_hm(self.check_in)),
            ('下班', _fmt_hm(self.check_out)),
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
        self._conn.commit()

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
    def state(self, subject: str, now: Optional[float] = None) -> Dict[str, float]:
        day = datetime.fromtimestamp(now or time.time()).date().isoformat()
        with self._lock:
            row = self._conn.execute(
                'SELECT * FROM attendance_days WHERE day=? AND subject=?',
                (day, subject)).fetchone()
        if row is None:
            return {'day': day, 'subject': subject, 'mode': self.rule.shift,
                    'check_in': 0.0, 'check_out': 0.0, 'outs': 0,
                    'late_minutes': 0, 'updated': 0.0}
        return dict(row)

    def today_rows(self, now: Optional[float] = None, limit: int = 200) -> List[Dict]:
        day = datetime.fromtimestamp(now or time.time()).date().isoformat()
        with self._lock:
            rows = self._conn.execute(
                'SELECT * FROM attendance_days WHERE day=? ORDER BY updated DESC LIMIT ?',
                (day, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def recent_logs(self, limit: int = 40) -> List[Dict]:
        with self._lock:
            rows = self._conn.execute(
                'SELECT * FROM attendance_logs ORDER BY ts DESC LIMIT ?',
                (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    def punch(self, subject: str, now: Optional[float] = None) -> PunchResult:
        ts = float(now or time.time())
        day = datetime.fromtimestamp(ts).date()
        st = self.state(subject, ts)
        check_in = float(st.get('check_in') or 0.0)
        check_out = float(st.get('check_out') or 0.0)
        outs = int(st.get('outs') or 0)
        late = int(st.get('late_minutes') or 0)
        kind = 'out'

        if not subject:
            subject = '未识别人员'

        if self.rule.shift == 'flexible':
            if not check_in:
                check_in = ts
                kind = 'check_in'
            else:
                ready_at = check_in + max(0.5, self.rule.flex_hours) * 3600.0
                if ts >= ready_at:
                    if not check_out:
                        check_out = ts
                        kind = 'check_out'
                    else:
                        check_out = ts
                        outs += 1
                        kind = 'out_reset'
                else:
                    outs += 1
                    kind = 'out'
        else:
            start_ts = self.rule.start_ts(day)
            end_ts = self.rule.end_ts(day)
            if not check_in:
                if ts < start_ts - max(0, self.rule.early_minutes) * 60:
                    return PunchResult(
                        kind='too_early', subject=subject, ts=ts,
                        title='未到打卡时间',
                        subtitle=f'上班打卡 {self.rule.start} 开始，请稍后再试',
                        tone='idle', check_in=0.0, check_out=0.0)
                check_in = ts
                late = max(0, int((ts - start_ts) // 60) - max(0, self.rule.grace_minutes))
                kind = 'check_in'
            elif ts >= end_ts:
                if not check_out:
                    check_out = ts
                    kind = 'check_out'
                else:
                    check_out = ts
                    outs += 1
                    kind = 'out_reset'
            else:
                outs += 1
                kind = 'out'

        worked = max(0.0, check_out - check_in) if check_out else 0.0
        result = PunchResult(
            kind=kind, subject=subject, ts=ts,
            check_in=check_in, check_out=check_out, worked=worked,
            late_minutes=late, outs=outs, unlock=bool(self.rule.unlock),
        )
        result.title, result.subtitle, result.tone = self._describe(result)

        with self._lock:
            self._conn.execute(
                'INSERT INTO attendance_days(day,subject,mode,check_in,check_out,outs,'
                'late_minutes,updated) VALUES(?,?,?,?,?,?,?,?) '
                'ON CONFLICT(day,subject) DO UPDATE SET mode=excluded.mode,'
                'check_in=excluded.check_in,check_out=excluded.check_out,'
                'outs=excluded.outs,late_minutes=excluded.late_minutes,'
                'updated=excluded.updated',
                (day.isoformat(), subject, self.rule.shift, check_in, check_out,
                 outs, late, ts))
            self._conn.execute(
                'INSERT INTO attendance_logs(ts,day,subject,kind,detail) VALUES(?,?,?,?,?)',
                (ts, day.isoformat(), subject, kind, result.subtitle))
            self._conn.commit()
        return result

    # ------------------------------------------------------------------
    def _describe(self, result: PunchResult) -> tuple:
        when = datetime.fromtimestamp(result.ts).strftime('%H:%M')
        if result.kind == 'check_in':
            if result.late_minutes > 0:
                return ('签到成功',
                        f'上班 {_fmt_hm(result.check_in)} · 迟到 {result.late_minutes} 分钟',
                        'warn')
            return ('签到成功', f'上班 {_fmt_hm(result.check_in)} · 正常', 'ok')
        if result.kind == 'check_out':
            return ('签退成功',
                    f'下班 {_fmt_hm(result.check_out)} · 工时 {_fmt_duration(result.worked)}',
                    'ok')
        if result.kind == 'out_reset':
            return ('下班时间已更新',
                    f'{when} · 工时按此次刷脸重算 {_fmt_duration(result.worked)}',
                    'info')
        return ('外出登记',
                f'{when} 临时外出 · 今日第 {result.outs} 次',
                'info')
