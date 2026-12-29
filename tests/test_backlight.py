# -*- coding: utf-8 -*-
"""背光探测与调暗/恢复控制器单元测试（临时目录模拟 /sys/class/backlight，绝不碰真硬件）。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from biometrics.backlight import BacklightController, probe_backlight


def _mk_dev(root: Path, name: str, max_b: int = 255, cur: int = 180, with_power: bool = True) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / 'max_brightness').write_text(str(max_b), encoding='ascii')
    (d / 'brightness').write_text(str(cur), encoding='ascii')
    (d / 'actual_brightness').write_text(str(cur), encoding='ascii')
    if with_power:
        (d / 'bl_power').write_text('0', encoding='ascii')
    return d


def test_probe_backlight_no_nodes_returns_unsupported(tmp_path):
    info = probe_backlight(str(tmp_path))
    assert info['supported'] is False
    assert info['controllable'] is False
    assert info['ok'] is False
    assert info['reason'] == 'no_backlight_device'


def test_probe_backlight_readonly_no_side_effect(tmp_path):
    d = _mk_dev(tmp_path, 'backlight0', 255, 160)
    before = (d / 'brightness').read_text()
    info = probe_backlight(str(tmp_path))
    assert info['supported'] is True
    assert info['current_percent'] == pytest.approx(63, abs=1)
    assert info['max_brightness'] == 255
    assert (d / 'brightness').read_text() == before  # 探测绝不改变原文件内容


def test_dim_and_restore_restores_original_brightness_and_power(tmp_path):
    d = _mk_dev(tmp_path, 'rpi_backlight', 100, 65)  # 用户原本把亮度调在 65
    bc = BacklightController(config_manager=None, sysfs_root=str(tmp_path))

    assert bc.dim_for_standby('light') is True
    # 默认浅待机目标 20，且原始 65 > 20 → 调到 20
    assert int((d / 'brightness').read_text()) == 20
    assert bc.status()['dimmed'] is True

    # 重复调用幂等，不会把已调暗的 20 当成原始亮度覆盖保存
    assert bc.dim_for_standby('light') is True
    assert bc.dim_for_standby('light') is True

    # 从 light 升入 standby 深待机 → 背光关闭（brightness=0, bl_power=4）
    assert bc.dim_for_standby('standby') is True
    assert int((d / 'brightness').read_text()) == 0
    assert int((d / 'bl_power').read_text()) == 4

    # 唤醒恢复：精确恢复原亮度 65（不是 100），bl_power 恢复 0
    assert bc.restore() is True
    assert int((d / 'brightness').read_text()) == 65
    assert int((d / 'bl_power').read_text()) == 0
    assert bc.status()['dimmed'] is False
    # 再次 restore 幂等
    assert bc.restore() is True
    assert int((d / 'brightness').read_text()) == 65


def test_light_target_above_original_never_brightens_user_screen(tmp_path):
    d = _mk_dev(tmp_path, 'rpi_backlight', 100, 10)
    bc = BacklightController(config_manager=None, sysfs_root=str(tmp_path))
    bc.dim_for_standby('light')
    # 用户原来只有 10，浅待机目标 20 不能反把屏幕调亮成 20
    assert int((d / 'brightness').read_text()) <= 10
    bc.restore()
    assert int((d / 'brightness').read_text()) == 10


def test_missing_sysfs_and_unwritable_permission_degrade_gracefully(tmp_path, monkeypatch):
    bc = BacklightController(sysfs_root=str(tmp_path / 'missing'))
    assert bc.dim_for_standby('light') is False
    assert bc.dim_for_standby('standby') is False
    assert bc.restore() is True

    # 模拟有背光节点但 brightness / bl_power 均不可写（os.access 返回 False）→ supported=True 但 controllable=False，不抛异常
    d = _mk_dev(tmp_path / 'sysfs', 'backlight0', 255, 200)
    real_access = os.access

    def fake_access(path, mode):
        if mode == os.W_OK and ('brightness' in str(path) or 'bl_power' in str(path)):
            return False
        return real_access(path, mode)

    monkeypatch.setattr(os, 'access', fake_access)
    info = probe_backlight(str(tmp_path / 'sysfs'))
    assert info['supported'] is True and info['controllable'] is False
    assert info['reason'] == 'permission_denied'
    bc2 = BacklightController(sysfs_root=str(tmp_path / 'sysfs'))
    assert bc2.dim_for_standby('light') is False
    assert int((d / 'brightness').read_text()) == 200


def test_backlight_disabled_in_config_is_noop(tmp_path):
    d = _mk_dev(tmp_path, 'rpi_backlight', 100, 50)

    class FakeCfg:
        def get(self, sec, key, default=None):
            return '0' if key == 'backlight_enabled' else default

    bc = BacklightController(config_manager=FakeCfg(), sysfs_root=str(tmp_path))
    assert bc.dim_for_standby('standby') is False
    assert int((d / 'brightness').read_text()) == 50
