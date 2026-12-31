"""拔插式指纹采集器架构测试：注册表、多设备区分、驱动参数、边缘 API 与采集路由。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from biometrics import fingerprint_capture as fp_capture
from biometrics import hardware as hw
from biometrics.fingerprint_collectors import registry
from biometrics.fingerprint_collectors.base import CollectorDevice, CollectorDriver, CollectorParam


class FakeDriver(CollectorDriver):
    driver_id = 'fake_fp'
    display_name = 'Fake FP Reader'
    vendor = 'FakeVendor'
    description = '测试用拔插式采集器驱动'
    params = (
        CollectorParam('gain', '增益', kind='int', default=5, minimum=1, maximum=10),
        CollectorParam('mode', '模式', kind='select', default='a',
                       options=(('a', '模式A'), ('b', '模式B'))),
        CollectorParam('invert', '反相', kind='bool', default=False),
    )
    devices: List[CollectorDevice] = []
    captured: List[Dict[str, Any]] = []

    def probe_devices(self):
        return list(type(self).devices)

    def capture(self, collector, timeout, params, raw_out=None):
        type(self).captured.append({
            'collector': dict(collector), 'timeout': timeout, 'params': dict(params),
            'raw_out': raw_out,
        })
        img = np.full((400, 300), 77, dtype=np.uint8)
        return {'ok': True, 'image': img, 'raw': img.tobytes(), 'width': 300, 'height': 400,
                'quality': 0, 'template_len': 1200, 'serial': 'SN2'}


def _dev(serial: str, online: bool = True) -> CollectorDevice:
    return CollectorDevice(
        key=f'usb:{serial}', driver_id='fake_fp', name=f'Fake {serial}',
        vendor='FakeVendor', model='Fake1', serial=serial, location=f'/dev/usb/{serial}',
        online=online, detail=f'USB fake serial {serial}')


@pytest.fixture()
def fp_env(tmp_path, monkeypatch):
    cfg = tmp_path / 'edge.ini'
    cfg.write_text('[Sync]\nsecret = \n', encoding='utf-8')
    monkeypatch.setenv('CAOS_EDGE_CONFIG', str(cfg))
    registry.ensure_loaded()
    registry.reload_plugins()
    registry.ensure_loaded()
    FakeDriver.devices = [_dev('SN1'), _dev('SN2')]
    FakeDriver.captured = []
    registry.register_driver(FakeDriver(), replace=True)
    yield {'cfg': cfg}
    # 还原：清掉测试注册的采集器并让假驱动不再返回设备，避免污染后续测试
    for c in registry.list_collectors():
        if c.get('driver_id') == 'fake_fp':
            registry.remove_collector(c['id'])
    FakeDriver.devices = []
    FakeDriver.captured = []
    registry.select_collector('')


def test_multi_device_register_select_and_strict_offline(fp_env):
    snap = registry.snapshot(force=True)
    devs = [d for d in snap['devices'] if d['driver_id'] == 'fake_fp']
    assert len(devs) == 2 and {d['serial'] for d in devs} == {'SN1', 'SN2'}
    assert snap['selected'] == ''
    # 未注册自动模式：第一台在线设备即可用
    act = registry.resolve_active(force=True)
    assert act['ok'] and act['source'] == 'auto' and act['device'].key == 'usb:SN1'

    c1 = registry.register_collector('fake_fp', 'usb:SN1', name='前台指纹仪')
    c2 = registry.register_collector('fake_fp', 'usb:SN2', name='备用指纹仪')
    assert c1['id'] != c2['id'] and c1['name'] == '前台指纹仪'
    assert c1['params'] == {'gain': 5, 'mode': 'a', 'invert': False}

    # 参数白名单 + 范围钳制 + 未知键丢弃
    c2u = registry.update_collector(c2['id'], name='备用二号',
                                    params={'gain': 999, 'mode': 'b', 'invert': 1, 'evil': 'x'})
    assert c2u['params'] == {'gain': 10, 'mode': 'b', 'invert': True}
    assert 'evil' not in c2u['params']

    # 选用第二台
    registry.select_collector(c2['id'])
    snap = registry.snapshot(force=True)
    assert snap['selected'] == c2['id']
    assert snap['active']['ok'] and snap['active']['collector_id'] == c2['id']
    assert snap['active']['device']['key'] == 'usb:SN2'
    assert [d['active'] for d in snap['devices'] if d['driver_id'] == 'fake_fp'] == [False, True]

    # 选用的第二台被拔掉：严格报错，不偷偷切到第一台
    FakeDriver.devices = [_dev('SN1'), _dev('SN2', online=False)]
    act = registry.resolve_active(force=True)
    assert act['ok'] is False and act['code'] == 'selected_offline'
    assert '备用二号' in act['reason'] and '离线' in act['reason']

    # 插回后恢复；改选第一台
    FakeDriver.devices = [_dev('SN1'), _dev('SN2')]
    registry.select_collector(c1['id'])
    act = registry.resolve_active(force=True)
    assert act['ok'] and act['device'].key == 'usb:SN1' and act['source'] == 'selected'

    # 删除正在选用的采集器 → 自动清空 selected，回落自动
    assert registry.remove_collector(c1['id']) is True
    snap = registry.snapshot(force=True)
    assert snap['selected'] == ''
    assert snap['active']['ok'] and snap['active']['source'] == 'registered_auto'
    assert snap['active']['collector_id'] == c2['id']

    # 取消选用后自动选第一台在线（已注册优先）
    registry.select_collector('')
    registry.remove_collector(c2['id'])
    act = registry.resolve_active(force=True)
    assert act['ok'] and act['source'] == 'auto'


def test_register_validation_and_limits(fp_env):
    with pytest.raises(ValueError):
        registry.register_collector('no_such_driver', 'usb:SN1')
    with pytest.raises(ValueError):
        registry.register_collector('fake_fp', 'usb:NOT_THERE')
    FakeDriver.devices = [_dev('SN1', online=False)]
    with pytest.raises(ValueError):
        registry.register_collector('fake_fp', 'usb:SN1')
    with pytest.raises(ValueError):
        registry.select_collector('fp_missing')
    with pytest.raises(ValueError):
        registry.update_collector('fp_missing', name='x')
    assert registry.remove_collector('fp_missing') is False

    FakeDriver.devices = [_dev(f'SN{i}') for i in range(20)]
    created = []
    for i in range(registry.MAX_COLLECTORS):
        created.append(registry.register_collector('fake_fp', f'usb:SN{i}', name='名' * 99))
    assert len(created) == 16
    assert all(len(c['name']) <= registry.MAX_NAME_LEN for c in created)
    with pytest.raises(ValueError):
        registry.register_collector('fake_fp', 'usb:SN16')


def test_capture_routes_to_selected_collector(fp_env):
    c1 = registry.register_collector('fake_fp', 'usb:SN1', name='一号')
    c2 = registry.register_collector('fake_fp', 'usb:SN2', name='二号',
                                     params={'gain': 7, 'mode': 'b'})
    registry.select_collector(c2['id'])
    ok, why = fp_capture.fingerprint_live_support(None, force=True)
    assert ok is True and '二号' in why
    res = fp_capture.capture_fingerprint(timeout=9.5)
    assert res['ok'] is True and res['image'].shape == (400, 300)
    assert res['template_len'] == 1200
    assert FakeDriver.captured and FakeDriver.captured[-1]['params']['gain'] == 7
    assert FakeDriver.captured[-1]['params']['mode'] == 'b'
    assert FakeDriver.captured[-1]['timeout'] == 9.5
    assert FakeDriver.captured[-1]['collector']['name'] == '二号'


def test_edge_fingerprint_blueprint(fp_env, monkeypatch):
    from flask import Flask
    from web_admin.edge_fingerprint import create_edge_fingerprint_blueprint

    monkeypatch.delenv('CAOS_SYNC_HMAC_SECRET', raising=False)
    monkeypatch.delenv('CAOS_HMAC_SECRET', raising=False)
    monkeypatch.setenv('CAOS_SYNC_TOKEN', 'test-sync-token')

    class _CM:
        def get_section(self, name):
            return {}
        def get_web_admin_config(self):
            return {'token': 'test-sync-token'}

    app = Flask(__name__)
    app.register_blueprint(create_edge_fingerprint_blueprint(_CM(), str(Path(fp_env['cfg']).parent)))
    client = app.test_client()
    headers = {'Authorization': 'Bearer test-sync-token'}

    assert client.get('/api/edge/fingerprint/collectors').status_code == 401
    r = client.get('/api/edge/fingerprint/collectors?refresh=1', headers=headers)
    assert r.status_code == 200 and r.get_json()['ok'] is True
    data = r.get_json()
    assert any(d['driver_id'] == 'fake_fp' for d in data['devices'])
    assert any(drv['driver_id'] == 'fake_fp' for drv in data['drivers'])

    r = client.post('/api/edge/fingerprint/collectors/register', headers=headers,
                    json={'driver_id': 'fake_fp', 'device_key': 'usb:SN2', 'name': '云端注册',
                          'params': {'gain': 6, 'mode': 'b'}, 'select': True})
    assert r.status_code == 200 and r.get_json()['ok'] is True
    cid = r.get_json()['collector']['id']
    assert r.get_json()['active']['ok'] is True
    assert r.get_json()['active']['collector_id'] == cid
    assert r.get_json()['active']['params'] == {'gain': 6, 'mode': 'b', 'invert': False}

    r = client.post('/api/edge/fingerprint/collectors/update', headers=headers,
                    json={'collector_id': cid, 'name': '改名', 'params': {'gain': 88}})
    assert r.status_code == 200 and r.get_json()['ok'] is True
    upd = next(c for c in r.get_json()['registered'] if c['id'] == cid)
    assert upd['name'] == '改名' and upd['params']['gain'] == 10 and upd['params']['mode'] == 'a'

    # 非法参数：非对象 / 未知驱动 → 400
    r = client.post('/api/edge/fingerprint/collectors/update', headers=headers,
                    json={'collector_id': cid, 'params': ['x']})
    assert r.status_code == 400
    r = client.post('/api/edge/fingerprint/collectors/register', headers=headers,
                    json={'driver_id': 'evil_driver', 'device_key': 'x'})
    assert r.status_code == 400
    r = client.post('/api/edge/fingerprint/collectors/select', headers=headers,
                    json={'collector_id': ''})
    assert r.status_code == 200 and r.get_json()['selected'] == ''
    r = client.post('/api/edge/fingerprint/collectors/remove', headers=headers,
                    json={'collector_id': cid})
    assert r.status_code == 200 and r.get_json()['registered'] == []
    r = client.post('/api/edge/fingerprint/collectors/remove', headers=headers,
                    json={'collector_id': cid})
    assert r.status_code == 404


def test_zkteco_driver_multi_device_and_serial_capture(fp_env, monkeypatch):
    fake_devs = [
        {'vendor': 'zkteco', 'model': 'Live20R', 'vid': '1b55', 'pid': '0120',
         'serial': 'SN-A', 'node': '/dev/bus/usb/001/002', 'node_accessible': True,
         'busnum': '1', 'devnum': '2'},
        {'vendor': 'zkteco', 'model': 'Live10R', 'vid': '1b55', 'pid': '0124',
         'serial': 'SN-B', 'node': '/dev/bus/usb/001/003', 'node_accessible': False,
         'busnum': '1', 'devnum': '3'},
    ]
    monkeypatch.setattr(hw, '_zkteco_fingerprint_devices', lambda: fake_devs)
    snap = registry.snapshot(force=True)
    zk = [d for d in snap['devices'] if d['driver_id'] == 'zkteco_live20r']
    assert len(zk) == 2
    by_key = {d['key']: d for d in zk}
    assert 'usb:SN-A' in by_key and by_key['usb:SN-A']['online'] is True
    assert 'usb:SN-B' in by_key and by_key['usb:SN-B']['online'] is False
    assert '无读写权限' in by_key['usb:SN-B']['detail']

    # 注册不可用的 B 应被拒绝；注册在线的 A 并把参数传给子进程
    with pytest.raises(ValueError):
        registry.register_collector('zkteco_live20r', 'usb:SN-B')
    c = registry.register_collector('zkteco_live20r', 'usb:SN-A', name='Live20R 主采集',
                                    params={'capture_mode': '1', 'timeout_sec': 12})
    calls = []

    def fake_run(extra_args, timeout=15.0, raw_out=None, include_lib_dir=True):
        calls.append({'args': list(extra_args), 'timeout': timeout, 'raw_out': raw_out,
                      'include_lib_dir': include_lib_dir})
        img = np.zeros((400, 300), dtype=np.uint8)
        return {'ok': True, 'image': img, 'raw': img.tobytes(), 'width': 300, 'height': 400,
                'quality': 95, 'template_len': 1100}

    monkeypatch.setattr(fp_capture, 'run_capture_subprocess', fake_run)
    registry.select_collector(c['id'])
    res = fp_capture.capture_fingerprint(timeout=12)
    assert res['ok'] is True
    assert calls and calls[-1]['args'][:2] == ['--serial', 'SN-A']
    assert '--mode' in calls[-1]['args'] and calls[-1]['args'][-1] == '1'
    assert calls[-1]['timeout'] == 12.0 and calls[-1]['include_lib_dir'] is True
    # 默认模式 0 不传 --mode
    c2 = registry.update_collector(c['id'], params={'capture_mode': '0'})
    assert c2['params']['capture_mode'] == '0'
    fp_capture.capture_fingerprint(timeout=12)
    assert '--mode' not in calls[-1]['args']
