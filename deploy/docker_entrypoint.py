#!/usr/bin/env python3
"""Docker 启动前的配置引导。

只在 ``CAOS_CONFIG_PATH`` 不存在时，从 ``config.docker.ini.example`` 生成一份
可写配置，并把常见的 Docker 环境变量写进去。已有配置默认原样复用，避免每次
重建容器都重置管理员密码、密钥和数据库配置。

不要把密码打印出来；生成后再 exec 真正的服务命令。
"""

from __future__ import annotations

import configparser
import os
import sys
from pathlib import Path

TEMPLATE = Path(__file__).with_name("config.docker.ini.example")
DEFAULT_CONFIG_PATH = "/data/cloud.ini"


def _env(environ, name: str, default: str = "") -> str:
    value = environ.get(name)
    return str(value).strip() if value is not None else default


def _bool(environ, name: str, default: bool = False) -> bool:
    value = _env(environ, name, "").lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def _set(parser: configparser.ConfigParser, section: str, key: str, value: str) -> None:
    if not parser.has_section(section):
        parser.add_section(section)
    parser.set(section, key, str(value))


def build_config(
    config_path: Path | None = None,
    template_path: Path | None = None,
    environ: dict | None = None,
    force: bool = False,
) -> tuple[bool, str]:
    """生成 Docker 配置；返回 (是否写入, 说明)。"""
    env = dict(os.environ if environ is None else environ)
    path = Path(config_path or _env(env, "CAOS_CONFIG_PATH", "")
                or _env(env, "CAOS_EDGE_CONFIG", DEFAULT_CONFIG_PATH))
    template = Path(template_path or TEMPLATE)

    if path.exists() and not force:
        return False, f"已有配置，保持不变：{path}"

    parser = configparser.ConfigParser(interpolation=None)
    if template.exists():
        parser.read(template, encoding="utf-8")

    services = _env(env, "CAOS_SERVICES", "cloud") or "cloud"
    network_mode = _env(env, "CAOS_NETWORK_MODE", "online") or "online"
    mysql_password = _env(env, "MYSQL_PASSWORD", "")
    cloud_enabled = _bool(env, "CAOS_CLOUD_ENABLED", bool(mysql_password))

    # 与 managers.py / deploy/launch.py 的配置键保持一致。
    _set(parser, "General", "mode", _env(env, "CAOS_MODE", "standalone"))
    _set(parser, "General", "networkmode", network_mode)
    _set(parser, "Deployment", "services", services)
    _set(parser, "Deployment", "cloud_id", _env(env, "CAOS_CLOUD_ID", "caos-cloud-01"))
    _set(parser, "Deployment", "operation_mode", network_mode)
    _set(parser, "Deployment", "network_scope", _env(env, "CAOS_NETWORK_SCOPE", "lan"))
    _set(parser, "Deployment", "public_base_url", _env(env, "CAOS_PUBLIC_BASE_URL", ""))

    _set(parser, "Cloud", "enabled", "true" if cloud_enabled else "false")
    _set(parser, "MySQL", "host", _env(env, "MYSQL_HOST", "mysql"))
    _set(parser, "MySQL", "user", _env(env, "MYSQL_USER", "caos"))
    _set(parser, "MySQL", "password", mysql_password)
    _set(parser, "MySQL", "database", _env(env, "MYSQL_DATABASE", "caos_bioguard"))
    _set(parser, "MySQL", "port", _env(env, "MYSQL_PORT", "3306"))

    _set(parser, "WebAdmin", "host", _env(env, "CAOS_WEB_HOST", "0.0.0.0"))
    _set(parser, "WebAdmin", "port", _env(env, "CAOS_WEB_PORT", "6100"))
    _set(parser, "WebAdmin", "protocol", _env(env, "CAOS_WEB_PROTOCOL", "http"))
    _set(parser, "WebAdmin", "cors_origins", _env(env, "CAOS_CORS_ORIGINS", ""))

    _set(parser, "Sync", "endpoint", _env(env, "CAOS_SYNC_ENDPOINT", ""))
    _set(parser, "Sync", "secret", _env(env, "CAOS_SYNC_SECRET", ""))
    _set(parser, "Sync", "device_id", _env(env, "CAOS_DEVICE_ID", "caos-cloud-01"))

    _set(parser, "S3", "endpoint", _env(env, "S3_ENDPOINT", _env(env, "CAOS_S3_ENDPOINT", "")))
    _set(parser, "S3", "access_key", _env(env, "S3_ACCESS_KEY", _env(env, "CAOS_S3_ACCESS_KEY", "")))
    _set(parser, "S3", "secret_key", _env(env, "S3_SECRET_KEY", _env(env, "CAOS_S3_SECRET_KEY", "")))
    _set(parser, "S3", "bucket", _env(env, "S3_BUCKET", _env(env, "CAOS_S3_BUCKET", "")))
    _set(parser, "S3", "region", _env(env, "S3_REGION", _env(env, "CAOS_S3_REGION", "auto")))

    # 云端容器不需要本地硬件；真正接电锁/相机的边缘仍建议用原生部署。
    _set(parser, "Hardware", "enabled", "false")

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        parser.write(fh)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return True, f"已生成 Docker 配置：{path}（services={services}）"


def main(argv: list[str] | None = None) -> int:
    changed, message = build_config()
    print(f"[docker] {message}", flush=True)
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return 0
    # ENTRYPOINT 形式：python deploy/docker_entrypoint.py <cmd> [args...]
    os.execvp(args[0], args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
