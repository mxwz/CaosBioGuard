from __future__ import annotations

import configparser
from pathlib import Path

from deploy.docker_entrypoint import build_config


def _read(path: Path):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path, encoding="utf-8")
    return parser


def test_build_docker_config(tmp_path):
    config = tmp_path / "config.ini"
    env = {
        "CAOS_CONFIG_PATH": str(config),
        "CAOS_SERVICES": "cloud",
        "CAOS_CLOUD_ID": "cloud-test",
        "CAOS_DEVICE_ID": "cloud-test-01",
        "CAOS_NETWORK_MODE": "online",
        "MYSQL_HOST": "mysql",
        "MYSQL_USER": "caos",
        "MYSQL_PASSWORD": "db-pass",
        "MYSQL_DATABASE": "caos_bioguard",
        "MYSQL_PORT": "3306",
        "CAOS_WEB_PORT": "6100",
        "CAOS_SYNC_SECRET": "sync-pass",
    }
    changed, message = build_config(config_path=config, environ=env)
    assert changed is True
    assert config.exists()
    assert "cloud" in message

    parser = _read(config)
    assert parser.get("Deployment", "services") == "cloud"
    assert parser.get("Deployment", "cloud_id") == "cloud-test"
    assert parser.get("Cloud", "enabled") == "true"
    assert parser.get("MySQL", "password") == "db-pass"
    assert parser.get("Sync", "secret") == "sync-pass"
    assert parser.get("WebAdmin", "host") == "0.0.0.0"
    assert parser.get("WebAdmin", "port") == "6100"
    assert parser.get("General", "networkmode") == "online"


def test_existing_config_is_not_overwritten(tmp_path):
    config = tmp_path / "config.ini"
    config.write_text("[General]\nnetworkmode=offline\n", encoding="utf-8")
    changed, message = build_config(config_path=config, environ={})
    assert changed is False
    assert "保持不变" in message
    assert _read(config).get("General", "networkmode") == "offline"
