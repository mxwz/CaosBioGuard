"""边缘接入审批名单的最小单测。"""

from __future__ import annotations

import json
import time
from pathlib import Path

from web_admin import cloud_devices


def test_pending_then_approved_and_rename_keeps_uid(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / 'cloud_devices.json'
    monkeypatch.setattr(cloud_devices, '_registry_path', lambda: target)

    assert cloud_devices.status('edge-a') == 'pending'
    assert cloud_devices.touch('edge-a', uid='uid-a') == 'pending'
    assert cloud_devices.set_status('uid-a', 'approved') is True
    assert cloud_devices.status('edge-a', uid='uid-a') == 'approved'

    # 改显示名不换 uid，审批保留
    assert cloud_devices.touch('edge-a-renamed', uid='uid-a') == 'approved'
    row = cloud_devices.all_devices()[0]
    assert row['uid'] == 'uid-a'
    assert row['device_id'] == 'edge-a-renamed'


def test_reject_is_silent_not_black(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / 'cloud_devices.json'
    monkeypatch.setattr(cloud_devices, '_registry_path', lambda: target)

    cloud_devices.touch('edge-b', uid='uid-b')
    cloud_devices.set_status('uid-b', 'silent')
    assert cloud_devices.status('uid-b') == 'silent'
    assert cloud_devices.all_devices()[0]['silent_until'] > time.time()

    # 静默到期自动回到待审批
    data = json.loads(target.read_text(encoding='utf-8'))
    data['uid-b']['silent_until'] = time.time() - 1
    target.write_text(json.dumps(data), encoding='utf-8')
    assert cloud_devices.touch('edge-b', uid='uid-b') == 'pending'


def test_block_and_release(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / 'cloud_devices.json'
    monkeypatch.setattr(cloud_devices, '_registry_path', lambda: target)

    cloud_devices.touch('edge-c', uid='uid-c')
    cloud_devices.set_status('uid-c', 'blocked')
    assert cloud_devices.status('uid-c') == 'blocked'
    assert cloud_devices.release('uid-c') is True
    assert cloud_devices.status('uid-c') == 'pending'


def test_enrollment_records_pubkey_and_hardware(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / 'cloud_devices.json'
    monkeypatch.setattr(cloud_devices, '_registry_path', lambda: target)

    cloud_devices.touch('edge-d', uid='uid-d', pubkey='PUB', hardware='HW', board='BOARD')
    row = cloud_devices.get('uid-d')
    assert row['pubkey'] == 'PUB'
    assert row['hardware'] == 'HW'
    assert row['board'] == 'BOARD'

    # 已登记的公钥/指纹不能被后续请求悄悄覆盖
    cloud_devices.touch('edge-d', uid='uid-d', pubkey='OTHER', hardware='OTHER-HW', board='OTHER-BOARD')
    row = cloud_devices.get('uid-d')
    assert row['pubkey'] == 'PUB'
    assert row['hardware'] == 'HW'
    assert row['board'] == 'BOARD'


def test_board_is_filled_only_after_verification(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / 'cloud_devices.json'
    monkeypatch.setattr(cloud_devices, '_registry_path', lambda: target)

    cloud_devices.touch('edge-e', uid='uid-e', pubkey='PUB', hardware='HW')
    cloud_devices.set_status('uid-e', 'approved')
    # 已批准老记录：普通请求不能先绑定主板
    cloud_devices.touch('edge-e', uid='uid-e', pubkey='PUB', hardware='HW', board='FAKE')
    assert not cloud_devices.get('uid-e').get('board')
    # 验签通过后由 app 显式补记
    assert cloud_devices.set_board('uid-e', 'REAL') is True
    assert cloud_devices.get('uid-e')['board'] == 'REAL'

