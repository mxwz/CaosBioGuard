"""考勤规则测试：固定班次、弹性班次、外出与下班时间重算。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from sideUI.terminal.attendance import AttendanceService
from sideUI.terminal.config import TerminalConfig


def make_service(tmp_path: Path, **overrides) -> AttendanceService:
    config = TerminalConfig(tmp_path / 'config.ini')
    defaults = {
        'purpose': 'attendance',
        'attendance_shift': 'fixed',
        'attendance_start': '09:00',
        'attendance_end': '18:00',
        'attendance_flex_hours': '9.0',
        'attendance_grace_minutes': '10',
        'attendance_early_minutes': '120',
        'attendance_unlock': '0',
    }
    defaults.update(overrides)
    for key, value in defaults.items():
        config.set('Terminal', key, value)
    return AttendanceService(config, tmp_path / 'attendance.db')


def ts(hour: int, minute: int = 0, day: int = 3) -> float:
    return datetime(2026, 12, day, hour, minute, 0).timestamp()


def test_fixed_shift_full_day(tmp_path):
    service = make_service(tmp_path)
    assert service.punch('林知远', ts(8, 50)).kind == 'check_in'
    assert service.punch('林知远', ts(10, 5)).kind == 'out'
    third = service.punch('林知远', ts(18, 5))
    assert third.kind == 'check_out'
    assert third.check_out == pytest.approx(ts(18, 5))
    reset = service.punch('林知远', ts(18, 40))
    assert reset.kind == 'out_reset'
    assert reset.check_out == pytest.approx(ts(18, 40))
    assert reset.outs == 2  # 10:05 外出一次，18:40 重置下班时间也算一次外出
    service.close()


def test_fixed_shift_late_and_early(tmp_path):
    service = make_service(tmp_path)
    early = service.punch('陈可依', ts(6, 0))
    assert early.kind == 'too_early'
    assert service.state('陈可依', ts(6, 0))['check_in'] == 0
    late = service.punch('陈可依', ts(9, 30))
    assert late.kind == 'check_in'
    assert late.late_minutes == 20
    service.close()


def test_flexible_shift(tmp_path):
    service = make_service(tmp_path, attendance_shift='flexible')
    first = service.punch('周叙白', ts(9, 13))
    assert first.kind == 'check_in'
    assert first.late_minutes == 0
    assert service.punch('周叙白', ts(17, 0)).kind == 'out'
    done = service.punch('周叙白', ts(18, 20))
    assert done.kind == 'check_out'
    reset = service.punch('周叙白', ts(19, 0))
    assert reset.kind == 'out_reset'
    assert reset.check_out == pytest.approx(ts(19, 0))
    service.close()


def test_unlock_flag_and_rows(tmp_path):
    service = make_service(tmp_path, attendance_unlock='1')
    result = service.punch('苏念', ts(8, 58))
    assert result.unlock is True
    rows = service.today_rows(ts(9, 0))
    assert rows and rows[0]['subject'] == '苏念'
    service.close()
