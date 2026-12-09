"""边缘接入审批名单的最小单测。"""

from __future__ import annotations

from pathlib import Path

from web_admin import cloud_devices


def test_pending_then_approved(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / 'cloud_devices.json'
    monkeypatch.setattr(cloud_devices, '_registry_path', lambda: target)

    assert cloud_devices.status('edge-a') == 'pending'
    assert cloud_devices.touch('edge-a') == 'pending'
    assert cloud_devices.set_status('edge-a', 'approved') is True
    assert cloud_devices.status('edge-a') == 'approved'
    assert cloud_devices.touch('edge-a') == 'approved'
    assert cloud_devices.all_devices()[0]['device_id'] == 'edge-a'

    cloud_devices.set_status('edge-b', 'rejected')
    assert cloud_devices.status('edge-b') == 'rejected'
