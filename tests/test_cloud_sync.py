"""云端同步配置的最小单测：只验证 endpoint 与保存语义，不发网络请求。"""

from __future__ import annotations

from pathlib import Path

import pytest

from sideUI.cloud_sync import (DEFAULT_PATH, build_endpoint, parse_endpoint,
                               CloudSyncClient)
from sideUI.kiosk.data import KioskConfig


def test_parse_and_build_endpoint() -> None:
    parts = parse_endpoint('https://cloud.example.com:8443/api/sync/events')
    assert parts.scheme == 'https'
    assert parts.host == 'cloud.example.com'
    assert parts.port == 8443
    assert parts.endpoint == 'https://cloud.example.com:8443/api/sync/events'

    assert build_endpoint('http', '127.0.0.1', 6100) == \
        f'http://127.0.0.1:6100{DEFAULT_PATH}'
    with pytest.raises(ValueError):
        build_endpoint('http', 'x', 70000)


def test_save_switches_endpoint_and_clears_bound(tmp_path: Path) -> None:
    config = KioskConfig(tmp_path / 'config.ini')
    config.set('Sync', 'bound', 'true')
    config.set('Sync', 'device_id', 'edge-a')
    config.set('Sync', 'secret', 'old-secret')
    client = CloudSyncClient(config)

    endpoint = client.save(True, 'http', '10.0.0.2', 6100, 'edge-a', 'new-secret')
    assert endpoint == f'http://10.0.0.2:6100{DEFAULT_PATH}'
    assert client.enabled() is True
    assert client.bound() is False  # 改地址即切换归属，旧云端断开
    assert client.device_id() == 'edge-a'
    assert client.secret() == 'new-secret'

    # 同一地址再次保存不应把已绑定状态误清掉
    config.set('Sync', 'bound', 'true')
    client.save(True, 'http', '10.0.0.2', 6100, 'edge-a')
    assert client.bound() is True


def test_push_requires_cloud_approval(tmp_path: Path) -> None:
    import numpy as np

    config = KioskConfig(tmp_path / 'config.ini')
    config.set('Cloud', 'enabled', 'true')
    client = CloudSyncClient(config)
    ok, message = client.push_face('测试', np.ones(8, dtype=np.float32))
    assert ok is False
    assert '待审批' in message
