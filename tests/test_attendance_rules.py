"""考勤规则测试：固定/弹性/混合、上下班窗、跨天、秒级早退与状态定性。"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

from sideUI.terminal.attendance import AttendanceService, ShiftRule, assess
from sideUI.terminal.config import TerminalConfig


def make_service(tmp_path: Path, **overrides) -> AttendanceService:
    config = TerminalConfig(tmp_path / 'config.ini')
    defaults = {
        'purpose': 'attendance',
        'attendance_shift': 'fixed',
        'attendance_in_open': '07:00',
        'attendance_in_deadline': '09:00',
        'attendance_in_close': '12:00',
        'attendance_out_open': '18:00',
        'attendance_out_close': '23:59',
        'attendance_required_hours': '0.0',
        'attendance_grace_minutes': '10',
        'attendance_early_grace_minutes': '0',
        'attendance_day_cutoff': '05:00',
        'attendance_precision': 'second',
        'attendance_late_check': '1',
        'attendance_unlock': '0',
    }
    defaults.update(overrides)
    for key, value in defaults.items():
        config.set('Terminal', key, value)
    return AttendanceService(config, tmp_path / 'attendance.db')


def ts(hour: int, minute: int = 0, second: int = 0, day: int = 3) -> float:
    return datetime(2026, 12, day, hour, minute, second).timestamp()


def _subdir(parent: Path, name: str) -> Path:
    path = parent / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_fixed_day_normal_and_reset(tmp_path):
    service = make_service(tmp_path)
    start = service.punch('林知远', ts(8, 50))
    assert start.kind == 'check_in'
    assert start.status_label == '在岗'

    assert service.punch('林知远', ts(10, 5)).kind == 'out'
    done = service.punch('林知远', ts(18, 5))
    assert done.kind == 'check_out'
    assert done.status_label == '正常'
    assert done.check_out == pytest.approx(ts(18, 5))

    reset = service.punch('林知远', ts(18, 40))
    assert reset.kind == 'out_reset'
    assert reset.check_out == pytest.approx(ts(18, 40))
    assert reset.status_label == '正常'
    assert reset.passes == 2  # 10:05 外出、18:40 重算；签退本身不算出入
    service.close()


def test_fixed_late_early_and_grace(tmp_path):
    late = make_service(tmp_path, attendance_grace_minutes='5')
    result = late.punch('陈可依', ts(9, 16))
    assert result.kind == 'check_in'
    assert result.late_seconds == pytest.approx(16 * 60)
    assert '迟到' in result.subtitle
    assert late.punch('陈可依', ts(18, 0)).status_label == '迟到'
    late.close()

    grace = make_service(tmp_path, attendance_grace_minutes='10')
    assert grace.punch('苏念', ts(9, 5)).late_seconds == 0
    grace.close()

    early = make_service(tmp_path)
    assert early.punch('周叙白', ts(8, 55)).kind == 'check_in'
    # 17:30 还没到下班窗，只算外出；一直没回来 -> 缺下班卡，日终判早退
    leaving = early.punch('周叙白', ts(17, 30))
    assert leaving.kind == 'out'
    assert early.state('周叙白', ts(0, 10, day=4))['status'] == 'early'
    early.close()


def test_fixed_missing_checkout_turns_early(tmp_path):
    service = make_service(tmp_path)
    service.punch('林知远', ts(8, 58))
    # 22:00 还在岗，不应过早定性
    assert service.state('林知远', ts(22, 0))['status'] == 'in_progress'
    # 下班窗关闭后仍无签退 = 早退（缺下班卡）
    final = service.state('林知远', ts(0, 10, day=4))
    assert final['status'] == 'early'
    assert '缺下班卡' in final['status_detail']
    service.close()


def test_outside_windows_are_pass_only(tmp_path):
    service = make_service(tmp_path)
    # 早于上班窗开启：不落库
    assert service.punch('林知远', ts(6, 30)).kind == 'too_early'
    assert service.state('林知远', ts(6, 30))['check_in'] == 0

    # 晚于上班窗关闭：只记出入，不算签到
    missed = service.punch('林知远', ts(12, 30))
    assert missed.kind == 'pass'
    assert missed.status_code == 'absent'
    assert service.state('林知远', ts(12, 30))['check_in'] == 0

    # 下班窗之后的凌晨刷脸：不刷新签退时间
    other = make_service(_subdir(tmp_path, 'late'))
    other.punch('周叙白', ts(8, 50))
    other.punch('周叙白', ts(18, 5))
    after = other.punch('周叙白', ts(2, 0, day=4))
    assert after.kind == 'pass'
    assert after.check_out == pytest.approx(ts(18, 5))
    assert after.passes == 1
    other.close()
    service.close()


def test_flexible_requires_full_hours_to_the_second(tmp_path):
    service = make_service(
        tmp_path, attendance_shift='flexible', attendance_required_hours='10.0',
        attendance_out_open='07:00', attendance_late_check='0')

    service.punch('周叙白', ts(7, 30))
    one_second_short = service.punch('周叙白', ts(17, 29, 59))
    assert one_second_short.kind == 'check_out'
    assert one_second_short.status_label == '早退'
    assert one_second_short.early_seconds == pytest.approx(1)

    service.close()

    exact = make_service(_subdir(tmp_path, 'exact'), attendance_shift='flexible',
                         attendance_required_hours='10.0',
                         attendance_out_open='07:00', attendance_late_check='0')
    exact.punch('陈可依', ts(7, 30))
    done = exact.punch('陈可依', ts(17, 30))
    assert done.status_label == '正常'
    assert done.worked == pytest.approx(10 * 3600)
    exact.close()


def test_hybrid_fixed_open_plus_required_hours(tmp_path):
    service = make_service(tmp_path, attendance_shift='hybrid',
                           attendance_required_hours='10.0')
    service.punch('林知远', ts(9, 0))
    # 18:00 可签退，但 9:00 签到要满 10 小时 -> 19:00 才是正常下班
    assert service.punch('林知远', ts(18, 30)).status_label == '早退'
    service.close()

    normal = make_service(_subdir(tmp_path, 'normal'), attendance_shift='hybrid',
                          attendance_required_hours='8.0')
    normal.punch('林知远', ts(9, 0))
    assert normal.punch('林知远', ts(18, 1)).status_label == '正常'
    normal.close()


def test_assess_absent_and_missing_checkin():
    rule = ShiftRule()
    day = date(2026, 12, 3)
    assert assess(rule, day, 0, 0, ts(13, 0)).code == 'absent'
    only_out = assess(rule, day, 0, ts(18, 5), ts(19, 0))
    assert only_out.code == 'absent'
    assert '缺上班卡' in only_out.detail
    assert assess(rule, day, 0, 0, ts(8, 0)).code == 'pending'


def test_unlock_flag_and_rows(tmp_path):
    service = make_service(tmp_path, attendance_unlock='1')
    result = service.punch('苏念', ts(8, 58))
    assert result.unlock is True
    rows = service.today_rows(ts(9, 0))
    assert rows and rows[0]['subject'] == '苏念'
    assert rows[0]['status_label'] == '在岗'
    service.close()
