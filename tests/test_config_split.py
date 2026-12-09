"""edge.ini / cloud.ini 物理拆分测试。"""

from __future__ import annotations

import configparser
from pathlib import Path

from deploy.split_config import split
import config_paths


def _read(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser()
    parser.read(path, encoding='utf-8')
    return parser


def test_split_edge_and_cloud_sections(tmp_path: Path) -> None:
    source = tmp_path / 'config.ini'
    source.write_text(
        '[General]\nmode=Test\n'
        '[Cloud]\nenabled=true\n'
        '[MySQL]\nhost=db\npassword=secret\n'
        '[WebAdmin]\nport=6100\ntoken=abc\n'
        '[Security]\nencryptionkey=key\nflask_secret_key=flask\n'
        '[Deployment]\nservices=cloud,edge\n'
        '[Kiosk]\ndevice_id=edge-1\n'
        '[Sync]\nendpoint=http://127.0.0.1:6100/api/sync/events\nsecret=hmac\n',
        encoding='utf-8')
    edge = tmp_path / 'edge.ini'
    cloud = tmp_path / 'cloud.ini'
    split(source, edge, cloud)

    e = _read(edge)
    c = _read(cloud)
    assert e.has_section('Kiosk') and e.has_section('Sync') and e.has_section('Deployment')
    assert not e.has_section('MySQL') and not e.has_section('WebAdmin')
    assert e.get('Sync', 'token') == 'abc'
    assert e.get('Security', 'encryptionkey') == 'key'
    assert not e.has_option('Security', 'flask_secret_key')

    assert c.has_section('MySQL') and c.has_section('WebAdmin')
    assert c.has_section('Deployment')
    assert c.has_section('Sync') and c.get('Sync', 'secret') == 'hmac'
    assert not c.has_option('Sync', 'endpoint')
    assert not c.has_section('Kiosk')
    assert c.get('WebAdmin', 'token') == 'abc'


def test_first_run_creates_two_files_without_config_ini(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(config_paths, 'ROOT', tmp_path)
    config_paths.ensure_runtime_configs()

    edge = tmp_path / 'edge.ini'
    cloud = tmp_path / 'cloud.ini'
    assert edge.exists() and cloud.exists()
    assert not (tmp_path / 'config.ini').exists()
    e = _read(edge)
    c = _read(cloud)
    assert e.get('Sync', 'secret') == c.get('Sync', 'secret')
    assert e.get('Security', 'encryptionkey')
    assert c.get('Security', 'encryptionkey')
    assert c.get('Security', 'flask_secret_key')
