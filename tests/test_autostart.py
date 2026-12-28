"""开机自启状态与 labwc 自启块写入/删除回归测试。

重点锁定树莓派实测发现的问题：标记块存在但 launch.py 行被 # 注释时，
status() 曾误报 enabled=True，导致管理台自启开关显示已开启而重启不自启。
"""
from __future__ import annotations

from pathlib import Path

import pytest

import autostart


@pytest.fixture
def labwc_env(tmp_path, monkeypatch):
    target = tmp_path / '.config' / 'labwc' / 'autostart'
    target.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(autostart, 'detect_method', lambda: 'labwc')
    monkeypatch.setattr(autostart, 'labwc_autostart_file', lambda: target)
    # 隔离真实证书路径，保证代理行在测试环境可预期
    monkeypatch.setattr(autostart, '_https_proxy_line', lambda: '/usr/bin/python3 /x/https_proxy.py --port 8443 &')
    monkeypatch.setattr(autostart, 'python_for_launch', lambda: '/usr/bin/python3')
    monkeypatch.setattr(autostart, 'LAUNCHER', Path('/opt/caos/deploy/launch.py'))
    return target


CAR_BLOCK = (
    '\n# >>> car desktop shell autostart >>>\n'
    '# "/home/hakan/car/desktop_shell/deploy/run_pi.sh" --fullscreen &\n'
    '# <<< car desktop shell autostart <<<\n'
)


def test_labwc_status_false_when_launch_line_commented_out(labwc_env):
    """精确复现 Pi 现场：launch.py 被注释，但代理行仍在运行、标记块完整。"""
    launch = '/home/hakan/venvs/.venv/bin/python /home/hakan/venvs/deploy/launch.py --autostart &'
    body = (
        f'{autostart.BEGIN}\n'
        f'# [智行领航] 已停用: {launch}\n'
        '/home/hakan/venvs/.venv/bin/python /home/hakan/venvs/deploy/https_proxy.py --port 8443 &\n'
        f'{autostart.END}\n'
    )
    labwc_env.write_text(body, encoding='utf-8')
    st = autostart.status()
    assert st['enabled'] is False
    assert '被注释' in st['detail'] or '缺失' in st['detail']


def test_labwc_status_true_when_active_launch_line_exists(labwc_env):
    body = (
        f'{autostart.BEGIN}\n'
        '/home/hakan/venvs/.venv/bin/python /home/hakan/venvs/deploy/launch.py --autostart &\n'
        f'{autostart.END}\n'
    )
    labwc_env.write_text(body, encoding='utf-8')
    assert autostart.status()['enabled'] is True


def test_labwc_status_false_when_marker_absent_or_empty_file(labwc_env):
    assert autostart.status()['enabled'] is False
    labwc_env.write_text(CAR_BLOCK, encoding='utf-8')
    st = autostart.status()
    assert st['enabled'] is False
    assert '未写入' in st['detail']


def test_enable_labwc_restores_commented_block_and_preserves_other_autostart(labwc_env):
    labwc_env.write_text(
        f'{autostart.BEGIN}\n# commented launch.py --autostart\n{autostart.END}\n' + CAR_BLOCK,
        encoding='utf-8',
    )
    res = autostart.enable()
    assert res['ok'] is True
    assert autostart.status()['enabled'] is True
    text = labwc_env.read_text(encoding='utf-8')
    # 外部智行领航桌面壳块原样保留（不被 CaosBioGuard 自启开关误删/误启）
    assert CAR_BLOCK.strip() in text
    active_lines = [
        ln.strip() for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith('#') and 'launch.py' in ln
    ]
    assert len(active_lines) == 1
    assert '--autostart' in active_lines[0]


def test_disable_labwc_removes_only_own_block_and_updates_status(labwc_env):
    assert autostart.enable()['ok'] is True
    assert autostart.status()['enabled'] is True
    labwc_env.write_text(labwc_env.read_text(encoding='utf-8') + CAR_BLOCK, encoding='utf-8')
    # disable 按行精确匹配 BEGIN/END，外部块的 END 前内容不受影响
    before_disable = labwc_env.read_text(encoding='utf-8')
    res = autostart.disable()
    assert res['ok'] is True
    assert autostart.status()['enabled'] is False
    after = labwc_env.read_text(encoding='utf-8')
    assert autostart.BEGIN not in after
    assert 'car desktop shell autostart' in after
    assert 'run_pi.sh' in after
    assert len(after) < len(before_disable)
