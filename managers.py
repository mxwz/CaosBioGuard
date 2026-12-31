import contextlib
import functools
import os
import pickle
import hashlib
import hmac
import cv2
import numpy as np
from sklearn.neighbors import NearestNeighbors
import configparser
import asyncio
import concurrent.futures
import sqlite3
import sys
from contextlib import contextmanager
from safe_serialization import safe_pickle_load
from datetime import datetime, timedelta
import threading
import uuid
import json
import time
import logging
from pathlib import Path
import requests
import base64
from abc import ABC, abstractmethod

from registry.base import Registry

from version import CURRENT_VERSION

__caos_fingerprint__ = "CAOS-BIOGUARD-CORE-WATERMARK-2026-X79-UNAUTHORIZED-USE-PROHIBITED"

try:
    import boto3
    from botocore.exceptions import ClientError
except ImportError:
    boto3 = None
    ClientError = None

try:
    import pymysql
except ImportError:
    pymysql = None
    raise ImportError("缺失pymysql库，请使用pip install pymysql安装库，再次运行程序")

try:
    from cryptography.fernet import Fernet
except ImportError:
    Fernet = None
    raise ImportError("缺失cryptography库，请使用pip install cryptography安装库，再次运行程序")
try:
    import psutil
    import platform
    import socket
    import uuid
except ImportError:
    psutil = None
    raise ImportError("缺失psutil库，请使用pip install psutil安装库，再次运行程序")

# Configure basic logging to console first
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def detect_lan_ip() -> str:
    """探测本机局域网 IP（不发包）：优先默认路由出口地址，回退主机名解析。"""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(('8.8.8.8', 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith('127.'):
            return ip
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith('127.'):
            return ip
    except Exception:
        pass
    return ''

_LOG_NOISY_LOGGER_PREFIXES = ('werkzeug', 'urllib3', 'http.client', 'asyncio', 'PIL')


def _noise_system_log_where():
    """构造低频 HTTP/库噪声 SQL 条件：精确前缀边界匹配（PIL 不误伤 pilot 等模块），只清 <WARNING。"""
    clauses, params = [], []
    for prefix in _LOG_NOISY_LOGGER_PREFIXES:
        low = prefix.lower()
        clauses.append("(lower(COALESCE(module, '')) = ? OR lower(COALESCE(module, '')) LIKE ?)")
        params.extend([low, low + '.%'])
    return '(' + ' OR '.join(clauses) + ") AND upper(COALESCE(level, '')) IN ('INFO', 'DEBUG', 'NOTSET')", tuple(params)


class DatabaseLogHandler(logging.Handler):
    """写日志到 system_logs；过滤访问/连接池 INFO 噪声并用线程本地状态防重入。"""
    def __init__(self, db_manager):
        super().__init__()
        self.db_manager = db_manager
        self._tls = threading.local()

    def emit(self, record):
        if getattr(record, 'skip_db_log', False):
            return
        if record.levelno < logging.WARNING and any(
                record.name.startswith(p) for p in _LOG_NOISY_LOGGER_PREFIXES):
            return
        if getattr(self._tls, 'busy', False):
            return
        self._tls.busy = True
        try:
            msg = self.format(record)
            self.db_manager.add_system_log(
                level=record.levelname,
                message=msg,
                module=record.name,
            )
        except Exception:
            try:
                self.handleError(record)
            except Exception:
                pass
        finally:
            self._tls.busy = False


_DB_LOG_ERR_LOCK = threading.Lock()
_DB_LOG_ERR_LAST = 0.0


def _report_db_log_error(label: str, exc: Exception) -> None:
    """日志写库失败时旁路写 stderr（5s 限频），绝不回灌 logger 触发 DatabaseLogHandler 自激。"""
    global _DB_LOG_ERR_LAST
    now = time.monotonic()
    with _DB_LOG_ERR_LOCK:
        if now - _DB_LOG_ERR_LAST < 5.0:
            return
        _DB_LOG_ERR_LAST = now
    try:
        sys.stderr.write(f'[{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] {label} write failed: {exc}\n')
        sys.stderr.flush()
    except Exception:
        pass

def mkdir_if_not_exists(path):
    if not os.path.exists(path):
        os.makedirs(path)

class ConfigManager:
    def __init__(self, config_path: str | None = None):
        self._config_write_lock = threading.RLock()
        # 云端进程默认读 cloud.ini；不存在时首次运行自动生成，不再回退 config.ini。
        base_dir = os.path.dirname(os.path.abspath(__file__))
        if config_path is None:
            from config_paths import cloud_config_path, ensure_runtime_configs
            ensure_runtime_configs()
            config_path = str(cloud_config_path())
        self.config_path = os.path.join(base_dir, config_path)
        self.config = configparser.ConfigParser()
        if not os.path.exists(self.config_path):
            self.create_default_config()
        self.config.read(self.config_path, encoding='utf-8')

    def _write_config_atomic(self):
        """原子写入 config.ini：先写同目录临时文件并 fsync，再 os.replace 替换。

        防止掉电/强杀/并发写导致配置文件被截断成空文件或半文件；保留原文件权限位。
        """
        target = os.path.abspath(self.config_path)
        cfg_dir = os.path.dirname(target) or '.'
        os.makedirs(cfg_dir, exist_ok=True)
        lock = getattr(self, '_config_write_lock', None)
        ctx = lock if lock is not None else contextlib.nullcontext()
        mode = None
        if os.path.exists(target):
            with contextlib.suppress(OSError):
                mode = os.stat(target).st_mode & 0o777
        tmp_path = os.path.join(
            cfg_dir,
            f'.{os.path.basename(target)}.{os.getpid()}.{threading.get_ident()}.tmp',
        )
        with ctx:
            try:
                with open(tmp_path, 'w', encoding='utf-8') as f:
                    self.config.write(f)
                    f.flush()
                    with contextlib.suppress(OSError):
                        os.fsync(f.fileno())
                if mode is not None:
                    with contextlib.suppress(OSError):
                        os.chmod(tmp_path, mode)
                os.replace(tmp_path, target)
            finally:
                if os.path.exists(tmp_path):
                    with contextlib.suppress(OSError):
                        os.remove(tmp_path)

    def create_default_config(self):
        self.config['General'] = {'Mode': 'Test', 'StartMode': 'Sync'}
        self._write_config_atomic()

    def get_sync_interval(self):
        self.config.read(self.config_path, encoding='utf-8')
        return self.config.getint('General', 'SyncInterval', fallback=30)
        
    def set_sync_interval(self, interval):
        if 'General' not in self.config:
            self.config['General'] = {}
        self.config['General']['SyncInterval'] = str(interval)
        self._write_config_atomic()

    def get_onboarding_seen(self):
        """首次登录引导是否已确认过（服务端持久化，换浏览器/换访问地址不再重复弹）。"""
        self.config.read(self.config_path, encoding='utf-8')
        return self.config.getboolean('General', 'OnboardingSeen', fallback=False)

    def set_onboarding_seen(self, seen=True):
        if 'General' not in self.config:
            self.config['General'] = {}
        self.config['General']['OnboardingSeen'] = '1' if seen else '0'
        self._write_config_atomic()

    def get_templates(self):
        """Get parsed template definitions"""
        self.config.read(self.config_path, encoding='utf-8')
        if 'Templates' not in self.config:
            return {}
        
        templates = {}
        for key, value in self.config['Templates'].items():
            fields = []
            # Format: field_name:type:label:required, ...
            for field_def in value.split(','):
                parts = field_def.strip().split(':')
                if len(parts) >= 3:
                    field = {
                        'name': parts[0].strip(),
                        'type': parts[1].strip(),
                        'label': parts[2].strip(),
                        'required': parts[3].strip().lower() == 'true' if len(parts) > 3 else False
                    }
                    fields.append(field)
            templates[key] = fields
        return templates

    def get_enums(self):
        """Get enum definitions"""
        self.config.read(self.config_path, encoding='utf-8')
        if 'Enums' not in self.config:
            return {}
        
        enums = {}
        for key, value in self.config['Enums'].items():
            enums[key] = [v.strip() for v in value.split(',')]
        return enums

    def update_enum(self, key, values):
        """Update enum values"""
        if 'Enums' not in self.config:
            self.config['Enums'] = {}
        
        if isinstance(values, list):
            self.config['Enums'][key] = ','.join(values)
        else:
            self.config['Enums'][key] = str(values)
            
        self._write_config_atomic()

    def get_services(self):
        """本机启用的部署服务：cloud / edge 的集合。缺省视为两者都开（兼容旧配置）。"""
        self.config.read(self.config_path, encoding='utf-8')
        raw = self.config.get('Deployment', 'services', fallback='')
        if not raw.strip():
            return {'cloud', 'edge'}
        return {s.strip().lower() for s in raw.split(',') if s.strip()}

    def has_service(self, name):
        return name in self.get_services()

    def set_services(self, services):
        values = sorted({str(s).strip().lower() for s in services if str(s).strip()})
        if 'Deployment' not in self.config:
            self.config['Deployment'] = {}
        self.config['Deployment']['services'] = ','.join(values)
        self._write_config_atomic()

    def get_mode(self):
        self.config.read(self.config_path, encoding='utf-8')
        return self.config.get('General', 'Mode', fallback='Test')

    def set_mode(self, mode):
        if 'General' not in self.config:
            self.config['General'] = {}
        self.config['General']['Mode'] = mode
        self.config['General']['ConfigUpdatedAt'] = str(datetime.now().timestamp())
        self._write_config_atomic()

    def get_network_mode(self):
        self.config.read(self.config_path, encoding='utf-8')
        return self.config.get('General', 'NetworkMode', fallback='Online')

    def set_network_mode(self, mode):
        if 'General' not in self.config:
            self.config['General'] = {}
        self.config['General']['NetworkMode'] = mode
        self.config['General']['ConfigUpdatedAt'] = str(datetime.now().timestamp())
        self._write_config_atomic()

    def get_start_mode(self):
        self.config.read(self.config_path, encoding='utf-8')
        return self.config.get('General', 'StartMode', fallback='Sync')

    def set_start_mode(self, mode):
        if 'General' not in self.config:
            self.config['General'] = {}
        self.config['General']['StartMode'] = mode
        self.config['General']['ConfigUpdatedAt'] = str(datetime.now().timestamp())
        self._write_config_atomic()

    def get_config_updated_at(self):
        self.config.read(self.config_path, encoding='utf-8')
        return float(self.config.get('General', 'ConfigUpdatedAt', fallback='0'))
    
    def set_config_updated_at(self, timestamp):
        if 'General' not in self.config:
            self.config['General'] = {}
        self.config['General']['ConfigUpdatedAt'] = str(timestamp)
        self._write_config_atomic()

    def get_mysql_config(self):
        self.config.read(self.config_path, encoding='utf-8')
        return {
            'host': self.config.get('MySQL', 'Host', fallback='localhost'),
            'user': self.config.get('MySQL', 'User', fallback='root'),
            'password': self.config.get('MySQL', 'Password', fallback=''),
            'database': self.config.get('MySQL', 'Database', fallback='face_recognition'),
            'port': self.config.getint('MySQL', 'Port', fallback=3306)
        }

    def set_mysql_config(self, host, user, password, database, port=3306):
        if 'MySQL' not in self.config:
            self.config['MySQL'] = {}
        self.config['MySQL']['Host'] = host
        self.config['MySQL']['User'] = user
        self.config['MySQL']['Password'] = password
        self.config['MySQL']['Database'] = database
        self.config['MySQL']['Port'] = str(port)
        self._write_config_atomic()

    def get_web_admin_config(self):
        self.config.read(self.config_path, encoding='utf-8')
        return {
            'protocol': self.config.get('WebAdmin', 'Protocol', fallback='http'),
            'host': self.config.get('WebAdmin', 'Host', fallback='localhost'),
            'port': self.config.getint('WebAdmin', 'Port', fallback=6100),
            'token': self.config.get('WebAdmin', 'Token', fallback=''),
            'salt': self.config.get('WebAdmin', 'Salt', fallback='')
        }

    def set_web_admin_config(self, host, port=6100, token=None, salt=None, protocol=None):
        if 'WebAdmin' not in self.config:
            self.config['WebAdmin'] = {}
        self.config['WebAdmin']['Host'] = host
        self.config['WebAdmin']['Port'] = str(port)
        if protocol is not None:
            self.config['WebAdmin']['Protocol'] = protocol
        if token:
            self.config['WebAdmin']['Token'] = token
        if salt:
            self.config['WebAdmin']['Salt'] = salt
        self._write_config_atomic()

    def get_session_timeout(self):
        """登录会话空闲超时（分钟），默认 10 分钟。"""
        self.config.read(self.config_path, encoding='utf-8')
        return self.config.getint('WebAdmin', 'SessionTimeout', fallback=10)

    def set_session_timeout(self, minutes):
        if 'WebAdmin' not in self.config:
            self.config['WebAdmin'] = {}
        self.config['WebAdmin']['SessionTimeout'] = str(int(minutes))
        self._write_config_atomic()

    def get_section(self, section):
        """通用读取 config.ini 的某个 section（键名小写），供通知渠道等插件使用。"""
        self.config.read(self.config_path, encoding='utf-8')
        if not self.config.has_section(section):
            return {}
        return dict(self.config[section])

    def set_section(self, section, values):
        """通用写入 config.ini 的某个 section。values 为 {key: value}。"""
        if not self.config.has_section(section):
            self.config.add_section(section)
        for k, v in (values or {}).items():
            self.config[section][str(k)] = str(v)
        self._write_config_atomic()

    def get_encryption_key(self):
        self.config.read(self.config_path, encoding='utf-8')
        env_key = os.environ.get('CAOS_ENCRYPTION_KEY')
        key = env_key or self.config.get('Security', 'EncryptionKey', fallback=None)
        if not key:
            if not Fernet:
                logger.warning("Cryptography not installed, using plain text fallback")
                return None
            if os.environ.get('FLASK_ENV', 'development').lower() == 'production':
                raise RuntimeError('生产环境必须设置 CAOS_ENCRYPTION_KEY 或 [Security] EncryptionKey')
            key = Fernet.generate_key().decode()
            if 'Security' not in self.config:
                self.config['Security'] = {}
            self.config['Security']['EncryptionKey'] = key
            self._write_config_atomic()
            logger.warning('未配置加密密钥，开发环境已生成并保存临时 Fernet 密钥')
        return key.encode() if key else None

    def get_cloud_enabled(self):
        self.config.read(self.config_path, encoding='utf-8')
        return self.config.getboolean('Cloud', 'Enabled', fallback=False)

    def use_cloud_face_store(self):
        """云端是否使用 MySQL 人脸库。

        默认是 SQLite；只有云端后台明确选择 ``[Database] Backend=mysql``
        并填好 MySQL 连接，才切换。没有配置/没选 MySQL 时不再尝试连接，
        也就不会在日志里反复报 MySQL 错误。
        """
        self.config.read(self.config_path, encoding='utf-8')
        mode = str(self.config.get('Cloud', 'FaceStore', fallback='')).strip().lower()
        if mode == 'local':
            return False
        backend = str(self.config.get('Database', 'Backend', fallback='sqlite')).strip().lower()
        if backend == 'mysql':
            mysql = self.get_mysql_config()
            return bool(mysql['host'].strip() and mysql['database'].strip())
        # 兼容旧配置：显式 [Cloud] FaceStore=cloud 时仍允许 MySQL。
        if mode == 'cloud' and 'Database' not in self.config:
            return True
        return False

    def get_database_backend(self):
        self.config.read(self.config_path, encoding='utf-8')
        value = str(self.config.get('Database', 'Backend', fallback='sqlite')).strip().lower()
        return value if value in ('sqlite', 'mysql') else 'sqlite'

    def set_database_backend(self, backend):
        backend = str(backend or 'sqlite').strip().lower()
        if backend not in ('sqlite', 'mysql'):
            raise ValueError('数据库后端只能是 sqlite 或 mysql')
        if 'Database' not in self.config:
            self.config['Database'] = {}
        self.config['Database']['Backend'] = backend
        self._write_config_atomic()

    def test_mysql_connection(self, host, user, password, database, port=3306):
        """只做一次短连接测试；不建库、不写配置。"""
        if not pymysql:
            return False, '当前环境未安装 pymysql'
        try:
            conn = pymysql.connect(
                host=host, user=user, password=password, database=database,
                port=int(port), connect_timeout=3,
                cursorclass=pymysql.cursors.DictCursor)
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)
        try:
            with conn.cursor() as cursor:
                cursor.execute('SELECT 1')
                cursor.fetchone()
            return True, '连接成功'
        finally:
            conn.close()

    def get_cloud_enabled_last(self):
        """读取上次启动时的 Cloud.enabled 状态（用于检测云端→单机模式切换）。"""
        self.config.read(self.config_path, encoding='utf-8')
        if 'Cloud' not in self.config:
            return None
        return self.config.getboolean('Cloud', 'LastEnabled', fallback=None)

    def set_cloud_enabled_last(self, enabled):
        """记录本次启动时的 Cloud.enabled 状态，供下次启动检测模式切换。"""
        if 'Cloud' not in self.config:
            self.config['Cloud'] = {}
        self.config['Cloud']['LastEnabled'] = 'true' if enabled else 'false'
        self._write_config_atomic()

    def get_cloud_endpoint(self):
        """云端 Web 端地址（边缘端写代理/对账目标），形如 {protocol}://host:port。

        优先从 ``[Sync] endpoint`` 推导，保证“上报地址”和“写代理地址”是同一台
        云端；没有 Sync.endpoint 时才退回 ``[Cloud] host`` / WebAdmin。
        """
        self.config.read(self.config_path, encoding='utf-8')
        sync_endpoint = str(self.config.get('Sync', 'endpoint', fallback='') or '').strip()
        if sync_endpoint:
            return sync_endpoint.split('/api/sync/')[0].rstrip('/')
        host = self.config.get('Cloud', 'host', fallback='') or ''
        if not host or host.strip().lower() in ('localhost', '127.0.0.1'):
            host = self.config.get('WebAdmin', 'Host', fallback='localhost')
        protocol = self.config.get('WebAdmin', 'Protocol', fallback='http')
        port = self.config.getint('WebAdmin', 'Port', fallback=5000)
        return f"{protocol}://{host}:{port}"

    def get_s3_config(self):
        self.config.read(self.config_path, encoding='utf-8')
        return {
            'endpoint': self.config.get('S3', 'endpoint', fallback='https://<account_id>.r2.cloudflarestorage.com'),
            'access_key': self.config.get('S3', 'access_key', fallback=''),
            'secret_key': self.config.get('S3', 'secret_key', fallback=''),
            'bucket': self.config.get('S3', 'bucket', fallback='face-images'),
            'region': self.config.get('S3', 'region', fallback='auto')
        }

    def set_s3_config(self, endpoint, access_key, secret_key, bucket, region='auto'):
        if 'S3' not in self.config:
            self.config['S3'] = {}
        self.config['S3']['endpoint'] = endpoint
        self.config['S3']['access_key'] = access_key
        self.config['S3']['secret_key'] = secret_key
        self.config['S3']['bucket'] = bucket
        self.config['S3']['region'] = region
        self._write_config_atomic()


def local_edge_device_headers(ecm=None, force: bool = False) -> dict:
    """本机边缘设备私钥签名头（与 Qt ``CloudSyncClient`` 共用同一 ``edge_key.pem`` 与 ``Identity.uid``）。

    默认仅在真实分体运行环境（``CAOS_RUNTIME_SPLIT_INI=1``，由 launch.py 注入）启用，
    防止单元测试把 ``Identity.uid`` 写进仓库根真实 ``edge.ini``；单测可用 ``force=True`` 配合
    ``CAOS_EDGE_CONFIG`` 指向临时 ini 使用。
    """
    if not force and str(os.environ.get('CAOS_RUNTIME_SPLIT_INI') or '').strip() != '1':
        # 兼容非 launch.py 直接启动但显式用 CAOS_EDGE_CONFIG 指向自有 edge.ini（非仓库默认文件）的场景
        explicit_edge = str(os.environ.get('CAOS_EDGE_CONFIG') or '').strip()
        if not explicit_edge:
            return {}
        try:
            from config_paths import ROOT as _cfg_root
            if Path(explicit_edge).resolve() == (Path(_cfg_root) / 'edge.ini').resolve():
                return {}
        except Exception:
            return {}
    try:
        from config_paths import edge_config_path
        p = Path(str(edge_config_path())).resolve()
        if not p.exists():
            return {}
        cache = getattr(local_edge_device_headers, '_clients', {})
        mtime = p.stat().st_mtime_ns
        entry = cache.get(str(p))
        if entry is None or entry[0] != mtime:
            from sideUI.cloud_sync import CloudSyncClient

            class _View:
                def __init__(self, path_str):
                    self.path = str(path_str)
                    self._parser = configparser.ConfigParser()
                    self._parser.read(self.path, encoding='utf-8')

                def get(self, section, key, fallback=''):
                    return self._parser.get(section, key, fallback=fallback)

                def set(self, section, key, value):
                    cp = configparser.ConfigParser()
                    cp.read(self.path, encoding='utf-8')
                    if section not in cp:
                        cp.add_section(section)
                    cp.set(section, key, str(value))
                    tmp = self.path + '.uid_tmp'
                    with open(tmp, 'w', encoding='utf-8') as fh:
                        cp.write(fh)
                    os.replace(tmp, self.path)
                    self._parser = cp

            client = CloudSyncClient(_View(str(p)))
            entry = (mtime, client)
            cache[str(p)] = entry
            local_edge_device_headers._clients = cache
        return entry[1].device_auth_headers()
    except Exception as exc:
        logger.warning('生成边缘设备身份头失败: %s', exc)
        return {}


def _sync_bearer(cm):
    return (os.environ.get('CAOS_SYNC_TOKEN')
            or str((cm.get_section('Security') or {}).get('sync_token') or '')
            or str((cm.get_section('Sync') or {}).get('token') or '')
            or str(cm.get_web_admin_config().get('token') or ''))


def _sync_hmac(cm):
    return (os.environ.get('CAOS_SYNC_HMAC_SECRET')
            or os.environ.get('CAOS_HMAC_SECRET')
            or str((cm.get_section('Sync') or {}).get('hmac_secret') or '')
            or str((cm.get_section('Security') or {}).get('sync_hmac_secret') or '')
            # 统一用配对密钥签名，避免“事件上报有签名、业务请求裸奔”
            or str((cm.get_section('Sync') or {}).get('secret') or ''))


def edge_sync_config_manager(cm):
    """当本机含 edge 角色且由 ``launch.py`` 显式注入 ``CAOS_NODE_SERVICES`` 时，
    边缘的同步地址/密钥/设备号在 ``edge.ini``（不在 ``cloud.ini``），返回对应的 ``ConfigManager``；
    其余情况（含未经过 launch.py 的单测/脚本）原样返回传入的 ``cm``。
    """
    try:
        services = {s.strip().lower() for s in
                    str(os.environ.get('CAOS_NODE_SERVICES') or '').split(',') if s.strip()}
        in_split_runtime = str(os.environ.get('CAOS_RUNTIME_SPLIT_INI') or '').strip() == '1'
        explicit_edge = str(os.environ.get('CAOS_EDGE_CONFIG') or '').strip()
        # 未经过 launch.py 注入运行环境（如单元测试）时不替换为真实 edge.ini，避免污染测试/脚本 cm
        if 'edge' not in services or (not in_split_runtime and not explicit_edge):
            return cm
        from config_paths import edge_config_path
        p = edge_config_path()
        if p.exists() and Path(str(getattr(cm, 'config_path', '') or '')).resolve() != p.resolve():
            key = (str(p.resolve()), p.stat().st_mtime_ns)
            cache = getattr(edge_sync_config_manager, '_cache', None)
            if cache and cache[0] == key:
                return cache[1]
            ecm = ConfigManager(str(p))
            edge_sync_config_manager._cache = (key, ecm)
            return ecm
    except Exception:
        pass
    return cm


def endpoint_points_to_local_web(endpoint: str, cm) -> bool:
    """判断同步/云端地址是否指向本机回环/本机主机且端口就是本机 Web 端口（自指）。"""
    try:
        from urllib.parse import urlsplit
        u = urlsplit(str(endpoint or '').strip())
        host = (u.hostname or '').strip().lower()
        if not host:
            return False
        scheme = (u.scheme or 'http').lower()
        port = u.port or (443 if scheme == 'https' else 80)
        local_port = None
        try:
            local_port = int(getattr(cm, 'config').get('WebAdmin', 'port', fallback=''))
        except Exception:
            pass
        if local_port is None:
            try:
                local_web = cm.get_web_admin_config() or {}
                local_port = int(local_web.get('port') or local_web.get('Port') or 6100)
            except Exception:
                local_port = 6100
        if port != local_port:
            return False
        if host in ('127.0.0.1', 'localhost', '0.0.0.0', '::1', '::'):
            return True
        # 本机网卡 IP / 机器名指向本机同端口同样算自指
        import socket
        try:
            if host == socket.gethostname().lower():
                return True
            local_ips = {'127.0.0.1'}
            try:
                local_ips.add(socket.gethostbyname(socket.gethostname()))
            except Exception:
                pass
            resolved = socket.gethostbyname(host)
            if resolved in local_ips and host not in ('localhost',):
                # 若解析到本机非回环网卡地址，确认本机确实监听该地址段（同机自指）
                return resolved == host or host == socket.gethostname()
        except Exception:
            pass
    except Exception:
        pass
    return False


def send_signed_request(method: str, url: str, cm, **kwargs):
    """带 Bearer + HMAC V2（绑定方法、路径、规范化 query、body、nonce）与边缘设备身份头的请求。"""
    from biometrics.sync import sync_auth_headers
    extra_headers = dict(kwargs.pop('extra_headers', None) or {})
    if not any(str(k).lower() == 'x-device-uid' for k in extra_headers):
        dev_headers = local_edge_device_headers(cm)
        if dev_headers:
            extra_headers = {**dev_headers, **extra_headers}
    headers = dict(kwargs.pop('headers', None) or {})
    for k, v in extra_headers.items():
        if v is not None:
            headers[k] = str(v)
    timeout = kwargs.pop('timeout', 15)
    token = _sync_bearer(cm)
    if token:
        headers['Authorization'] = f'Bearer {token}'
    session = requests.Session()
    request = requests.Request(method, url, headers=headers, **kwargs)
    prepared = session.prepare_request(request)
    secret = _sync_hmac(cm)
    if secret:
        body = prepared.body
        if isinstance(body, str):
            body = body.encode('utf-8')
        elif body is None:
            body = b''
        elif not isinstance(body, bytes):
            body = bytes(body)
        for k, v in sync_auth_headers(secret, method, prepared.url, body, style='sync').items():
            prepared.headers[k] = v
    try:
        return session.send(prepared, timeout=timeout)
    finally:
        session.close()



def encrypt_embedding(config_manager, embedding):
    """使用 Fernet 对称加密序列化后的特征向量"""
    if not Fernet:
        return pickle.dumps(embedding)
    key = config_manager.get_encryption_key()
    if not key:
        return pickle.dumps(embedding)
    f = Fernet(key)
    return f.encrypt(pickle.dumps(embedding))


def decrypt_embedding(config_manager, encrypted_data):
    """解密特征向量，兼容历史未加密数据"""
    if not Fernet:
        return pickle.loads(encrypted_data)
    key = config_manager.get_encryption_key()
    if not key:
        try:
            return pickle.loads(encrypted_data)
        except Exception:
            return None
    try:
        f = Fernet(key)
        return pickle.loads(f.decrypt(encrypted_data))
    except Exception as e:
        try:
            return pickle.loads(encrypted_data)
        except Exception:
            pass
        logger.error(f"Decryption failed: {e}")
        return None


def compute_image_path(face_images_dir, name, device_id='admin'):
    """计算人脸底图的本地路径 (old_path, new_path)"""
    safe_name = hashlib.md5(name.encode()).hexdigest()
    old_path = os.path.join(face_images_dir, f"{safe_name}.jpg")
    safe_dev = hashlib.md5(device_id.encode()).hexdigest() if device_id != 'admin' else 'admin'
    new_path = os.path.join(face_images_dir, f"{safe_name}_{safe_dev}.jpg")
    return old_path, new_path


class FaceStore(ABC):
    """人脸特征 + 底图的持久化抽象接口"""

    def __init__(self, config_manager):
        self.config_manager = config_manager

    def _encrypt(self, embedding):
        return encrypt_embedding(self.config_manager, embedding)

    def _decrypt(self, encrypted_data):
        return decrypt_embedding(self.config_manager, encrypted_data)

    @abstractmethod
    def load_faces(self):
        """加载全部人脸：{name: [{embedding, groups, list_type, metadata, device_id}]}"""

    @abstractmethod
    def add_face(self, name, embedding, groups, list_type, metadata, device_id, sync_status):
        ...

    @abstractmethod
    def mark_deleted(self, name, device_id, sync_status):
        ...

    @abstractmethod
    def delete_face(self, name, device_id):
        ...

    @abstractmethod
    def save_image(self, name, device_id, image):
        ...

    @abstractmethod
    def load_image(self, name, device_id):
        ...

    @abstractmethod
    def delete_image(self, name, device_id):
        ...

    @abstractmethod
    def image_exists(self, name, device_id):
        ...

    @abstractmethod
    def get_meta(self, device_id=None):
        """返回元数据清单：[{name, device_id, updated_at}]，不含 embedding/图片，用于对账 diff"""
        ...


class LocalFaceStore(FaceStore):
    """本地后端：SQLite faces 表 + 本地图片目录（单机模式，等价现状）"""

    def __init__(self, config_manager, sqlite_path, face_images_dir, database_path):
        super().__init__(config_manager)
        self.sqlite_path = sqlite_path
        self.face_images_dir = face_images_dir
        self.database_path = database_path

    def load_faces(self):
        faces = {}
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()

            cursor.execute("PRAGMA table_info(faces)")
            columns = [info[1] for info in cursor.fetchall()]
            has_metadata = 'metadata' in columns
            has_device_id = 'device_id' in columns

            query = "SELECT user_name, embedding, groups, list_type"
            if has_metadata:
                query += ", metadata"
            if has_device_id:
                query += ", device_id"
            query += " FROM faces WHERE sync_status != 'pending_delete'"

            cursor.execute(query)
            rows = cursor.fetchall()
            conn.close()

            for row in rows:
                name = row[0]
                encrypted_emb = row[1]
                groups = row[2] if row[2] else 'all'
                list_type = row[3] if row[3] else 'white'

                metadata = {}
                device_id = 'admin'

                idx = 4
                if has_metadata:
                    metadata_json = row[idx]
                    try:
                        metadata = json.loads(metadata_json) if metadata_json else {}
                    except Exception:
                        metadata = {}
                    idx += 1

                if has_device_id:
                    device_id = row[idx] if row[idx] else 'admin'

                emb = self._decrypt(encrypted_emb)
                if emb is not None:
                    if name not in faces:
                        faces[name] = []
                    faces[name].append({
                        'embedding': emb,
                        'groups': groups,
                        'list_type': list_type,
                        'metadata': metadata,
                        'device_id': device_id
                    })
        except Exception as e:
            logger.error(f"Failed to load faces from DB: {e}")

        # 兼容迁移：SQLite 为空时从旧 pickle 导入
        if not faces and os.path.exists(self.database_path):
            try:
                with open(self.database_path, "rb") as f:
                    old_faces = safe_pickle_load(f)
                conn = sqlite3.connect(self.sqlite_path)
                try:
                    conn = sqlite3.connect(self.sqlite_path)
                    cursor = conn.cursor()
                    for name, emb in old_faces.items():
                        encrypted_emb = self._encrypt(emb)
                        cursor.execute(
                            "INSERT OR REPLACE INTO faces (user_name, embedding, groups, list_type, metadata, device_id, sync_status) VALUES (?, ?, ?, ?, ?, ?, 'synced')",
                            (name, encrypted_emb, 'all', 'white', '{}', 'admin')
                        )
                        faces[name] = [{
                            'embedding': emb,
                            'groups': 'all',
                            'list_type': 'white',
                            'metadata': {},
                            'device_id': 'admin'
                        }]
                    conn.commit()
                finally:
                    conn.close()
                conn.close()
                logger.info("Migrated faces from pickle to SQLite")
            except Exception as e:
                logger.error(f"Face migration failed: {e}")

        return faces

    def add_face(self, name, embedding, groups, list_type, metadata, device_id, sync_status):
        conn = None
        try:
            encrypted_emb = self._encrypt(embedding)
            metadata_json = json.dumps(metadata) if metadata else '{}'
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO faces (user_name, embedding, groups, list_type, metadata, device_id, sync_status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
                (name, encrypted_emb, groups, list_type, metadata_json, device_id, sync_status)
            )
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            logger.error(f"Failed to add face to DB: {e}")
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def mark_deleted(self, name, device_id, sync_status):
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            if device_id:
                cursor.execute(
                    "UPDATE faces SET sync_status = ?, updated_at = CURRENT_TIMESTAMP WHERE user_name = ? AND device_id = ?",
                    (sync_status, name, device_id)
                )
            else:
                cursor.execute(
                    "UPDATE faces SET sync_status = ?, updated_at = CURRENT_TIMESTAMP WHERE user_name = ?",
                    (sync_status, name)
                )
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"Error marking face {name} as deleted in SQLite: {e}")
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def delete_face(self, name, device_id):
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            if device_id:
                cursor.execute("DELETE FROM faces WHERE user_name=? AND device_id=?", (name, device_id))
            else:
                cursor.execute("DELETE FROM faces WHERE user_name=?", (name,))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            logger.error(f"Failed to delete face from DB: {e}")
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def save_image(self, name, device_id, image):
        try:
            _, new_path = compute_image_path(self.face_images_dir, name, device_id)
            cv2.imwrite(new_path, image, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
            return True
        except Exception as e:
            logger.error(f"Failed to save face image: {str(e)}")
            return False

    def load_image(self, name, device_id):
        try:
            old_path, new_path = compute_image_path(self.face_images_dir, name, device_id)
            if os.path.exists(new_path):
                return cv2.imread(new_path)
            elif os.path.exists(old_path):
                return cv2.imread(old_path)
            return None
        except Exception as e:
            logger.error(f"Failed to load face image: {str(e)}")
            return None

    def delete_image(self, name, device_id):
        try:
            old_path, new_path = compute_image_path(self.face_images_dir, name, device_id)
            removed = False
            for p in (new_path, old_path):
                if os.path.exists(p):
                    os.remove(p)
                    removed = True
            return removed
        except Exception as e:
            logger.error(f"Failed to delete face image: {str(e)}")
            return False

    def clear_images(self):
        """清空本地人脸底图目录（用于反向覆盖迁移）。"""
        try:
            if os.path.isdir(self.face_images_dir):
                for fn in os.listdir(self.face_images_dir):
                    fp = os.path.join(self.face_images_dir, fn)
                    try:
                        if os.path.isfile(fp):
                            os.remove(fp)
                    except Exception:
                        pass
            return True
        except Exception as e:
            logger.error(f"Failed to clear face images: {e}")
            return False

    def image_exists(self, name, device_id):
        old_path, new_path = compute_image_path(self.face_images_dir, name, device_id)
        return os.path.exists(new_path) or os.path.exists(old_path)

    def get_meta(self, device_id=None):
        """返回本地 faces 元数据清单：[{name, device_id, updated_at}]，用于对账"""
        meta = []
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            if device_id:
                cursor.execute(
                    "SELECT user_name, device_id, updated_at, sync_status FROM faces WHERE sync_status != 'pending_delete' AND (device_id = ? OR device_id = 'admin')",
                    (device_id,)
                )
            else:
                cursor.execute("SELECT user_name, device_id, updated_at, sync_status FROM faces WHERE sync_status != 'pending_delete'")
            for row in cursor.fetchall():
                meta.append({
                    'name': row[0],
                    'device_id': row[1] if row[1] else 'admin',
                    'updated_at': row[2] if row[2] else None,
                    'sync_status': row[3] if len(row) > 3 and row[3] else 'synced'
                })
            conn.close()
        except Exception as e:
            logger.error(f"Failed to get faces meta from SQLite: {e}")
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
        return meta


class CloudFaceStore(FaceStore):
    """云端后端：MySQL faces 表 + S3 兼容对象存储（默认 Cloudflare R2，云边分离模式）"""

    def __init__(self, config_manager):
        super().__init__(config_manager)
        self.mysql_config = config_manager.get_mysql_config()
        self.s3_config = config_manager.get_s3_config()
        self._s3_client = None
        self._init_mysql_table()

    def _mysql_conn(self):
        if not pymysql:
            raise RuntimeError("pymysql 未安装")
        return pymysql.connect(
            host=self.mysql_config['host'],
            user=self.mysql_config['user'],
            password=self.mysql_config['password'],
            database=self.mysql_config['database'],
            port=self.mysql_config['port'],
            connect_timeout=3,
            cursorclass=pymysql.cursors.DictCursor
        )

    def _init_mysql_table(self):
        try:
            conn = self._mysql_conn()
            cursor = conn.cursor()
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS faces (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                user_name VARCHAR(100) NOT NULL,
                embedding BLOB NOT NULL,
                groups VARCHAR(100) DEFAULT 'all',
                list_type VARCHAR(50) DEFAULT 'white',
                metadata JSON,
                device_id VARCHAR(36) NOT NULL DEFAULT 'admin',
                image_key VARCHAR(255),
                sync_status VARCHAR(50) DEFAULT 'synced',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uk_user_device (user_name, device_id),
                KEY idx_device (device_id),
                KEY idx_sync (sync_status)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            ''')
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"Failed to init MySQL faces table: {e}")

    def _get_s3_client(self):
        if boto3 is None:
            raise RuntimeError("boto3 未安装，请 pip install boto3")
        if self._s3_client is None:
            s3 = self.s3_config
            client = boto3.client(
                's3',
                endpoint_url=s3['endpoint'],
                aws_access_key_id=s3['access_key'],
                aws_secret_access_key=s3['secret_key'],
                region_name=s3['region']
            )
            try:
                client.head_bucket(Bucket=s3['bucket'])
            except ClientError:
                client.create_bucket(Bucket=s3['bucket'])
            self._s3_client = client
        return self._s3_client

    def _image_key(self, name, device_id):
        safe_name = hashlib.md5(name.encode()).hexdigest()
        safe_dev = hashlib.md5(device_id.encode()).hexdigest() if device_id != 'admin' else 'admin'
        return f"{safe_name}_{safe_dev}.jpg"

    def load_faces(self):
        faces = {}
        try:
            conn = self._mysql_conn()
            with conn.cursor() as cursor:
                cursor.execute("SELECT user_name, embedding, groups, list_type, metadata, device_id FROM faces WHERE sync_status != 'pending_delete'")
                rows = cursor.fetchall()
            conn.close()
            for row in rows:
                name = row['user_name']
                emb = self._decrypt(row['embedding'])
                if emb is None:
                    continue
                metadata = row.get('metadata') or {}
                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except Exception:
                        metadata = {}
                faces.setdefault(name, []).append({
                    'embedding': emb,
                    'groups': row.get('groups') or 'all',
                    'list_type': row.get('list_type') or 'white',
                    'metadata': metadata,
                    'device_id': row.get('device_id') or 'admin'
                })
        except Exception as e:
            logger.error(f"Failed to load faces from MySQL: {e}")
        return faces

    def add_face(self, name, embedding, groups, list_type, metadata, device_id, sync_status):
        try:
            encrypted_emb = self._encrypt(embedding)
            metadata_json = json.dumps(metadata) if metadata else '{}'
            conn = self._mysql_conn()
            with conn.cursor() as cursor:
                cursor.execute('''
                INSERT INTO faces (user_name, embedding, groups, list_type, metadata, device_id, sync_status)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    embedding=VALUES(embedding),
                    groups=VALUES(groups),
                    list_type=VALUES(list_type),
                    metadata=VALUES(metadata),
                    sync_status=VALUES(sync_status)
                ''', (name, encrypted_emb, groups, list_type, metadata_json, device_id, sync_status))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            logger.error(f"Failed to add face to MySQL: {e}")
            return False

    def mark_deleted(self, name, device_id, sync_status):
        try:
            conn = self._mysql_conn()
            with conn.cursor() as cursor:
                if device_id:
                    cursor.execute("UPDATE faces SET sync_status=%s WHERE user_name=%s AND device_id=%s", (sync_status, name, device_id))
                else:
                    cursor.execute("UPDATE faces SET sync_status=%s WHERE user_name=%s", (sync_status, name))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"Error marking face {name} as deleted in MySQL: {e}")

    def delete_face(self, name, device_id):
        try:
            conn = self._mysql_conn()
            with conn.cursor() as cursor:
                if device_id:
                    cursor.execute("DELETE FROM faces WHERE user_name=%s AND device_id=%s", (name, device_id))
                else:
                    cursor.execute("DELETE FROM faces WHERE user_name=%s", (name,))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            logger.error(f"Failed to delete face from MySQL: {e}")
            return False

    def save_image(self, name, device_id, image):
        try:
            ok, buf = cv2.imencode('.jpg', image, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
            if not ok:
                return False
            key = self._image_key(name, device_id)
            data = buf.tobytes()
            client = self._get_s3_client()
            client.put_object(Bucket=self.s3_config['bucket'], Key=key, Body=data, ContentType='image/jpeg')
            return True
        except Exception as e:
            logger.error(f"Failed to save face image to S3: {str(e)}")
            return False

    def load_image(self, name, device_id):
        try:
            key = self._image_key(name, device_id)
            client = self._get_s3_client()
            resp = client.get_object(Bucket=self.s3_config['bucket'], Key=key)
            data = resp['Body'].read()
            nparr = np.frombuffer(data, np.uint8)
            return cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        except Exception as e:
            return None

    def delete_image(self, name, device_id):
        try:
            key = self._image_key(name, device_id)
            client = self._get_s3_client()
            client.delete_object(Bucket=self.s3_config['bucket'], Key=key)
            return True
        except Exception as e:
            logger.error(f"Failed to delete face image from S3: {str(e)}")
            return False

    def image_exists(self, name, device_id):
        try:
            key = self._image_key(name, device_id)
            client = self._get_s3_client()
            client.head_object(Bucket=self.s3_config['bucket'], Key=key)
            return True
        except Exception:
            return False

    def get_meta(self, device_id=None):
        """返回 MySQL faces 元数据清单：[{name, device_id, updated_at}]，用于对账"""
        meta = []
        try:
            conn = self._mysql_conn()
            with conn.cursor() as cursor:
                if device_id:
                    cursor.execute(
                        "SELECT user_name, device_id, updated_at FROM faces WHERE sync_status != 'pending_delete' AND (device_id = %s OR device_id = 'admin')",
                        (device_id,)
                    )
                else:
                    cursor.execute("SELECT user_name, device_id, updated_at FROM faces WHERE sync_status != 'pending_delete'")
                for row in cursor.fetchall():
                    meta.append({
                        'name': row['user_name'],
                        'device_id': row.get('device_id') or 'admin',
                        'updated_at': str(row.get('updated_at')) if row.get('updated_at') else None
                    })
            conn.close()
        except Exception as e:
            logger.error(f"Failed to get faces meta from MySQL: {e}")
        return meta


def auto_migrate_local_faces_to_cloud(config_manager, cloud_store, sqlite_path, face_images_dir, database_path):
    """自动迁移：云端人脸库为空时，把本地 SQLite + 图片目录的人脸灌入云端 MySQL + R2。

    幂等且安全：云端已有数据则跳过（避免覆盖/复活云端已删除项）；本地无数据也跳过。
    全程静默自动执行，无需用户手动操作。返回 (migrated_faces, migrated_images)。
    """
    # 云端已有数据则跳过
    try:
        existing = cloud_store.load_faces()
        if existing:
            logger.info("云端人脸库已有数据，跳过本地→云端自动迁移")
            return 0, 0
    except Exception as e:
        logger.error(f"检查云端人脸库失败，跳过自动迁移：{e}")
        return 0, 0

    local_store = LocalFaceStore(config_manager, sqlite_path, face_images_dir, database_path)
    local_faces = local_store.load_faces()
    if not local_faces:
        logger.info("本地人脸库为空，无需迁移")
        return 0, 0

    migrated = 0
    images = 0
    for name, entries in local_faces.items():
        for entry in entries:
            device_id = entry.get('device_id', 'admin')
            ok = cloud_store.add_face(
                name,
                entry['embedding'],
                entry.get('groups', 'all'),
                entry.get('list_type', 'white'),
                entry.get('metadata', {}),
                device_id,
                'synced'
            )
            if not ok:
                logger.warning(f"人脸 {name}（设备 {device_id}）迁移到云端失败")
                continue
            migrated += 1
            img = local_store.load_image(name, device_id)
            if img is not None and cloud_store.save_image(name, device_id, img):
                images += 1

    logger.info(f"本地→云端人脸自动迁移完成：特征 {migrated} 条，图片 {images} 张")
    return migrated, images


def check_cloud_mode_switch(config_manager):
    """检测 Cloud.enabled 是否从 True 切换为 False（云端→单机）。

    返回 (switched_to_standalone, current_enabled)。
    switched_to_standalone=True 表示本次启动发生了云端→单机切换，需要反向迁移。
    """
    last = config_manager.get_cloud_enabled_last()
    current = config_manager.get_cloud_enabled()
    return (last is True and current is False), current


def migrate_cloud_faces_to_local(config_manager, cloud_store, sqlite_path, face_images_dir, database_path, device_id=None):
    """反向迁移：云端 MySQL + R2 → 本地 SQLite + 图片目录（覆盖本地）。

    device_id=None 全量（整系统退回单机）；传 device_id 只迁该设备 + admin 全局脸（单设备脱离）。
    人脸表采用单事务「清空 + 重灌」，失败自动回滚，保证本地要么是旧态、要么是新态，不会空一半。
    返回 True 表示成功（云端为空也视为成功），False 表示失败（云端不可达或写入异常）。
    """
    local_store = LocalFaceStore(config_manager, sqlite_path, face_images_dir, database_path)

    # 1. 先读云端全量（读失败则本地分毫不动）
    try:
        cloud_faces = cloud_store.load_faces()
    except Exception as e:
        logger.error(f"反向迁移读取云端失败，本地保持不变：{e}")
        return False

    if not cloud_faces:
        logger.info("云端人脸库为空，反向迁移视为成功（本地保持现状）")
        return True

    # 2. 图片先从 R2 读到内存（失败仅影响展示，不阻断人脸迁移）
    images = {}
    for name, entries in cloud_faces.items():
        for entry in entries:
            d = entry.get('device_id', 'admin')
            if device_id and d not in ('admin', device_id):
                continue
            img = cloud_store.load_image(name, d)
            if img is not None:
                images[(name, d)] = img

    # 3. 人脸表：单事务清空 + 重灌（原子，失败回滚）
    migrated = 0
    conn = sqlite3.connect(sqlite_path)
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM faces")
        for name, entries in cloud_faces.items():
            for entry in entries:
                d = entry.get('device_id', 'admin')
                if device_id and d not in ('admin', device_id):
                    continue
                encrypted_emb = local_store._encrypt(entry['embedding'])
                metadata_json = json.dumps(entry.get('metadata') or {})
                cursor.execute(
                    "INSERT OR REPLACE INTO faces (user_name, embedding, groups, list_type, metadata, device_id, sync_status, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'synced', CURRENT_TIMESTAMP)",
                    (name, encrypted_emb, entry.get('groups') or 'all',
                     entry.get('list_type') or 'white', metadata_json, d)
                )
                migrated += 1
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        logger.error(f"反向迁移写入本地 SQLite 失败，已回滚：{e}")
        return False
    conn.close()

    # 4. 图片落盘（先清空目录再写；失败仅影响展示，不阻断）
    img_ok = 0
    try:
        local_store.clear_images()
        for (name, d), img in images.items():
            if local_store.save_image(name, d, img):
                img_ok += 1
    except Exception as e:
        logger.error(f"反向迁移图片落盘异常：{e}")

    logger.info(f"云端→本地反向迁移完成：人脸 {migrated} 条，图片 {img_ok} 张")
    return True


class FaceStoreRegistry(Registry):
    """人脸存储后端注册器：登记 Local/Cloud 两种内置后端 + 自定义后端，按配置选择当前实现。"""

    name = 'face_store'
    label = '人脸存储后端'
    custom_plugin_package = 'custom_plugins.face_store'

    def __init__(self, config_manager, sqlite_path=None, face_images_dir=None, database_path=None):
        super().__init__()
        self.config_manager = config_manager
        self._local_args = (config_manager, sqlite_path, face_images_dir, database_path)
        self._cloud_args = (config_manager,)
        self.register(LocalFaceStore, name='local', display_name='本地存储',
                      description='SQLite 人脸特征 + 本地图片目录（单机模式）', tags=['人脸', '存储'])
        self.register(CloudFaceStore, name='cloud', display_name='云端存储',
                      description='MySQL 人脸特征 + 对象存储 R2（云边分离模式）', tags=['人脸', '存储', '云端'])
        self.discover()

    def resolve(self):
        """返回当前应使用的后端实例。"""
        if self.config_manager.get_cloud_enabled():
            return CloudFaceStore(*self._cloud_args)
        return LocalFaceStore(*self._local_args)


def _serialized_sync(fn):
    """同步互斥装饰：同一时间只允许一个同步任务运行，并发重复触发立即跳过并返回 False。"""

    @functools.wraps(fn)
    def _wrapper(self, *args, **kwargs):
        lock = getattr(self, '_sync_lock', None)
        if lock is None:
            lock = self._sync_lock = threading.Lock()
        if not lock.acquire(blocking=False):
            with contextlib.suppress(Exception):
                self._last_sync_message = '上一轮同步仍在执行中，本次触发已跳过以避免并发重叠'
            return False
        try:
            return bool(fn(self, *args, **kwargs))
        finally:
            lock.release()

    return _wrapper


class DatabaseManagerBase:
    def __init__(self, database_path="./dd/face_database.pkl", sqlite_path="./dd/records.db", face_store=None):
        self.database_path = database_path
        self.sqlite_path = sqlite_path
        self.config_manager = ConfigManager()
        mkdir_if_not_exists("./picture")
        mkdir_if_not_exists("./face_images")
        self.face_images_dir = "./face_images"

        # MySQL 连接失败后的退避截止时间，避免每次页面请求都阻塞重连
        self._mysql_backoff_until = 0.0
        # 后台重连探测间隔（秒）：期间内前台请求快速回退，由后台线程负责重试
        self._mysql_probe_interval = 15
        # 云端存储未启用时完全跳过 MySQL；配置切回云端后由 get_mysql_connection 懒初始化
        self._mysql_schema_ready = False
        self._mysql_initializing = False
        self._mysql_log_uid_caps = {}
        self._sync_lock = threading.Lock()
        self._last_sync_message = ''
        self._mysql_init_lock = threading.Lock()
        self._log_maintenance_stop = None
        self._log_maintenance_thread = None
        self._last_log_maintenance_ts = 0.0

        # Initialize SQLite database
        os.makedirs(os.path.dirname(os.path.abspath(self.sqlite_path)), exist_ok=True)
        self.init_sqlite_db()

        # 只有真正使用云端人脸库时才初始化 MySQL；单机/边缘本地模式不碰 MySQL
        if self._mysql_should_connect():
            try:
                self.init_mysql_db()
            except Exception as e:
                logger.error(f"MySQL initialization failed: {e}")
        else:
            logger.info("云端存储未启用，跳过 MySQL 初始化")

        # 人脸持久化后端（默认本地 SQLite + 目录，保持单机模式兼容）
        if face_store is None:
            face_store = LocalFaceStore(self.config_manager, self.sqlite_path, self.face_images_dir, self.database_path)
        self.face_store = face_store

        # 云边分离模式开关：True 时边缘端人脸写操作代理到云端（离线拒绝）
        self.cloud_enabled = self.config_manager.get_cloud_enabled()
        self._write_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)

        # 云端模式下才需要后台 MySQL 重连探测；单机模式不创建该线程
        if self._mysql_should_connect():
            self._start_mysql_prober()

    def _mysql_should_connect(self):
        """当前配置是否需要 MySQL；配置改回云端后仍然返回 True。"""
        try:
            return bool(self.config_manager.use_cloud_face_store())
        except Exception:
            return False

    @contextmanager
    def _db_conn(self, path=None, **kwargs):
        """SQLite 连接上下文：退出时按原语义 commit/rollback，并在 finally 中 close 释放句柄。"""
        kwargs.setdefault('timeout', 10.0)
        conn = sqlite3.connect(path or self.sqlite_path, **kwargs)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_sqlite_db(self):
        """Initialize SQLite database tables and add new columns if missing"""
        conn = sqlite3.connect(self.sqlite_path)
        # 开启 WAL 降低读写互斥；不支持 WAL 的环境回退默认日志模式，不阻断启动
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA busy_timeout=5000')
        except Exception:
            pass
        cursor = conn.cursor()
        
        # Helper to add column if not exists
        def add_column_if_not_exists(table, column, definition):
            try:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                logger.info(f"Added column {column} to {table}")
            except sqlite3.OperationalError:
                pass  # Column already exists

        # Check if device_info is compatible, if not drop it
        cursor.execute("PRAGMA table_info(device_info)")
        columns = [info[1] for info in cursor.fetchall()]
        if columns and 'device_id' not in columns:
            logger.warning("Incompatible device_info table found, dropping it...")
            cursor.execute("DROP TABLE device_info")

        # Device Info Table (Extended)
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS device_info (
            device_id TEXT PRIMARY KEY,
            machine_code TEXT UNIQUE,
            model TEXT,
            location TEXT,
            registered_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            
            -- Basic Info
            serial_number TEXT,
            manufacturer TEXT,
            production_date TEXT,
            
            -- Network
            ip_address TEXT,
            mac_address TEXT,
            network_interface TEXT,
            
            -- Detailed Location
            geo_coords TEXT,
            deployment_location TEXT,
            site_name TEXT,
            install_address TEXT,
            
            -- Hardware
            processor_info TEXT,
            memory_capacity TEXT,
            storage_info TEXT,
            expansion_slots TEXT,
            
            -- Status
            firmware_version TEXT,
            power_status TEXT,
            sensor_data TEXT,
            battery_status TEXT,
            
            -- Other
            device_type TEXT,
            department TEXT,
            maintenance_record TEXT,
            protocol_type TEXT,
            
            -- Software Metadata
            software_name TEXT,
            software_version TEXT,
            software_uuid TEXT,
            software_description TEXT,
            software_vendor TEXT,
            os_compatibility TEXT,
            arch TEXT,
            license_type TEXT,
            copyright_info TEXT,
            eula_url TEXT,
            build_time TEXT,
            repo_url TEXT,
            checksum TEXT,
            install_path TEXT,
            pid TEXT,
            start_time TEXT,
            runtime_duration TEXT,
            resource_usage TEXT,
            run_status TEXT,
            vuln_scan_result TEXT,
            patch_level TEXT,
            digital_signature TEXT
        )
        ''')
        
        # Add new columns if missing (for migration)
        new_columns = [
            'serial_number', 'manufacturer', 'production_date',
            'ip_address', 'mac_address', 'network_interface',
            'geo_coords', 'deployment_location', 'site_name', 'install_address',
            'processor_info', 'memory_capacity', 'storage_info', 'expansion_slots',
            'firmware_version', 'power_status', 'sensor_data', 'battery_status',
            'device_type', 'department', 'maintenance_record', 'protocol_type',
            'software_name', 'software_version', 'software_uuid', 'software_description', 'software_vendor',
            'os_compatibility', 'arch', 'license_type', 'copyright_info', 'eula_url',
            'build_time', 'repo_url', 'checksum', 'install_path',
            'pid', 'start_time', 'runtime_duration', 'resource_usage', 'run_status',
            'vuln_scan_result', 'patch_level', 'digital_signature'
        ]
        
        for col in new_columns:
            add_column_if_not_exists('device_info', col, 'TEXT')

        # Initialize Device ID
        self.device_id = self.get_or_create_device_id(cursor)

        # 已注册设备：last_seen 由边缘同步事件刷新；uid 是稳定身份
        add_column_if_not_exists('device_info', 'last_seen', 'DATETIME')
        add_column_if_not_exists('device_info', 'uid', 'TEXT')
        # 设备设置（详情弹窗/设置弹窗用；本地库也要有，否则单机部署取不到详情）
        add_column_if_not_exists('device_info', 'business_mode', "TEXT DEFAULT 'Test'")
        add_column_if_not_exists('device_info', 'startup_mode', "TEXT DEFAULT 'Sync'")
        add_column_if_not_exists('device_info', 'config_updated_at', 'DOUBLE DEFAULT 0')
        # 采集硬件登记（模态可用性页维护，JSON：{camera:1,microphone:0,...}）
        add_column_if_not_exists('device_info', 'hardware_info', 'TEXT')

        # Attendance Record Table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS attendance_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_name TEXT NOT NULL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            status TEXT,
            remarks TEXT,
            device_id TEXT,
            sync_status TEXT DEFAULT 'pending',
            sync_timestamp DATETIME
        )
        ''')
        add_column_if_not_exists('attendance_records', 'device_id', 'TEXT')
        add_column_if_not_exists('attendance_records', 'sync_status', "TEXT DEFAULT 'pending'")
        add_column_if_not_exists('attendance_records', 'sync_timestamp', 'DATETIME')
        add_column_if_not_exists('attendance_records', 'remarks', 'TEXT')

        # Access Control Record Table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS access_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_name TEXT NOT NULL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            direction TEXT,
            status TEXT,
            remarks TEXT,
            device_id TEXT,
            sync_status TEXT DEFAULT 'pending',
            sync_timestamp DATETIME
        )
        ''')
        add_column_if_not_exists('access_records', 'device_id', 'TEXT')
        add_column_if_not_exists('access_records', 'sync_status', "TEXT DEFAULT 'pending'")
        add_column_if_not_exists('access_records', 'sync_timestamp', 'DATETIME')
        add_column_if_not_exists('access_records', 'remarks', 'TEXT')
        
        # System Log Table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS system_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            level TEXT,
            message TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            module TEXT,
            device_id TEXT,
            sync_status TEXT DEFAULT 'pending',
            sync_timestamp DATETIME
        )
        ''')
        add_column_if_not_exists('system_logs', 'device_id', 'TEXT')
        add_column_if_not_exists('system_logs', 'sync_status', "TEXT DEFAULT 'pending'")
        add_column_if_not_exists('system_logs', 'sync_timestamp', 'DATETIME')

        # Admin Log Table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS admin_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_name TEXT,
            action TEXT,
            target TEXT,
            details TEXT,
            sensitivity TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            device_id TEXT,
            sync_status TEXT DEFAULT 'pending',
            sync_timestamp DATETIME
        )
        ''')
        add_column_if_not_exists('admin_logs', 'device_id', 'TEXT')
        add_column_if_not_exists('admin_logs', 'sync_status', "TEXT DEFAULT 'pending'")
        add_column_if_not_exists('admin_logs', 'sync_timestamp', 'DATETIME')

        # Agent Reports Table (巡检日报)
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS agent_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_date TEXT,
            title TEXT,
            content TEXT,
            status TEXT DEFAULT 'normal',
            summary TEXT,
            categories TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        ''')
        # 旧库补列：一句话结论 / 分类分级（JSON 数组）
        add_column_if_not_exists('agent_reports', 'summary', 'TEXT')
        add_column_if_not_exists('agent_reports', 'categories', 'TEXT')

        # Notify Rules Table (通知订阅规则)
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS notify_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT UNIQUE,
            channels TEXT,
            enabled INTEGER DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME
        )
        ''')

        # Faces Table (Encrypted)
        cursor.execute("PRAGMA table_info(faces)")
        columns = [info[1] for info in cursor.fetchall()]
        if columns and 'id' not in columns:
            logger.info("Migrating faces table to support multi-device per user...")
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS faces_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_name TEXT,
                embedding BLOB,
                groups TEXT DEFAULT 'all',
                list_type TEXT DEFAULT 'white',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                metadata TEXT DEFAULT '{}',
                sync_status TEXT DEFAULT 'pending',
                device_id TEXT DEFAULT 'admin',
                UNIQUE(user_name, device_id)
            )
            ''')
            cursor.execute("INSERT OR IGNORE INTO faces_new (user_name, embedding, groups, list_type, created_at, metadata, sync_status, device_id) SELECT user_name, embedding, groups, list_type, created_at, metadata, sync_status, device_id FROM faces")
            cursor.execute("DROP TABLE faces")
            cursor.execute("ALTER TABLE faces_new RENAME TO faces")
            
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS faces (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_name TEXT,
            embedding BLOB,
            groups TEXT DEFAULT 'all',
            list_type TEXT DEFAULT 'white',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            metadata TEXT DEFAULT '{}',
            sync_status TEXT DEFAULT 'pending',
            device_id TEXT DEFAULT 'admin',
            updated_at DATETIME,
            UNIQUE(user_name, device_id)
        )
        ''')
        add_column_if_not_exists('faces', 'groups', "TEXT DEFAULT 'all'")
        add_column_if_not_exists('faces', 'list_type', "TEXT DEFAULT 'white'")
        add_column_if_not_exists('faces', 'metadata', "TEXT DEFAULT '{}'")
        add_column_if_not_exists('faces', 'sync_status', "TEXT DEFAULT 'pending'")
        add_column_if_not_exists('faces', 'device_id', "TEXT DEFAULT 'admin'")
        add_column_if_not_exists('faces', 'updated_at', 'DATETIME')

        # Admins Table
        cursor.execute('''
        CREATE TABLE IF NOT EXISTS admins (
            user_name TEXT PRIMARY KEY,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        ''')

        # 同步 pending 增量拉取与时间排序索引（此前 0 索引导致每次同步全表扫描）
        for idx_sql in (
            'CREATE INDEX IF NOT EXISTS idx_attendance_sync ON attendance_records(sync_status, id)',
            'CREATE INDEX IF NOT EXISTS idx_access_sync ON access_records(sync_status, id)',
            'CREATE INDEX IF NOT EXISTS idx_system_logs_sync ON system_logs(sync_status, id)',
            'CREATE INDEX IF NOT EXISTS idx_admin_logs_sync ON admin_logs(sync_status, id)',
            'CREATE INDEX IF NOT EXISTS idx_system_logs_ts ON system_logs(timestamp)',
            'CREATE INDEX IF NOT EXISTS idx_attendance_ts ON attendance_records(timestamp)',
        ):
            try:
                cursor.execute(idx_sql)
            except Exception:
                pass

        conn.commit()
        conn.close()

    def get_or_create_device_id(self, cursor):
        cursor.execute("SELECT device_id FROM device_info LIMIT 1")
        row = cursor.fetchone()
        if row:
            return row[0]
        else:
            new_id = str(uuid.uuid4())
            machine_code = str(uuid.uuid1()) # MAC address based
            cursor.execute("INSERT INTO device_info (device_id, machine_code) VALUES (?, ?)", (new_id, machine_code))
            return new_id

    def get_device_info(self):
        """Get device information (id, machine_code, registered_at)"""
        with self._db_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT device_id, machine_code, registered_at FROM device_info LIMIT 1")
            row = cursor.fetchone()
            if row:
                return {
                    'device_id': row[0],
                    'machine_code': row[1],
                    'registered_at': row[2]
                }
            return None

    def init_mysql_db(self):
        """Initialize MySQL database tables（仅在云端存储启用时执行）。"""
        if not self._mysql_should_connect():
            logger.info("云端存储未启用，跳过 MySQL 初始化")
            return False

        if self._mysql_schema_ready:
            return True

        if self._mysql_initializing:
            return False

        if not pymysql:
            logger.warning("pymysql not installed, skipping MySQL init")
            return False
            
        if self.config_manager.get_network_mode() == 'Offline':
            logger.info("Network mode is Offline, skipping MySQL init")
            return False

        if time.time() < getattr(self, '_mysql_backoff_until', 0.0):
            # 退避期内不发起 TCP 连接，避免绕过 get_mysql_connection 的退避
            return False

        init_lock = getattr(self, '_mysql_init_lock', None)
        if init_lock is not None and not init_lock.acquire(blocking=False):
            return False
        self._mysql_initializing = True
        conn = None
        try:
            config = self.config_manager.get_mysql_config()
            # Connect to MySQL Server (without DB first) to create DB
            conn = pymysql.connect(
                host=config['host'],
                user=config['user'],
                password=config['password'],
                port=config['port'],
                connect_timeout=3
            )
            db_name_safe = str(config['database']).replace('`', '``')
            cursor = conn.cursor()
            cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{db_name_safe}`")
            conn.close()
            conn = None

            # Connect to specific DB
            conn = self.get_mysql_connection()
            if not conn:
                return False
            cursor = conn.cursor()

            # Device Info Table
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS device_info (
                device_id VARCHAR(36) PRIMARY KEY,
                machine_code VARCHAR(36) UNIQUE,
                model VARCHAR(100),
                location VARCHAR(100),
                registered_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                last_seen DATETIME DEFAULT CURRENT_TIMESTAMP,
                
                -- Extended Metadata (Using JSON for flexibility or separate columns)
                -- Let's use columns to match SQLite structure
                serial_number VARCHAR(100), manufacturer VARCHAR(100), production_date VARCHAR(50),
                ip_address VARCHAR(50), mac_address VARCHAR(50), network_interface VARCHAR(50),
                geo_coords VARCHAR(100), deployment_location VARCHAR(100), site_name VARCHAR(100), install_address TEXT,
                processor_info VARCHAR(200), memory_capacity VARCHAR(50), storage_info VARCHAR(200), expansion_slots VARCHAR(200),
                firmware_version VARCHAR(255), power_status VARCHAR(50), sensor_data TEXT, battery_status VARCHAR(100),
                device_type VARCHAR(50), department VARCHAR(100), maintenance_record TEXT, protocol_type VARCHAR(50),
                
                software_name VARCHAR(100), software_version VARCHAR(50), software_uuid VARCHAR(100), 
                software_description TEXT, software_vendor VARCHAR(100), os_compatibility VARCHAR(100), arch VARCHAR(20),
                license_type VARCHAR(50), copyright_info VARCHAR(200), eula_url VARCHAR(255),
                build_time VARCHAR(50), repo_url VARCHAR(255), checksum VARCHAR(100), install_path VARCHAR(255),
                pid VARCHAR(20), start_time VARCHAR(50), runtime_duration VARCHAR(50), resource_usage TEXT, run_status VARCHAR(50),
                vuln_scan_result TEXT, patch_level VARCHAR(50), digital_signature TEXT
            )
            ''')
            
            # Add columns if missing in MySQL (Simple check)
            try:
                cursor.execute("SHOW COLUMNS FROM device_info LIKE 'serial_number'")
                if not cursor.fetchone():
                    alter_sql = """
                    ALTER TABLE device_info
                    ADD COLUMN serial_number VARCHAR(100), ADD COLUMN manufacturer VARCHAR(100), ADD COLUMN production_date VARCHAR(50),
                    ADD COLUMN ip_address VARCHAR(50), ADD COLUMN mac_address VARCHAR(50), ADD COLUMN network_interface VARCHAR(50),
                    ADD COLUMN geo_coords VARCHAR(100), ADD COLUMN deployment_location VARCHAR(100), ADD COLUMN site_name VARCHAR(100), ADD COLUMN install_address TEXT,
                    ADD COLUMN processor_info VARCHAR(200), ADD COLUMN memory_capacity VARCHAR(50), ADD COLUMN storage_info VARCHAR(200), ADD COLUMN expansion_slots VARCHAR(200),
                    ADD COLUMN firmware_version VARCHAR(255), ADD COLUMN power_status VARCHAR(50), ADD COLUMN sensor_data TEXT, ADD COLUMN battery_status VARCHAR(100),
                    ADD COLUMN device_type VARCHAR(50), ADD COLUMN department VARCHAR(100), ADD COLUMN maintenance_record TEXT, ADD COLUMN protocol_type VARCHAR(50),
                    ADD COLUMN software_name VARCHAR(100), ADD COLUMN software_version VARCHAR(50), ADD COLUMN software_uuid VARCHAR(100),
                    ADD COLUMN software_description TEXT, ADD COLUMN software_vendor VARCHAR(100), ADD COLUMN os_compatibility VARCHAR(100), ADD COLUMN arch VARCHAR(20),
                    ADD COLUMN license_type VARCHAR(50), ADD COLUMN copyright_info VARCHAR(200), ADD COLUMN eula_url VARCHAR(255),
                    ADD COLUMN build_time VARCHAR(50), ADD COLUMN repo_url VARCHAR(255), ADD COLUMN checksum VARCHAR(100), ADD COLUMN install_path VARCHAR(255),
                    ADD COLUMN pid VARCHAR(20), ADD COLUMN start_time VARCHAR(50), ADD COLUMN runtime_duration VARCHAR(50), ADD COLUMN resource_usage TEXT, ADD COLUMN run_status VARCHAR(50),
                    ADD COLUMN vuln_scan_result TEXT, ADD COLUMN patch_level VARCHAR(50), ADD COLUMN digital_signature TEXT
                    """
                    cursor.execute(alter_sql)
                    
                # Check for business_mode and startup_mode
                cursor.execute("SHOW COLUMNS FROM device_info LIKE 'business_mode'")
                if not cursor.fetchone():
                    cursor.execute("ALTER TABLE device_info ADD COLUMN business_mode VARCHAR(50) DEFAULT 'Test', ADD COLUMN startup_mode VARCHAR(50) DEFAULT 'Sync', ADD COLUMN config_updated_at DOUBLE DEFAULT 0")

                # Ensure firmware_version is large enough
                cursor.execute("ALTER TABLE device_info MODIFY COLUMN firmware_version VARCHAR(255)")

            except Exception as e:
                logger.warning(f"Failed to alter MySQL table: {e}")

            # Register current device if not exists
            try:
                cursor.execute("INSERT IGNORE INTO device_info (device_id, machine_code, registered_at) VALUES (%s, %s, %s)",
                               (self.device_id, str(uuid.uuid1()), datetime.now()))
                conn.commit()
            except Exception as e:
                logger.error(f"Failed to register device in MySQL: {e}")

            # Attendance Record Table
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS attendance_records (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_name VARCHAR(100) NOT NULL,
                timestamp DATETIME,
                status VARCHAR(50),
                remark TEXT,
                device_id VARCHAR(36),
                sync_timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY unique_record (device_id, timestamp, user_name)
            )
            ''')

            # Access Control Record Table
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS access_records (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_name VARCHAR(100) NOT NULL,
                timestamp DATETIME,
                direction VARCHAR(10),
                status VARCHAR(50),
                remark TEXT,
                device_id VARCHAR(36),
                sync_timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY unique_access (device_id, timestamp, user_name)
            )
            ''')

            # System Log Table
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS system_logs (
                id INT AUTO_INCREMENT PRIMARY KEY,
                level VARCHAR(20),
                message TEXT,
                timestamp DATETIME,
                module VARCHAR(50),
                device_id VARCHAR(36),
                sync_timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                sync_uid VARCHAR(64) NULL,
                UNIQUE KEY uk_system_logs_sync_uid (sync_uid)
            )
            ''')

            # Admin Log Table
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS admin_logs (
                id INT AUTO_INCREMENT PRIMARY KEY,
                admin_name VARCHAR(100),
                action VARCHAR(100),
                target VARCHAR(100),
                details TEXT,
                sensitivity VARCHAR(20),
                timestamp DATETIME,
                device_id VARCHAR(36),
                sync_timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                sync_uid VARCHAR(64) NULL,
                UNIQUE KEY uk_admin_logs_sync_uid (sync_uid)
            )
            ''')

            # 日志幂等键迁移：可空列 + 唯一索引（存量历史行为 NULL，MySQL 唯一索引允许多个 NULL，绝不与旧行冲突）
            for _lt, _lidx in (('system_logs', 'uk_system_logs_sync_uid'), ('admin_logs', 'uk_admin_logs_sync_uid')):
                _uid_ok = self._ensure_mysql_log_uid(conn, _lt, index_name=_lidx)
                self._mysql_log_uid_caps[_lt] = (_uid_ok, time.time())
                try:
                    conn.commit()
                except Exception:
                    pass

            # Agent Reports Table (巡检日报)
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS agent_reports (
                id INT AUTO_INCREMENT PRIMARY KEY,
                report_date VARCHAR(20),
                title VARCHAR(255),
                content LONGTEXT,
                status VARCHAR(20) DEFAULT 'normal',
                summary TEXT,
                categories TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
            ''')
            try:
                cursor.execute("SHOW COLUMNS FROM agent_reports LIKE 'summary'")
                if not cursor.fetchone():
                    cursor.execute("ALTER TABLE agent_reports ADD COLUMN summary TEXT")
                cursor.execute("SHOW COLUMNS FROM agent_reports LIKE 'categories'")
                if not cursor.fetchone():
                    cursor.execute("ALTER TABLE agent_reports ADD COLUMN categories TEXT")
            except Exception as e:
                logger.warning(f"Failed to alter MySQL agent_reports table: {e}")

            # Notify Rules Table (通知订阅规则)
            cursor.execute('''
            CREATE TABLE IF NOT EXISTS notify_rules (
                id INT AUTO_INCREMENT PRIMARY KEY,
                event_type VARCHAR(50) UNIQUE,
                channels TEXT,
                enabled TINYINT DEFAULT 1,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME
            )
            ''')

            conn.commit()
            self._mysql_schema_ready = True
            self._mysql_backoff_until = 0.0
            logger.info("MySQL database initialized successfully", extra={'skip_db_log': True})
            return True
        except Exception as e:
            self._mysql_backoff_until = time.time() + max(5.0, float(self._mysql_probe_interval))
            logger.error(f"Failed to initialize MySQL: {e}", extra={'skip_db_log': True})
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
            self._mysql_initializing = False
            if init_lock is not None:
                with contextlib.suppress(Exception):
                    init_lock.release()

    def _start_mysql_prober(self):
        """启动后台线程：周期探测 MySQL，可达时清除退避，实现无阻塞自动重连。"""
        if not self._mysql_should_connect():
            return

        def _probe_loop():
            while True:
                time.sleep(self._mysql_probe_interval)
                try:
                    if self._mysql_reachable():
                        self._mysql_backoff_until = 0.0
                    else:
                        # 保持退避，前台请求继续快速回退，等待下一次探测
                        self._mysql_backoff_until = time.time() + self._mysql_probe_interval
                except Exception as e:
                    logger.debug(f"MySQL 后台探测异常: {e}")

        threading.Thread(target=_probe_loop, daemon=True, name='mysql-prober').start()

    def _mysql_reachable(self):
        """后台探测：尝试建立一次 MySQL 连接，成功返回 True（连接随即关闭）。"""
        if not pymysql:
            return False
        if not self._mysql_should_connect():
            return False
        if self.config_manager.get_network_mode() == 'Offline':
            return False
        config = self.config_manager.get_mysql_config()
        try:
            conn = pymysql.connect(
                host=config['host'],
                user=config['user'],
                password=config['password'],
                database=config['database'],
                port=config['port'],
                connect_timeout=3,
                cursorclass=pymysql.cursors.DictCursor
            )
            conn.close()
            return True
        except Exception:
            return False

    def get_mysql_connection(self):
        if not pymysql:
            return None
        if not self._mysql_should_connect():
            return None
        if self.config_manager.get_network_mode() == 'Offline':
            return None

        # 先判退避再补建表，避免 MySQL 不可达时 init_mysql_db 每次绕过退避阻塞 3 秒
        if time.time() < self._mysql_backoff_until:
            return None

        # 运行中把配置切到云端时，首次取连接主动补建表；单机模式不会走到这里
        if not self._mysql_schema_ready and not self._mysql_initializing:
            if not self.init_mysql_db():
                if time.time() < self._mysql_backoff_until:
                    return None
                # 建表未完成且未进长退避：给一个 5 秒短退避窗口，防每请求重复跑 DDL
                self._mysql_backoff_until = time.time() + 5.0
                return None

        config = self.config_manager.get_mysql_config()
        try:
            conn = pymysql.connect(
                host=config['host'],
                user=config['user'],
                password=config['password'],
                database=config['database'],
                port=config['port'],
                connect_timeout=3, # 短超时防止阻塞
                cursorclass=pymysql.cursors.DictCursor
            )
            self._mysql_backoff_until = 0.0
            return conn
        except Exception as e:
            logger.error(f"Failed to connect to MySQL: {e}", extra={'skip_db_log': True})
            # 失败后进入退避期，前台快速回退；后台线程会继续重试
            self._mysql_backoff_until = time.time() + self._mysql_probe_interval
            return None

    def _local_identity_ids(self):
        """本机各进程（云端 / 边缘 Kiosk）的身份 ID，不属于边缘终端。"""
        ids = {str(self.device_id or '').strip()}
        try:
            info = self.get_local_device_info() or {}
            ids.add(str(info.get('device_id') or '').strip())
        except Exception:
            pass
        for section in ('Kiosk', 'Sync'):
            try:
                value = (self.config_manager.get_section(section) or {}).get('device_id')
                ids.add(str(value or '').strip())
            except Exception:
                pass
        ids.discard('')
        return ids

    def get_all_devices(self):
        """已注册设备列表（不含本机身份行）。

        MySQL 只是可选后端：配置了且连通就用 MySQL，否则读本地 SQLite 的
        ``device_info``（默认路径）。单机部署不再因为“没配 MySQL”而看到空列表。

        ``device_info`` 可能同时存在云端进程和边缘进程留下的本机身份行；
        它们只用于同步/心跳/元数据，不是边缘终端，列表和在线统计都要排除。
        """
        local_ids = self._local_identity_ids()
        conn = self.get_mysql_connection() if pymysql else None
        if not conn:
            return self._get_local_devices()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT device_id, machine_code, last_seen, registered_at "
                    "FROM device_info ORDER BY last_seen DESC"
                )
                devices = cursor.fetchall()
            
            # Format as dict
            result = []
            now = datetime.now()
            for dev in devices:
                if str(dev.get('device_id') or '').strip() in local_ids:
                    continue
                last_seen = dev.get('last_seen')
                is_online = False
                if last_seen:
                    # If last seen within 90 seconds (allowing 60s sync interval + margin), consider online
                    diff = now - last_seen
                    if diff.total_seconds() < 90:
                        is_online = True
                        
                result.append({
                    'device_id': dev.get('device_id'),
                    'machine_code': dev.get('machine_code'),
                    'last_seen': last_seen,
                    'registered_at': dev.get('registered_at'),
                    'is_online': is_online
                })
            return result
        except Exception as e:
            logger.error(f"Failed to get devices from MySQL: {e}")
            return []
        finally:
            conn.close()

    # ---- 已注册设备（本地库） -------------------------------------------
    def _get_local_devices(self):
        """读本地 SQLite 的 device_info 作为已注册设备列表（不含本机身份行）。"""
        local_ids = self._local_identity_ids()
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path, timeout=10)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT device_id, machine_code, last_seen, registered_at, uid "
                "FROM device_info ORDER BY COALESCE(last_seen, registered_at) DESC"
            ).fetchall()
            conn.close()
        except Exception as e:
            logger.error(f"Failed to get local devices: {e}")
            return []
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
        now = datetime.now()
        result = []
        for row in rows:
            device_id = row['device_id']
            if not device_id:
                continue
            # 本机身份行只用于同步/元数据，不算一台已注册的边缘终端
            if device_id in local_ids:
                continue
            last_seen = row['last_seen']
            is_online = False
            if last_seen:
                try:
                    ts = datetime.strptime(str(last_seen), '%Y-%m-%d %H:%M:%S')
                    is_online = (now - ts).total_seconds() < 90
                except Exception:
                    is_online = False
            result.append({
                'device_id': device_id,
                'machine_code': row['machine_code'],
                'last_seen': last_seen,
                'registered_at': row['registered_at'],
                'uid': row['uid'],
                'is_online': is_online,
            })
        return result

    def register_device(self, device_id, machine_code='', uid='', last_seen=None, ip=''):
        """登记/更新已注册设备（写本地库，不依赖 MySQL）。"""
        device_id = (device_id or '').strip()
        if not device_id:
            return False
        stamp = last_seen or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path, timeout=10)
            conn.execute(
                "INSERT INTO device_info (device_id, machine_code, uid, last_seen, ip_address, registered_at) "
                "VALUES (?, ?, ?, ?, ?, COALESCE((SELECT registered_at FROM device_info WHERE device_id=?), CURRENT_TIMESTAMP)) "
                "ON CONFLICT(device_id) DO UPDATE SET "
                "machine_code=COALESCE(NULLIF(excluded.machine_code, ''), device_info.machine_code), "
                "uid=COALESCE(NULLIF(excluded.uid, ''), device_info.uid), "
                "ip_address=COALESCE(NULLIF(excluded.ip_address, ''), device_info.ip_address), "
                "last_seen=excluded.last_seen",
                (device_id, machine_code or None, uid or None, stamp, ip or None, device_id),
            )
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            logger.error(f"Failed to register device: {e}")
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def touch_device(self, device_id, last_seen=None, ip=''):
        """刷新设备最后在线时间（顺带记录上报 IP）；设备尚未登记时自动登记。"""
        return self.register_device(device_id, last_seen=last_seen, ip=ip)

    def add_sync_record(self, device_id, event_type, payload):
        """把边缘同步事件投影成记录查询里的行（幂等由 sync_inbox 保证）。"""
        payload = payload or {}
        user_name = str(payload.get('subject') or '未注册人员')
        passed = bool(payload.get('passed'))
        detail = str(payload.get('detail') or '')
        ts = payload.get('ts')
        try:
            stamp = datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M:%S')
        except (TypeError, ValueError):
            stamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        device_id = (device_id or str(payload.get('device_id') or '')).strip()
        table = 'attendance_records' if str(event_type) == 'attendance' else 'access_records'
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path, timeout=10)
            if table == 'attendance_records':
                conn.execute(
                    "INSERT INTO attendance_records (user_name, status, timestamp, device_id, sync_status, remarks) "
                    "VALUES (?, ?, ?, ?, 'synced', ?)",
                    (user_name, 'Normal' if passed else 'Abnormal', stamp, device_id, detail),
                )
            else:
                conn.execute(
                    "INSERT INTO access_records (user_name, direction, status, timestamp, device_id, sync_status, remarks) "
                    "VALUES (?, ?, ?, ?, ?, 'synced', ?)",
                    (user_name, 'In', 'Allowed' if passed else 'Denied', stamp, device_id, detail),
                )
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            logger.error(f"Failed to project sync record: {e}")
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def get_statistics(self, start_date=None, end_date=None, device_id=None):
        """Aggregate statistics for dashboard with optional date and device filtering"""
        from datetime import datetime, timedelta
        
        # Default to today if no date provided for trend charts, 
        # but for totals we usually count everything unless specified.
        # Actually, user stats are current state (snapshot), record stats are historical.
        
        stats = {
            'user': {},
            'attendance': {},
            'access': {},
            'system': {}
        }
        
        # User Stats (Snapshot, not affected by date range usually, unless we track registration date)
        # But user requested to fix the counting logic for 'all' groups.
        all_users = getattr(self, 'database', {})
        
        # If device_id is provided, filter all_users
        if device_id and device_id != 'all':
            filtered_users = {}
            for name, faces in all_users.items():
                if not isinstance(faces, list):
                    faces = [faces]
                # Check if any face belongs to the device
                if any(f.get('device_id') == device_id for f in faces):
                    filtered_users[name] = faces
            all_users = filtered_users

        stats['user']['total'] = len(all_users)
        
        # Fix: 'all' means both attendance and access
        def check_group(user_data, group_name):
            if not isinstance(user_data, dict):
                # If it's a list (from filtered_users or newer schema), check all faces
                if isinstance(user_data, list):
                    return any(f.get('groups', 'all') == 'all' or group_name in f.get('groups', 'all').split(',') for f in user_data)
                return True # Legacy data is 'all'
            groups = user_data.get('groups', 'all')
            return groups == 'all' or group_name in groups.split(',')

        stats['user']['attendance'] = sum(1 for u in all_users.values() if check_group(u, 'attendance'))
        stats['user']['access'] = sum(1 for u in all_users.values() if check_group(u, 'access'))
        
        # For has_image, we need to pass device_id if it's set
        if device_id and device_id != 'all':
            has_image_count = sum(1 for n in all_users.keys() if self.check_face_image_exists(n, device_id))
        else:
            has_image_count = sum(1 for n in all_users.keys() if self.check_face_image_exists(n))
            
        stats['user']['has_image'] = has_image_count
        stats['user']['missing_image'] = stats['user']['total'] - has_image_count
        
        # Helper for date filtering in SQL
        date_filter_sql = ""
        params = []
        
        conn = None
        use_mysql = False
        if pymysql:
            conn = self.get_mysql_connection()
            if conn:
                use_mysql = True
                
        if not use_mysql:
            conn = sqlite3.connect(self.sqlite_path)
            
        cursor = conn.cursor()
        
        conditions = []
        if start_date and end_date:
            conditions.append("timestamp BETWEEN %s AND %s" if use_mysql else "timestamp BETWEEN ? AND ?")
            params.extend([start_date, end_date])
        elif start_date:
            conditions.append("timestamp >= %s" if use_mysql else "timestamp >= ?")
            params.append(start_date)
            
        if device_id and device_id != 'all':
            conditions.append("device_id = %s" if use_mysql else "device_id = ?")
            params.append(device_id)
            
        if conditions:
            date_filter_sql = " WHERE " + " AND ".join(conditions)

        # Helper for trend date filtering
        def get_trend_where_clause(date_condition, date_val):
            trend_conditions = [date_condition]
            trend_params = [date_val]
            if device_id and device_id != 'all':
                trend_conditions.append("device_id = %s" if use_mysql else "device_id = ?")
                trend_params.append(device_id)
            return " WHERE " + " AND ".join(trend_conditions), trend_params

        # Attendance Stats
        try:
            
            # Daily Attendance Count (Trend)
            # If date range provided, use it. Else default to last 7 days.
            if start_date and end_date:
                 # Generate list of dates in range
                 s = datetime.strptime(start_date, '%Y-%m-%d %H:%M:%S')
                 e = datetime.strptime(end_date, '%Y-%m-%d %H:%M:%S')
                 delta = e - s
                 
                 # If range > 31 days (like a year), group by month
                 if delta.days > 31:
                     # Generate months list
                     dates = []
                     curr = s
                     while curr <= e:
                         dates.append(curr.strftime('%Y-%m'))
                         # Move to next month
                         if curr.month == 12:
                             curr = curr.replace(year=curr.year + 1, month=1, day=1)
                         else:
                             curr = curr.replace(month=curr.month + 1, day=1)
                             
                     daily_counts = []
                     for date_str in dates:
                         if use_mysql:
                             where_sql, trend_params = get_trend_where_clause("DATE_FORMAT(timestamp, '%%Y-%%m') = %s", date_str)
                             cursor.execute(f"SELECT COUNT(*) FROM attendance_records {where_sql}", trend_params)
                         else:
                             where_sql, trend_params = get_trend_where_clause("strftime('%Y-%m', timestamp) = ?", date_str)
                             cursor.execute(f"SELECT COUNT(*) FROM attendance_records {where_sql}", trend_params)
                         row = cursor.fetchone()
                         val = list(row.values())[0] if use_mysql and isinstance(row, dict) and row else (row[0] if row else 0)
                         daily_counts.append(val)
                     stats['attendance']['daily_trend'] = {'dates': dates, 'counts': daily_counts}
                     
                 else:
                     dates = [(s + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(delta.days + 1)]
                     daily_counts = []
                     for date in dates:
                         if use_mysql:
                             where_sql, trend_params = get_trend_where_clause("DATE(timestamp) = %s", date)
                             cursor.execute(f"SELECT COUNT(*) FROM attendance_records {where_sql}", trend_params)
                         else:
                             where_sql, trend_params = get_trend_where_clause("date(timestamp) = ?", date)
                             cursor.execute(f"SELECT COUNT(*) FROM attendance_records {where_sql}", trend_params)
                         row = cursor.fetchone()
                         val = list(row.values())[0] if use_mysql and isinstance(row, dict) and row else (row[0] if row else 0)
                         daily_counts.append(val)
                     stats['attendance']['daily_trend'] = {'dates': dates, 'counts': daily_counts}
            else:
                 today = datetime.now().date()
                 dates = [(today - timedelta(days=i)).strftime('%Y-%m-%d') for i in range(6, -1, -1)]
                 
                 daily_counts = []
                 for date in dates:
                     if use_mysql:
                         where_sql, trend_params = get_trend_where_clause("DATE(timestamp) = %s", date)
                         cursor.execute(f"SELECT COUNT(*) FROM attendance_records {where_sql}", trend_params)
                     else:
                         where_sql, trend_params = get_trend_where_clause("date(timestamp) = ?", date)
                         cursor.execute(f"SELECT COUNT(*) FROM attendance_records {where_sql}", trend_params)
                     row = cursor.fetchone()
                     val = list(row.values())[0] if use_mysql and isinstance(row, dict) and row else (row[0] if row else 0)
                     daily_counts.append(val)
                 stats['attendance']['daily_trend'] = {'dates': dates, 'counts': daily_counts}

            # Access Stats with Filter
            cursor.execute(f"SELECT COUNT(*) FROM access_records {date_filter_sql}", params)
            row = cursor.fetchone()
            stats['access']['total_pass'] = list(row.values())[0] if use_mysql and isinstance(row, dict) and row else (row[0] if row else 0)

            # Access Status Distribution
            if date_filter_sql:
                 cursor.execute(f"SELECT status, COUNT(*) FROM access_records {date_filter_sql} GROUP BY status", params)
            else:
                 cursor.execute("SELECT status, COUNT(*) FROM access_records GROUP BY status")

            if use_mysql and isinstance(cursor, pymysql.cursors.DictCursor):
                access_status = {list(r.values())[0]: list(r.values())[1] for r in cursor.fetchall()}
            else:
                access_status = dict(cursor.fetchall())
                
            stats['access']['allowed'] = access_status.get('Allowed', 0)
            stats['access']['denied'] = access_status.get('Denied', 0) + access_status.get('Denied-Blacklist', 0)

            # System Stats
            system_conditions = ["level='ERROR'"]
            if start_date and end_date:
                system_conditions.append("timestamp BETWEEN %s AND %s" if use_mysql else "timestamp BETWEEN ? AND ?")
            elif start_date:
                system_conditions.append("timestamp >= %s" if use_mysql else "timestamp >= ?")
                
            if device_id and device_id != 'all':
                system_conditions.append("device_id = %s" if use_mysql else "device_id = ?")
                
            system_where = " WHERE " + " AND ".join(system_conditions)
            cursor.execute(f"SELECT COUNT(*) FROM system_logs {system_where}", params)
            
            row = cursor.fetchone()
            stats['system']['error_count'] = list(row.values())[0] if use_mysql and isinstance(row, dict) and row else (row[0] if row else 0)
            
            conn.close()
        except Exception as e:
            logger.error(f"Stats aggregation failed: {e}")
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

        return stats

    def delete_device(self, device_id):
        """解绑设备：MySQL（若启用）与本地 device_info 都要删。"""
        ok = False
        conn = self.get_mysql_connection() if pymysql else None
        if conn:
            try:
                with conn.cursor() as cursor:
                    cursor.execute("DELETE FROM device_info WHERE device_id = %s", (device_id,))
                conn.commit()
                ok = True
            except Exception as e:
                logger.error(f"Failed to delete device from MySQL: {e}")
            finally:
                conn.close()
        try:
            local = sqlite3.connect(self.sqlite_path, timeout=10)
            cur = local.execute("DELETE FROM device_info WHERE device_id = ?", (device_id,))
            local.commit()
            local.close()
            ok = ok or bool(cur.rowcount)
        except Exception as e:
            logger.error(f"Failed to delete local device: {e}")
        return ok

    def _database_backend(self):
        """当前选定的数据库后端；由「设置 → 数据库」决定，不做运行时猜测。"""
        try:
            return self.config_manager.get_database_backend()
        except Exception:
            return 'sqlite'

    def get_device_details(self, device_id):
        """设备详情：按配置选定的后端读取，不跨后端回退。

        选了 MySQL 却连不上，属于整个后台不可用，这里只记错误并返回 None；
        选 SQLite（默认）则直接读本地库。
        """
        if self._database_backend() == 'mysql':
            if not pymysql:
                logger.error("数据库后端配置为 MySQL，但缺少 pymysql 依赖")
                return None
            conn = self.get_mysql_connection()
            if not conn:
                logger.error("数据库后端配置为 MySQL，但连接失败")
                return None
            try:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT * FROM device_info WHERE device_id = %s", (device_id,))
                    return cursor.fetchone()
            except Exception as e:
                logger.error(f"Failed to get device details from MySQL: {e}")
                return None
            finally:
                conn.close()
        return self._get_local_device_details(device_id)

    def _get_local_device_details(self, device_id):
        """本地 device_info + 云端准入记录拼出详情字段，缺的字段由前端显示为空。"""
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path, timeout=10)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM device_info WHERE device_id = ?", (device_id,)
            ).fetchone()
            conn.close()
        except Exception as e:
            logger.error(f"Failed to get local device details: {e}")
            return None
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
        if not row:
            return None
        details = dict(row)
        details.setdefault('business_mode', None)
        details.setdefault('startup_mode', None)
        details['device_id'] = details.get('device_id') or device_id
        details['business_mode'] = details.get('business_mode') or 'Test'
        details['startup_mode'] = details.get('startup_mode') or 'Sync'
        # 云端准入记录里的稳定 UID / 状态 / 最后请求时间，补进详情
        try:
            from web_admin import cloud_devices
            record = cloud_devices.get(device_id) or cloud_devices.get(details.get('uid') or '')
            if record:
                details['uid'] = details.get('uid') or record.get('uid')
                details['last_seen'] = details.get('last_seen') or record.get('last_seen')
                details['machine_code'] = details.get('machine_code') or record.get('board')
                details.setdefault('status', record.get('status'))
        except Exception as exc:
            logger.debug(f"补充云端准入记录失败: {exc}")
        return details

    def update_device_config(self, device_id, business_mode, startup_mode, updated_at):
        """写设备配置：只写配置选定的后端（mysql 或 sqlite），不跨后端回退。"""
        if self._database_backend() == 'mysql':
            if not pymysql:
                logger.error("数据库后端配置为 MySQL，但缺少 pymysql 依赖")
                return False
            conn = self.get_mysql_connection()
            if not conn:
                logger.error("数据库后端配置为 MySQL，但连接失败")
                return False
            try:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "UPDATE device_info SET business_mode=%s, startup_mode=%s, config_updated_at=%s WHERE device_id=%s",
                        (business_mode, startup_mode, updated_at, device_id),
                    )
                    conn.commit()
                    return True
            except Exception as e:
                logger.error(f"Error updating device config: {e}")
                return False
            finally:
                conn.close()
        try:
            conn = sqlite3.connect(self.sqlite_path, timeout=10)
            cur = conn.execute(
                "UPDATE device_info SET business_mode=?, startup_mode=?, config_updated_at=? WHERE device_id=?",
                (business_mode, startup_mode, updated_at, device_id),
            )
            conn.commit()
            changed = cur.rowcount
            conn.close()
            return bool(changed)
        except Exception as e:
            logger.error(f"Error updating local device config: {e}")
            return False

    def set_device_hardware(self, device_id, hardware: dict):
        """登记设备的采集硬件（模态可用性页维护），写当前选定的后端。"""
        blob = json.dumps(hardware or {}, ensure_ascii=False)
        if self._database_backend() == 'mysql':
            conn = self.get_mysql_connection()
            if not conn:
                return False
            try:
                with conn.cursor() as cursor:
                    cursor.execute("UPDATE device_info SET hardware_info=%s WHERE device_id=%s",
                                   (blob, device_id))
                    conn.commit()
                    return True
            except Exception as e:
                logger.error(f"Error saving device hardware: {e}")
                return False
            finally:
                conn.close()
        try:
            conn = sqlite3.connect(self.sqlite_path, timeout=10)
            cur = conn.execute("UPDATE device_info SET hardware_info=? WHERE device_id=?",
                               (blob, device_id))
            conn.commit()
            changed = cur.rowcount
            conn.close()
            return bool(changed)
        except Exception as e:
            logger.error(f"Error saving local device hardware: {e}")
            return False

    def get_device_hardware(self, device_id):
        details = self.get_device_details(device_id) or {}
        raw = details.get('hardware_info') if isinstance(details, dict) else None
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def collect_system_info(self):
        """Collect dynamic system information"""
        info = {}
        try:
            # Basic OS Info
            info['os_compatibility'] = f"{platform.system()} {platform.release()}"[:100]
            info['arch'] = platform.machine()[:20]
            info['firmware_version'] = str(platform.version())[:255]
            
            # Hardware
            info['processor_info'] = str(platform.processor())[:200]
            if psutil:
                mem = psutil.virtual_memory()
                info['memory_capacity'] = f"{mem.total / (1024**3):.2f} GB"
                info['storage_info'] = f"{psutil.disk_usage('/').total / (1024**3):.2f} GB"
                
                # Network
                info['network_interface'] = 'Unknown'
                addrs = psutil.net_if_addrs()
                for interface, snics in addrs.items():
                    for snic in snics:
                        if snic.family == socket.AF_INET:
                            info['ip_address'] = snic.address
                            info['network_interface'] = interface
                        if snic.family == psutil.AF_LINK:
                            info['mac_address'] = snic.address
                            
                # Runtime
                info['pid'] = str(os.getpid())
                p = psutil.Process(os.getpid())
                info['start_time'] = datetime.fromtimestamp(p.create_time()).strftime('%Y-%m-%d %H:%M:%S')
                info['runtime_duration'] = str(datetime.now() - datetime.fromtimestamp(p.create_time()))
                info['resource_usage'] = f"CPU: {psutil.cpu_percent()}%, MEM: {mem.percent}%"
                info['run_status'] = p.status()
                info['power_status'] = "AC" if psutil.sensors_battery() is None else f"Battery: {psutil.sensors_battery().percent}%"
                
        except Exception as e:
            logger.error(f"Failed to collect system info: {e}")
            
        return info

    def sync_device_info(self, metadata_path=None):
        """Sync full device metadata to MySQL"""
        # 1. Load static metadata from yaml if exists, otherwise create template
        static_info = {}
        if metadata_path:
            if not os.path.exists(metadata_path):
                try:
                    # Create a template metadata.yaml
                    template_content = f"""# Device Metadata Configuration
# This file provides static information about the device.
# It will be merged with dynamically collected system information.
# Any dynamically collected information (like IP, MAC, OS) will be overwritten by values here if provided.
# Leave empty (e.g., field: "") if you do not want to override or provide a value.

# 1. Basic Info (基础信息)
model: ""
serial_number: ""
manufacturer: ""
production_date: ""

# 2. Network Configuration (网络配置 - usually auto-collected, but can be overridden)
# ip_address: ""
# mac_address: ""
# network_interface: ""
protocol_type: ""

# 3. Device Location (设备位置)
location: ""
deployment_location: ""
site_name: ""
install_address: ""
geo_coords: ""

# 4. Hardware Specifications (硬件规格 - usually auto-collected, but can be overridden)
# processor_info: ""
# memory_capacity: ""
# storage_info: ""
expansion_slots: ""

# 5. Running Status & Other (运行状态及其他)
device_type: ""
department: ""
power_status: ""
battery_status: ""
sensor_data: ""
maintenance_record: ""
vuln_scan_result: ""
patch_level: ""
digital_signature: ""

# 6. Software Information (软件信息)
software_name: "ArcFace Edge"
software_version: "{CURRENT_VERSION.tag}"
software_vendor: "BioGuard"
software_description: "Edge Facial Recognition Client"
software_uuid: ""
license_type: ""
copyright_info: ""
eula_url: ""
build_time: ""
repo_url: ""
checksum: ""
install_path: ""
"""
                    with open(metadata_path, 'w', encoding='utf-8') as f:
                        f.write(template_content)
                    logger.info(f"Created default metadata.yaml at {metadata_path}")
                except Exception as e:
                    logger.error(f"Failed to create template metadata.yaml: {e}")

            if os.path.exists(metadata_path):
                try:
                    import yaml
                    with open(metadata_path, 'r', encoding='utf-8') as f:
                        static_info = yaml.safe_load(f) or {}
                except Exception as e:
                    logger.error(f"Failed to load metadata.yaml: {e}")
                
        # 2. Collect dynamic info
        dynamic_info = self.collect_system_info()
        
        # 3. Merge info (Static > Dynamic)
        info = {**dynamic_info, **static_info}
        # 版本号以 version.py 的 CURRENT_VERSION 为准，忽略 metadata.yaml 中的过时值
        info['software_version'] = CURRENT_VERSION.tag
        
        # 4. Update Local SQLite
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            
            # Build UPDATE query dynamically based on available keys
            # We map keys to DB columns. 
            # Note: yaml keys should match db columns or be mapped here.
            # Assuming 1-to-1 mapping for simplicity + snake_case
            
            columns = [
                'serial_number', 'manufacturer', 'production_date',
                'ip_address', 'mac_address', 'network_interface',
                'geo_coords', 'deployment_location', 'site_name', 'install_address',
                'processor_info', 'memory_capacity', 'storage_info', 'expansion_slots',
                'firmware_version', 'power_status', 'sensor_data', 'battery_status',
                'device_type', 'department', 'maintenance_record', 'protocol_type',
                'software_name', 'software_version', 'software_uuid', 'software_description', 'software_vendor',
                'os_compatibility', 'arch', 'license_type', 'copyright_info', 'eula_url',
                'build_time', 'repo_url', 'checksum', 'install_path',
                'pid', 'start_time', 'runtime_duration', 'resource_usage', 'run_status',
                'vuln_scan_result', 'patch_level', 'digital_signature'
            ]
            
            update_fields = []
            values = []
            for col in columns:
                if col in info:
                    update_fields.append(f"{col} = ?")
                    values.append(str(info[col]))
            
            if update_fields:
                sql = f"UPDATE device_info SET {', '.join(update_fields)} WHERE device_id = ?"
                values.append(self.device_id)
                cursor.execute(sql, values)
                conn.commit()
                logger.info("Updated local device metadata")
                
            conn.close()
        except Exception as e:
            logger.error(f"Failed to update local device info: {e}")
            
        # 5. Sync to MySQL
        if not pymysql:
            return

        mysql_conn = self.get_mysql_connection()
        if not mysql_conn:
            return
            
        try:
            # We need to update the same columns in MySQL
            # First, check if device exists in MySQL (it should, from init)
            with mysql_conn.cursor() as cursor:
                # Use same logic as SQLite update
                update_fields_mysql = []
                values_mysql = []
                for col in columns:
                    if col in info:
                        update_fields_mysql.append(f"{col} = %s")
                        values_mysql.append(str(info[col]))
                
                if update_fields_mysql:
                    sql = f"UPDATE device_info SET {', '.join(update_fields_mysql)} WHERE device_id = %s"
                    values_mysql.append(self.device_id)
                    cursor.execute(sql, values_mysql)
                    mysql_conn.commit()
                    logger.info("Synced device metadata to Cloud MySQL")
                    
        except Exception as e:
            logger.error(f"Failed to sync device info to MySQL: {e}")
        finally:
            mysql_conn.close()

    def get_local_device_info(self):
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM device_info LIMIT 1")
            row = cursor.fetchone()
            conn.close()
            if row:
                return {'device_id': row[0], 'machine_code': row[1], 'model': row[2], 'location': row[3], 'registered_at': row[4]}
            return None
        except Exception as e:
            logger.error(f"Failed to get local device info: {e}")
            return None
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def start_sync_service(self):
        """Start background synchronization thread"""
        self.sync_running = True
        self.sync_thread = threading.Thread(target=self._sync_loop, daemon=True)
        self.sync_thread.start()
        logger.info("Sync service started")

    def stop_sync_service(self):
        """Stop background sync"""
        self.sync_running = False
        if hasattr(self, 'sync_thread'):
            self.sync_thread.join(timeout=1)

    def _sync_loop(self):
        """Background sync loop"""
        while self.sync_running:
            try:
                # 离线/单机模式同样按周期清理本地日志，不依赖 MySQL 可用性
                if time.time() - getattr(self, '_last_log_maintenance_ts', 0.0) >= self._log_maintenance_settings()['cleanup_interval_hours'] * 3600:
                    self.run_log_maintenance(force=True)
                # Check interval
                interval = self.config_manager.get_sync_interval()
                
                if interval > 0:
                    self.sync_data()
                    time.sleep(interval)
                else:
                    # Real-time mode: just keep heartbeat alive periodically (e.g., every 60s)
                    # Data sync is triggered by events.
                    # But we still need to sync device info or heartbeat.
                    self.sync_data() # This also updates heartbeat
                    time.sleep(60) 
                    
            except Exception as e:
                logger.error(f"Sync loop error: {e}")
                time.sleep(30)

    def sync_data_now(self):
        """Manual sync trigger（如实返回同步结果，绝不假报成功）"""
        try:
            ok = bool(self.sync_data())
            if not ok and not getattr(self, '_last_sync_message', ''):
                self._last_sync_message = '同步未完成：云端 MySQL 未就绪或已有同步任务在执行'
            return ok
        except Exception as e:
            logger.error(f"Manual sync failed: {e}", extra={'skip_db_log': True})
            self._last_sync_message = f'同步异常：{str(e)[:160]}'
            return False

    def _compute_log_sync_uid(self, table, row_id, device_id, content_fields):
        """确定性幂等键：同一节点同一本地行 ID 重试哈希恒定，不同本地行（即使内容相同）哈希必不同。"""
        dev = str(device_id or getattr(self, 'device_id', '') or 'unknown')
        raw = json.dumps(list(content_fields), ensure_ascii=False, default=str, separators=(',', ':'))
        digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]
        material = f'caos-log-uid-v1|{table}|{dev}|{int(row_id)}|{digest}'.encode('utf-8')
        return hashlib.sha256(material).hexdigest()

    def _ensure_mysql_log_uid(self, mysql_conn, table, index_name=None, ttl_fail=600.0):
        """确保 MySQL 日志表具备 sync_uid 列和唯一索引；权限不足/失败返回 False 并缓存退避，由调用方降级。

        唯一索引是幂等成立的必要条件（仅有列而没有 UNIQUE 索引时 INSERT IGNORE 不会去重），
        因此列存在但唯一索引创建失败时同样返回 False，绝不走假幂等。
        """
        if table not in ('system_logs', 'admin_logs'):
            return False
        index_name = index_name or f'uk_{table}_sync_uid'
        if not isinstance(index_name, str) or not index_name.replace('_', '').isalnum():
            return False
        now_ts = time.time()
        caps = getattr(self, '_mysql_log_uid_caps', None)
        if caps is None:
            caps = self._mysql_log_uid_caps = {}
        cached = caps.get(table)
        if cached:
            ok_prev, ts_prev = cached
            if ok_prev or (now_ts - ts_prev) < ttl_fail:
                return bool(ok_prev)

        try:
            with mysql_conn.cursor(pymysql.cursors.DictCursor) as cur:
                cur.execute(f"SHOW COLUMNS FROM {table} LIKE 'sync_uid'")
                has_col = bool(cur.fetchone())
                if not has_col:
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN sync_uid VARCHAR(64) NULL")

                cur.execute(f"SHOW INDEX FROM {table} WHERE Column_name = 'sync_uid'")
                idx_rows = cur.fetchall() or []
                has_unique = False
                for r in idx_rows:
                    if isinstance(r, dict):
                        if int(r.get('Non_unique', 1) or 0) == 0:
                            has_unique = True
                            break
                    elif r:
                        has_unique = True
                        break
                if not has_unique:
                    cur.execute(f"ALTER TABLE {table} ADD UNIQUE INDEX {index_name} (sync_uid)")

            try:
                mysql_conn.commit()
            except Exception:
                pass
            caps[table] = (True, now_ts)
            return True
        except Exception as exc:
            try:
                mysql_conn.rollback()
            except Exception:
                pass
            caps[table] = (False, now_ts)
            logger.warning(
                f"MySQL {table} sync_uid 幂等索引不可用（降级为普通插入，不影响同步）: {exc}",
                extra={'skip_db_log': True},
            )
            return False

    @_serialized_sync
    def sync_data(self):
        """Sync pending records from SQLite to MySQL（返回 True 表示实际完成同步）"""
        if not pymysql:
            self._last_sync_message = '缺少 pymysql 依赖，无法同步到 MySQL'
            return False

        mysql_conn = self.get_mysql_connection()
        if not mysql_conn:
            self._last_sync_message = '无法连接云端 MySQL（未启用云端库、离线模式或连接退避中）；本地数据已保存在 SQLite'
            return False

        sqlite_conn = sqlite3.connect(self.sqlite_path)
        # Use Row factory to access columns by name if needed, but fetchall returns tuples by default
        sqlite_cursor = sqlite_conn.cursor()
        
        try:
            try:
                batch_size = int((self.config_manager.get_section('Sync') or {}).get('batch_size') or 500)
            except Exception:
                batch_size = 500
            batch_size = max(10, min(5000, batch_size))
            # 单次同步每表最多排空的批数（默认 20 批）：单批大小仍受 batch_size 约束，
            # 防止瞬时大积压拖垮多个同步周期，同时避免单次调用无限循环。
            try:
                max_batches = int((self.config_manager.get_section('Sync') or {}).get('max_batches_per_run') or 20)
            except Exception:
                max_batches = 20
            max_batches = max(1, min(100, max_batches))

            for _batch in range(max_batches):
                # Sync Attendance
                sqlite_cursor.execute(f"SELECT id, user_name, timestamp, status, remarks, device_id FROM attendance_records WHERE sync_status='pending' ORDER BY id ASC LIMIT {batch_size}")
                rows = sqlite_cursor.fetchall()
                if not rows:
                    break
                if rows:
                    with mysql_conn.cursor() as cursor:
                        for row in rows:
                            sql = "INSERT IGNORE INTO attendance_records (user_name, timestamp, status, remark, device_id) VALUES (%s, %s, %s, %s, %s)"
                            cursor.execute(sql, (row[1], row[2], row[3], row[4], row[5]))
                        mysql_conn.commit()
                
                    # Update status in SQLite
                    ids = [row[0] for row in rows]
                    sqlite_cursor.execute(f"UPDATE attendance_records SET sync_status='synced', sync_timestamp=? WHERE id IN ({','.join(['?']*len(ids))})",
                                          (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), *ids))
                    sqlite_conn.commit()
                    logger.info(f"Synced {len(rows)} attendance records", extra={'skip_db_log': True})

            for _batch in range(max_batches):
                # Sync Access
                sqlite_cursor.execute(f"SELECT id, user_name, timestamp, direction, status, remarks, device_id FROM access_records WHERE sync_status='pending' ORDER BY id ASC LIMIT {batch_size}")
                rows = sqlite_cursor.fetchall()
                if not rows:
                    break
                if rows:
                    with mysql_conn.cursor() as cursor:
                        for row in rows:
                            sql = "INSERT IGNORE INTO access_records (user_name, timestamp, direction, status, remark, device_id) VALUES (%s, %s, %s, %s, %s, %s)"
                            cursor.execute(sql, (row[1], row[2], row[3], row[4], row[5], row[6]))
                        mysql_conn.commit()
                
                    ids = [row[0] for row in rows]
                    sqlite_cursor.execute(f"UPDATE access_records SET sync_status='synced', sync_timestamp=? WHERE id IN ({','.join(['?']*len(ids))})",
                                          (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), *ids))
                    sqlite_conn.commit()
                    logger.info(f"Synced {len(rows)} access records", extra={'skip_db_log': True})

            _sys_uid_ok = self._ensure_mysql_log_uid(mysql_conn, 'system_logs')
            for _batch in range(max_batches):
                # Sync Logs
                sqlite_cursor.execute(f"SELECT id, level, message, timestamp, module, device_id FROM system_logs WHERE sync_status='pending' ORDER BY id ASC LIMIT {batch_size}")
                rows = sqlite_cursor.fetchall()
                if not rows:
                    break
                if rows:
                    with mysql_conn.cursor() as cursor:
                        for row in rows:
                            if _sys_uid_ok:
                                sql = "INSERT IGNORE INTO system_logs (level, message, timestamp, module, device_id, sync_uid) VALUES (%s, %s, %s, %s, %s, %s)"
                                uid = self._compute_log_sync_uid('system_logs', row[0], row[5], row[1:5])
                                cursor.execute(sql, (row[1], row[2], row[3], row[4], row[5], uid))
                            else:
                                sql = "INSERT INTO system_logs (level, message, timestamp, module, device_id) VALUES (%s, %s, %s, %s, %s)"
                                cursor.execute(sql, (row[1], row[2], row[3], row[4], row[5]))
                        mysql_conn.commit()
                
                    ids = [row[0] for row in rows]
                    sqlite_cursor.execute(f"UPDATE system_logs SET sync_status='synced', sync_timestamp=? WHERE id IN ({','.join(['?']*len(ids))})",
                                          (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), *ids))
                    sqlite_conn.commit()
                    logger.info(f"Synced {len(rows)} system logs", extra={'skip_db_log': True})

            _adm_uid_ok = self._ensure_mysql_log_uid(mysql_conn, 'admin_logs')
            for _batch in range(max_batches):
                # Sync Admin Logs
                sqlite_cursor.execute(f"SELECT id, admin_name, action, target, details, sensitivity, timestamp, device_id FROM admin_logs WHERE sync_status='pending' ORDER BY id ASC LIMIT {batch_size}")
                rows = sqlite_cursor.fetchall()
                if not rows:
                    break
                if rows:
                    with mysql_conn.cursor() as cursor:
                        for row in rows:
                            if _adm_uid_ok:
                                sql = "INSERT IGNORE INTO admin_logs (admin_name, action, target, details, sensitivity, timestamp, device_id, sync_uid) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
                                uid = self._compute_log_sync_uid('admin_logs', row[0], row[7], row[1:7])
                                cursor.execute(sql, (row[1], row[2], row[3], row[4], row[5], row[6], row[7], uid))
                            else:
                                sql = "INSERT INTO admin_logs (admin_name, action, target, details, sensitivity, timestamp, device_id) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                                cursor.execute(sql, (row[1], row[2], row[3], row[4], row[5], row[6], row[7]))
                        mysql_conn.commit()

                    ids = [row[0] for row in rows]
                    sqlite_cursor.execute(f"UPDATE admin_logs SET sync_status='synced', sync_timestamp=? WHERE id IN ({','.join(['?']*len(ids))})",
                                          (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), *ids))
                    sqlite_conn.commit()
                    logger.info(f"Synced {len(rows)} admin logs", extra={'skip_db_log': True})

            # Sync Device Config
            client_mode = self.config_manager.get_mode()
            client_start_mode = self.config_manager.get_start_mode()
            client_updated_at = self.config_manager.get_config_updated_at()

            with mysql_conn.cursor(pymysql.cursors.DictCursor) as cursor:
                cursor.execute("SELECT business_mode, startup_mode, config_updated_at FROM device_info WHERE device_id=%s", (self.device_id,))
                server_config = cursor.fetchone()
                if server_config:
                    server_updated_at = server_config.get('config_updated_at') or 0
                    server_mode = server_config.get('business_mode')
                    server_start_mode = server_config.get('startup_mode')

                    if client_updated_at > server_updated_at:
                        cursor.execute("UPDATE device_info SET business_mode=%s, startup_mode=%s, config_updated_at=%s WHERE device_id=%s",
                                       (client_mode, client_start_mode, client_updated_at, self.device_id))
                        mysql_conn.commit()
                    elif server_updated_at > client_updated_at:
                        if server_mode and server_mode != 'None':
                            self.config_manager.set_mode(server_mode)
                        if server_start_mode and server_start_mode != 'None':
                            self.config_manager.set_start_mode(server_start_mode)
                        self.config_manager.set_config_updated_at(server_updated_at)
            
            # Sync Faces to Remote Server (Client -> Server)：仅在纯边缘需要代理到远端云时执行，
            # 且远端地址取 [Sync] endpoint（而非本机 WebAdmin 监听地址 0.0.0.0），杜绝云边同机自推。
            web_config = self.config_manager.get_web_admin_config()
            if self._should_proxy_to_cloud():
                import urllib.parse as _up
                _cloud_base = self._cloud_endpoint()
                if _cloud_base:
                    # If a face has sync_status='pending_delete', we should call the remote delete API
                    sqlite_cursor.execute("SELECT user_name, device_id FROM faces WHERE sync_status='pending_delete'")
                    deleted_rows = sqlite_cursor.fetchall()
                    if deleted_rows:
                        for row in deleted_rows:
                            del_name, del_device_id = row
                            url = f"{_cloud_base}/api/face/{_up.quote(str(del_name), safe='')}"
                            try:
                                logger.info(f"Syncing deletion for {del_name} ({del_device_id}) to {url}")
                                resp = send_signed_request('DELETE', url, self._proxy_cm(),
                                                           params={'device_id': del_device_id}, timeout=10)
                                if resp.status_code == 200 or resp.status_code == 404:
                                    # Successfully deleted on remote or already gone
                                    self.delete_face_from_db(del_name, del_device_id)
                                else:
                                    logger.error(f"Failed to sync deletion for {del_name}: HTTP {resp.status_code} - {resp.text}")
                            except Exception as ex:
                                logger.error(f"Error syncing deletion for {del_name}: {ex}")

                # Sync new or updated faces
                sqlite_cursor.execute("SELECT user_name, groups, list_type, metadata, embedding, device_id FROM faces WHERE sync_status='pending'")
                face_rows = sqlite_cursor.fetchall()
                if face_rows:
                    synced_faces = []
                    for row in face_rows:
                        try:
                            # We expect 6 columns now
                            if len(row) >= 6:
                                name, groups, list_type, metadata, encrypted_emb, face_device_id = row[:6]
                                try:
                                    embedding = self._decrypt_embedding(encrypted_emb)
                                except:
                                    embedding = None
                            elif len(row) == 5:
                                name, groups, list_type, metadata, encrypted_emb = row
                                face_device_id = self.device_id
                                try:
                                    embedding = self._decrypt_embedding(encrypted_emb)
                                except:
                                    embedding = None
                            else:
                                name, groups, list_type, metadata = row[:4]
                                face_device_id = self.device_id
                                embedding = None
                            
                            # Load image
                            _, new_path = self.get_image_path(name, face_device_id)
                            old_path, _ = self.get_image_path(name, 'admin')
                            
                            image_path = new_path if os.path.exists(new_path) else old_path
                            if not os.path.exists(image_path):
                                logger.warning(f"Skipping sync for {name} on {face_device_id}: Image not found")
                                # If image is truly missing, we might still want to sync the embedding?
                                # For now let's just create a dummy file to pass the API or handle API without file.
                                # The current API requires a file. So we skip.
                                continue
                                
                            url = f"{_cloud_base}/api/face/sync/push"
                            
                            # Add auth headers if token exists（send_signed_request 内部会按 _proxy_cm 注入 Bearer 与 V2）
                            headers = {}
                            
                            # Check for full image
                            full_image_path = os.path.join(self.face_images_dir, "full", f"{hashlib.md5(name.encode()).hexdigest()}.jpg")
                            if not os.path.exists(full_image_path):
                                full_image_path = None
                                
                            # Use requests in a separate function to allow mocking/testing or retry logic
                            # and importantly to handle the file opening safely
                            # Pass face_device_id to push
                            self._push_face_to_remote(url, name, image_path, groups, list_type, metadata, headers, synced_faces, embedding, full_image_path, face_device_id)
                                    
                        except Exception as ex:
                            logger.error(f"Error syncing face {name}: {ex}")
                            
                    if synced_faces:
                        # Need to update sync_status based on name AND device_id
                        for s_name, s_device_id in synced_faces:
                            sqlite_cursor.execute("UPDATE faces SET sync_status='synced' WHERE user_name=? AND device_id=?", (s_name, s_device_id))
                        sqlite_conn.commit()
                        logger.info(f"Synced {len(synced_faces)} new faces to server", extra={'skip_db_log': True})
                    # For now, we only sync 'pending' faces.
                    # If user updates face (re-registers), add_face_to_db sets status to 'pending', so it will be re-synced.
                    # Good.

            # Update device heartbeat
            with mysql_conn.cursor() as cursor:
                cursor.execute("UPDATE device_info SET last_seen=NOW() WHERE device_id=%s", (self.device_id,))
            mysql_conn.commit()

        except Exception as e:
            for _c in (mysql_conn, sqlite_conn):
                try:
                    _c.rollback()
                except Exception:
                    pass
            logger.error(f"Sync failed: {e}", extra={'skip_db_log': True})
            self._last_sync_message = f'同步失败：{str(e)[:160]}'
            return False
        finally:
            sqlite_conn.close()
            mysql_conn.close()

        self._last_sync_message = '同步成功'
        return True

    def _push_face_to_remote(self, url, name, image_path, groups, list_type, metadata, headers, synced_faces, embedding=None, full_image_path=None, device_id='admin'):
        try:
            files = {}
            # We need to keep file handles open until request is sent
            open_files = []
            
            try:
                f = open(image_path, 'rb')
                open_files.append(f)
                files['file'] = (f"{name}.jpg", f, 'image/jpeg')
                
                if full_image_path:
                    f_full = open(full_image_path, 'rb')
                    open_files.append(f_full)
                    files['full_image'] = (f"{name}_full.jpg", f_full, 'image/jpeg')
                
                data = {
                    'name': name,
                    'groups': groups,
                    'list_type': list_type,
                    'metadata': metadata,
                    'device_id': device_id
                }
                if embedding is not None:
                    data['embedding'] = base64.b64encode(
                        np.asarray(embedding, dtype=np.float32).tobytes()
                    ).decode('utf-8')
                
                resp = send_signed_request(
                    'POST', url, self._proxy_cm(),
                    files=files, data=data, headers=headers, timeout=30
                )
                if resp.status_code == 200:
                    synced_faces.append((name, device_id))
                elif resp.status_code == 400:
                    # If 400 (Bad Request), likely invalid image or no face detected.
                    # We should mark it as synced to prevent infinite retries.
                    logger.warning(f"Face sync rejected for {name} (400 Bad Request). Marking as synced to skip.")
                    synced_faces.append((name, device_id))
                elif resp.status_code == 409:
                    logger.warning(f"Face sync rejected for {name} (409 Conflict). Marking as synced to skip.")
                    synced_faces.append((name, device_id))
                else:
                    logger.error(f"Failed to sync face {name}: {resp.text}")
            finally:
                for f in open_files:
                    f.close()
                    
        except Exception as e:
            logger.error(f"Error pushing face {name}: {e}")

    def add_attendance_record(self, user_name, status="Normal", remark=""):
        conn = None
        try:
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO attendance_records (user_name, status, timestamp, device_id, sync_status, remarks) VALUES (?, ?, ?, ?, ?, ?)",
                           (user_name, status, timestamp, self.device_id, 'pending', remark))
            conn.commit()
            conn.close()
            
            # Check for real-time sync
            if self.config_manager.get_sync_interval() == 0:
                self.sync_data_now()
                
            return True
        except Exception as e:
            logger.error(f"Failed to add attendance record: {e}")
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def add_access_record(self, user_name, direction="In", status="Allowed", remark=""):
        conn = None
        try:
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO access_records (user_name, direction, status, timestamp, device_id, sync_status, remarks) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (user_name, direction, status, timestamp, self.device_id, 'pending', remark))
            conn.commit()
            conn.close()
            
            # Check for real-time sync
            if self.config_manager.get_sync_interval() == 0:
                self.sync_data_now()

            return True
        except Exception as e:
            logger.error(f"Failed to add access record: {e}")
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
            
    @staticmethod
    def _parse_bool_cfg(raw, default=True):
        if raw is None or str(raw).strip() == '':
            return default
        return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')

    def _log_maintenance_settings(self):
        defaults = {
            'auto_log_cleanup': True,
            'noise_log_cleanup': True,
            'log_retention_days': 30,
            'admin_log_retention_days': 90,
            'cleanup_interval_hours': 24,
        }
        try:
            sec = self.config_manager.get_section('Maintenance') or {}
        except Exception:
            sec = {}

        def _int(key, lo, hi):
            try:
                val = int(str(sec.get(key, defaults[key])).strip())
            except (TypeError, ValueError):
                val = defaults[key]
            return max(lo, min(hi, val))

        return {
            'auto_log_cleanup': self._parse_bool_cfg(sec.get('auto_log_cleanup'), True),
            'noise_log_cleanup': self._parse_bool_cfg(sec.get('noise_log_cleanup'), True),
            'log_retention_days': _int('log_retention_days', 0, 3650),
            'admin_log_retention_days': _int('admin_log_retention_days', 0, 3650),
            'cleanup_interval_hours': _int('cleanup_interval_hours', 1, 168),
        }

    @staticmethod
    def _delete_bounded(conn, table, where_sql, params=(), batch=500, max_batches=200):
        """有界分批删除（子查询 LIMIT 兼容所有 SQLite 构建，不依赖 DELETE LIMIT 编译开关）。"""
        if table not in ('system_logs', 'admin_logs'):
            return 0
        batch = max(10, min(5000, int(batch)))
        max_batches = max(1, min(1000, int(max_batches)))
        total = 0
        cur = conn.cursor()
        for _ in range(max_batches):
            cur.execute(
                f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} WHERE {where_sql} ORDER BY id ASC LIMIT ?)",
                (*tuple(params), batch),
            )
            deleted = cur.rowcount if (cur.rowcount is not None and cur.rowcount > 0) else 0
            total += deleted
            conn.commit()
            if deleted < batch:
                break
        return total

    def run_log_maintenance(self, *, force=True):
        """清理本地 SQLite 噪声与过期日志；严格保留未同步业务/审计记录与 WARNING 及以上日志。

        在 standalone / 断网模式同样工作，不依赖 MySQL。返回各分类删除条数供测试与运维核对。
        """
        self._last_log_maintenance_ts = time.time()
        cfg = self._log_maintenance_settings()
        empty = {'noise_system_logs': 0, 'retention_system_logs': 0, 'retention_admin_logs': 0, 'deleted_total': 0}
        if not cfg['auto_log_cleanup']:
            return empty

        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path, timeout=10.0)
            try:
                conn.execute('PRAGMA busy_timeout=5000')
            except Exception:
                pass
            noise_cnt = 0
            if cfg['noise_log_cleanup']:
                noise_where, noise_params = _noise_system_log_where()
                noise_cnt = self._delete_bounded(conn, 'system_logs', noise_where, noise_params)

            ret_sys = 0
            if cfg['log_retention_days'] > 0:
                cutoff_sys = (datetime.now() - timedelta(days=cfg['log_retention_days'])).strftime('%Y-%m-%d %H:%M:%S')
                ret_sys = self._delete_bounded(
                    conn, 'system_logs',
                    "sync_status='synced' AND upper(COALESCE(level, '')) NOT IN ('WARNING', 'ERROR', 'CRITICAL') "
                    "AND COALESCE(sync_timestamp, timestamp) IS NOT NULL "
                    "AND COALESCE(sync_timestamp, timestamp) != '' "
                    "AND substr(replace(COALESCE(sync_timestamp, timestamp), 'T', ' '), 1, 19) < ?",
                    (cutoff_sys,),
                )

            ret_adm = 0
            if cfg['admin_log_retention_days'] > 0:
                cutoff_adm = (datetime.now() - timedelta(days=cfg['admin_log_retention_days'])).strftime('%Y-%m-%d %H:%M:%S')
                ret_adm = self._delete_bounded(
                    conn, 'admin_logs',
                    "sync_status='synced' AND COALESCE(sync_timestamp, timestamp) IS NOT NULL "
                    "AND COALESCE(sync_timestamp, timestamp) != '' "
                    "AND substr(replace(COALESCE(sync_timestamp, timestamp), 'T', ' '), 1, 19) < ?",
                    (cutoff_adm,),
                )

            deleted_total = noise_cnt + ret_sys + ret_adm
            if deleted_total > 0:
                try:
                    conn.execute('PRAGMA wal_checkpoint(PASSIVE)')
                except Exception:
                    pass
                logger.info(
                    f"日志定期清理完成: 噪声 {noise_cnt} 条, 过期系统日志 {ret_sys} 条, 过期管理日志 {ret_adm} 条",
                    extra={'skip_db_log': True},
                )
            return {
                'noise_system_logs': noise_cnt,
                'retention_system_logs': ret_sys,
                'retention_admin_logs': ret_adm,
                'deleted_total': deleted_total,
            }
        except Exception as exc:
            logger.warning(f"日志定期清理执行失败（不影响业务）: {exc}", extra={'skip_db_log': True})
            return dict(empty)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def start_log_maintenance_service(self, *, run_immediately=True, initial_delay=10.0):
        """启动独立后台守护线程定期清理本地日志；默认不在 __init__ 自动拉起以保证测试/脚本确定性。"""
        existing = getattr(self, '_log_maintenance_thread', None)
        if existing is not None and existing.is_alive():
            return False
        stop_event = threading.Event()
        self._log_maintenance_stop = stop_event

        def _loop():
            if run_immediately and not stop_event.is_set():
                try:
                    self.run_log_maintenance(force=True)
                except Exception as exc:
                    logger.warning(f"启动日志清理失败: {exc}", extra={'skip_db_log': True})
            first_pending = not run_immediately
            while not stop_event.is_set():
                if first_pending:
                    # run_immediately=False 时首次周期清理在 initial_delay 后执行，不与 interval 叠加
                    delay = max(0.0, float(initial_delay))
                    first_pending = False
                else:
                    cfg = self._log_maintenance_settings()
                    delay = max(60.0, float(cfg['cleanup_interval_hours']) * 3600.0)
                if stop_event.wait(delay):
                    return
                if not self._log_maintenance_settings()['auto_log_cleanup']:
                    continue
                try:
                    self.run_log_maintenance(force=True)
                except Exception as exc:
                    logger.warning(f"后台定期日志清理异常: {exc}", extra={'skip_db_log': True})

        th = threading.Thread(target=_loop, name='caos-log-maintenance', daemon=True)
        self._log_maintenance_thread = th
        th.start()
        return True

    def stop_log_maintenance_service(self):
        """停止定期日志清理线程并等待退出，幂等可重复调用。"""
        stop_event = getattr(self, '_log_maintenance_stop', None)
        th = getattr(self, '_log_maintenance_thread', None)
        if stop_event is not None:
            stop_event.set()
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=3.0)
        self._log_maintenance_thread = None
        self._log_maintenance_stop = None

    def clear_logs(self, log_type='system'):
        """Clear logs from SQLite"""
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            if log_type == 'system':
                cursor.execute("DELETE FROM system_logs")
            elif log_type == 'admin':
                cursor.execute("DELETE FROM admin_logs")
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            logger.error(f"Failed to clear logs: {e}")
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def add_system_log(self, level, message, module="System", device_id=None, sync_status='pending'):
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO system_logs (level, message, module, device_id, sync_status) VALUES (?, ?, ?, ?, ?)",
                           (level, message, module, device_id or self.device_id, sync_status))
            conn.commit()
            return True
        except Exception as e:
            _report_db_log_error('system_log', e)
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def add_admin_log(self, admin_name, action, target, details="", sensitivity="normal", device_id=None):
        conn = None
        try:
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute("INSERT INTO admin_logs (admin_name, action, target, details, sensitivity, timestamp, device_id, sync_status) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')",
                           (admin_name, action, target, details, sensitivity, timestamp, device_id or self.device_id))
            conn.commit()
        except Exception as e:
            _report_db_log_error('admin_log', e)
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        # Check for real-time sync（在 SQLite 连接释放后执行，避免嵌套句柄占用）
        try:
            if self.config_manager.get_sync_interval() == 0:
                self.sync_data_now()
        except Exception as e:
            logger.error(f"Immediate sync after admin log failed: {e}", extra={'skip_db_log': True})

        return True

    @staticmethod
    def _decode_report_categories(value):
        """把 agent_reports.categories 里的 JSON 文本解成列表。"""
        if isinstance(value, list):
            return value
        if not value:
            return []
        try:
            data = json.loads(value)
        except Exception:
            return []
        return data if isinstance(data, list) else []

    def save_agent_report(self, report_date, title, content, status='normal',
                          summary='', categories=None):
        """保存巡检日报：写入 SQLite（本地缓存）+ MySQL（云端权威，若可用）。

        summary：一句话结论（放在严重/告警标签旁边）；categories：五类指标分级列表。
        """
        try:
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            summary = str(summary or '')
            if isinstance(categories, str):
                categories_json = categories
            else:
                categories_json = json.dumps(categories or [], ensure_ascii=False)
            # 1. SQLite 本地
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO agent_reports (report_date, title, content, status, summary, categories, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (report_date, title, content, status, summary, categories_json, timestamp),
            )
            conn.commit()
            conn.close()
            # 2. MySQL 云端（若可用）
            if pymysql:
                mc = self.get_mysql_connection()
                if mc:
                    try:
                        with mc.cursor() as cursor:
                            cursor.execute(
                                "INSERT INTO agent_reports (report_date, title, content, status, summary, categories, created_at) "
                                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                                (report_date, title, content, status, summary, categories_json, timestamp),
                            )
                        mc.commit()
                    except Exception as e:
                        logger.error(f"Failed to save agent report to MySQL: {e}")
                    finally:
                        mc.close()
            return True
        except Exception as e:
            logger.error(f"Failed to save agent report: {e}")
            return False

    def get_agent_reports(self, limit=100):
        """获取巡检日报列表（倒序）。MySQL 优先，回退 SQLite。"""
        if pymysql:
            conn = self.get_mysql_connection()
            if conn:
                try:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            "SELECT id, report_date, title, content, status, summary, categories, created_at "
                            "FROM agent_reports ORDER BY created_at DESC LIMIT %s", (limit,))
                        rows = cursor.fetchall()
                        result = []
                        for row in rows:
                            result.append({
                                'id': row.get('id'),
                                'report_date': row.get('report_date'),
                                'title': row.get('title'),
                                'content': row.get('content') or '',
                                'status': row.get('status') or 'normal',
                                'summary': row.get('summary') or '',
                                'categories': self._decode_report_categories(row.get('categories')),
                                'created_at': str(row.get('created_at')) if row.get('created_at') else None,
                            })
                        return result
                except Exception as e:
                    logger.error(f"Failed to fetch agent reports from MySQL: {e}")
                finally:
                    conn.close()

        try:
            conn = sqlite3.connect(self.sqlite_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, report_date, title, content, status, summary, categories, created_at "
                "FROM agent_reports ORDER BY created_at DESC LIMIT ?", (limit,))
            rows = cursor.fetchall()
            result = []
            for r in rows:
                item = dict(r)
                item['content'] = item.get('content') or ''
                item['status'] = item.get('status') or 'normal'
                item['summary'] = item.get('summary') or ''
                item['categories'] = self._decode_report_categories(item.get('categories'))
                result.append(item)
            conn.close()
            return result
        except Exception as e:
            logger.error(f"Failed to fetch agent reports from SQLite: {e}")
            return []

    def get_agent_report(self, report_id):
        """获取单条巡检日报。MySQL 优先，回退 SQLite。"""
        if pymysql:
            conn = self.get_mysql_connection()
            if conn:
                try:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            "SELECT id, report_date, title, content, status, summary, categories, created_at "
                            "FROM agent_reports WHERE id = %s", (report_id,))
                        row = cursor.fetchone()
                        if row:
                            return {
                                'id': row.get('id'),
                                'report_date': row.get('report_date'),
                                'title': row.get('title'),
                                'content': row.get('content') or '',
                                'status': row.get('status') or 'normal',
                                'summary': row.get('summary') or '',
                                'categories': self._decode_report_categories(row.get('categories')),
                                'created_at': str(row.get('created_at')) if row.get('created_at') else None,
                            }
                except Exception as e:
                    logger.error(f"Failed to fetch agent report from MySQL: {e}")
                finally:
                    conn.close()

        try:
            conn = sqlite3.connect(self.sqlite_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, report_date, title, content, status, summary, categories, created_at "
                "FROM agent_reports WHERE id = ?", (report_id,))
            row = cursor.fetchone()
            conn.close()
            if not row:
                return None
            item = dict(row)
            item['content'] = item.get('content') or ''
            item['status'] = item.get('status') or 'normal'
            item['summary'] = item.get('summary') or ''
            item['categories'] = self._decode_report_categories(item.get('categories'))
            return item
        except Exception as e:
            logger.error(f"Failed to fetch agent report from SQLite: {e}")
            return None

    def get_notify_rules(self):
        """读取通知订阅规则。MySQL 优先，回退 SQLite。"""
        if pymysql:
            conn = self.get_mysql_connection()
            if conn:
                try:
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT id, event_type, channels, enabled, created_at, updated_at FROM notify_rules ORDER BY id")
                        rows = cursor.fetchall()
                        return [{
                            'id': r.get('id'),
                            'event_type': r.get('event_type'),
                            'channels': r.get('channels') or '[]',
                            'enabled': int(r.get('enabled') or 0),
                            'created_at': str(r.get('created_at')) if r.get('created_at') else None,
                            'updated_at': str(r.get('updated_at')) if r.get('updated_at') else None,
                        } for r in rows]
                except Exception as e:
                    logger.error(f"Failed to fetch notify rules from MySQL: {e}")
                finally:
                    conn.close()

        try:
            conn = sqlite3.connect(self.sqlite_path)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT id, event_type, channels, enabled, created_at, updated_at FROM notify_rules ORDER BY id")
            rows = cursor.fetchall()
            conn.close()
            return [{
                'id': r['id'],
                'event_type': r['event_type'],
                'channels': r['channels'] or '[]',
                'enabled': int(r['enabled'] or 0),
                'created_at': str(r['created_at']) if r['created_at'] else None,
                'updated_at': str(r['updated_at']) if r['updated_at'] else None,
            } for r in rows]
        except Exception as e:
            logger.error(f"Failed to fetch notify rules from SQLite: {e}")
            return []

    def save_notify_rule(self, event_type, channels, enabled=True):
        """新增/更新订阅规则（event_type 唯一）。channels 为 list 或 JSON 字符串。"""
        import json as _json
        if isinstance(channels, (list, tuple)):
            channels_str = _json.dumps([c for c in channels if c], ensure_ascii=False)
        else:
            channels_str = str(channels or '[]')
        enabled_int = 1 if enabled else 0
        timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO notify_rules (event_type, channels, enabled, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(event_type) DO UPDATE SET
                    channels = excluded.channels,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
            """, (event_type, channels_str, enabled_int, timestamp))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"Failed to save notify rule to SQLite: {e}")
            return False

        if pymysql:
            mc = self.get_mysql_connection()
            if mc:
                try:
                    with mc.cursor() as cursor:
                        cursor.execute("""
                            INSERT INTO notify_rules (event_type, channels, enabled, updated_at)
                            VALUES (%s, %s, %s, %s)
                            ON DUPLICATE KEY UPDATE
                                channels = VALUES(channels),
                                enabled = VALUES(enabled),
                                updated_at = VALUES(updated_at)
                        """, (event_type, channels_str, enabled_int, timestamp))
                    mc.commit()
                except Exception as e:
                    logger.error(f"Failed to save notify rule to MySQL: {e}")
                finally:
                    mc.close()
        return True

    def delete_notify_rule(self, rule_id):
        """删除订阅规则。SQLite + MySQL（若可用）。"""
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM notify_rules WHERE id = ?", (rule_id,))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"Failed to delete notify rule from SQLite: {e}")
            return False

        if pymysql:
            mc = self.get_mysql_connection()
            if mc:
                try:
                    with mc.cursor() as cursor:
                        cursor.execute("DELETE FROM notify_rules WHERE id = %s", (rule_id,))
                    mc.commit()
                except Exception as e:
                    logger.error(f"Failed to delete notify rule from MySQL: {e}")
                finally:
                    mc.close()
        return True

    def get_attendance_records(self, limit=100, offset=0, start_date=None, end_date=None, search="", device_id=""):
        # First try to fetch from MySQL if configured
        if pymysql:
            conn = self.get_mysql_connection()
            if conn:
                try:
                    with conn.cursor() as cursor:
                        query = "SELECT * FROM attendance_records WHERE 1=1"
                        params = []
                        
                        if start_date:
                            query += " AND timestamp >= %s"
                            params.append(start_date)
                        if end_date:
                            query += " AND timestamp <= %s"
                            params.append(end_date)
                        if search:
                            query += " AND (user_name LIKE %s OR remark LIKE %s)"
                            params.extend([f"%{search}%", f"%{search}%"])
                        if device_id:
                            query += " AND device_id = %s"
                            params.append(device_id)
                            
                        query += " ORDER BY timestamp DESC LIMIT %s OFFSET %s"
                        params.extend([limit, offset])
                        
                        cursor.execute(query, params)
                        rows = cursor.fetchall()
                        
                        # Convert dict rows to list format to match SQLite output for compatibility
                        # SQLite: id, user_name, timestamp, status, remarks, device_id, sync_status, sync_timestamp
                        result = []
                        for row in rows:
                            result.append((
                                row.get('id'),
                                row.get('user_name'),
                                row.get('timestamp'),
                                row.get('status'),
                                row.get('remark'),
                                row.get('device_id'),
                                'synced', # Always synced if from MySQL
                                row.get('sync_timestamp')
                            ))
                        return result
                except Exception as e:
                    logger.error(f"Failed to fetch attendance from MySQL: {e}")
                finally:
                    conn.close()

        # Fallback to SQLite
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            query = "SELECT * FROM attendance_records WHERE 1=1"
            params = []
            
            if start_date:
                query += " AND timestamp >= ?"
                params.append(start_date)
            if end_date:
                query += " AND timestamp <= ?"
                params.append(end_date)
            if search:
                query += " AND (user_name LIKE ? OR remarks LIKE ?)"
                params.extend([f"%{search}%", f"%{search}%"])
            if device_id:
                query += " AND device_id = ?"
                params.append(device_id)
                
            query += " ORDER BY timestamp DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])
            
            cursor.execute(query, params)
            rows = cursor.fetchall()
            conn.close()
            return rows
        except Exception as e:
            logger.error(f"Failed to get attendance records: {e}")
            return []

    def get_access_records(self, limit=100, offset=0, start_date=None, end_date=None, search="", status="", device_id=""):
        # First try to fetch from MySQL if configured
        if pymysql:
            conn = self.get_mysql_connection()
            if conn:
                try:
                    with conn.cursor() as cursor:
                        query = "SELECT * FROM access_records WHERE 1=1"
                        params = []
                        
                        if start_date:
                            query += " AND timestamp >= %s"
                            params.append(start_date)
                        if end_date:
                            query += " AND timestamp <= %s"
                            params.append(end_date)
                        if search:
                            query += " AND (user_name LIKE %s OR remark LIKE %s)"
                            params.extend([f"%{search}%", f"%{search}%"])
                        if status:
                            if status == 'Denied':
                                query += " AND (status = 'Denied' OR status = 'Denied-Blacklist')"
                            else:
                                query += " AND status = %s"
                                params.append(status)
                        if device_id:
                            query += " AND device_id = %s"
                            params.append(device_id)
                                
                        query += " ORDER BY timestamp DESC LIMIT %s OFFSET %s"
                        params.extend([limit, offset])
                        
                        cursor.execute(query, params)
                        rows = cursor.fetchall()
                        
                        # Convert dict rows to list format
                        # SQLite: id, user_name, timestamp, direction, status, remarks, device_id, sync_status, sync_timestamp
                        result = []
                        for row in rows:
                            result.append((
                                row.get('id'),
                                row.get('user_name'),
                                row.get('timestamp'),
                                row.get('direction'),
                                row.get('status'),
                                row.get('remark'),
                                row.get('device_id'),
                                'synced',
                                row.get('sync_timestamp')
                            ))
                        return result
                except Exception as e:
                    logger.error(f"Failed to fetch access records from MySQL: {e}")
                finally:
                    conn.close()

        # Fallback to SQLite
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            query = "SELECT * FROM access_records WHERE 1=1"
            params = []
            
            if start_date:
                query += " AND timestamp >= ?"
                params.append(start_date)
            if end_date:
                query += " AND timestamp <= ?"
                params.append(end_date)
            if search:
                query += " AND (user_name LIKE ? OR remarks LIKE ?)"
                params.extend([f"%{search}%", f"%{search}%"])
            if status:
                if status == 'Denied':
                    query += " AND (status = 'Denied' OR status = 'Denied-Blacklist')"
                else:
                    query += " AND status = ?"
                    params.append(status)
            if device_id:
                query += " AND device_id = ?"
                params.append(device_id)
                    
            query += " ORDER BY timestamp DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])
            
            cursor.execute(query, params)
            rows = cursor.fetchall()
            conn.close()
            return rows
        except Exception as e:
            logger.error(f"Failed to get access records: {e}")
            return []

    def get_system_logs(self, limit=100, offset=0, device_id="", start_date=None, end_date=None, level=""):
        """查询系统日志。start_date/end_date 为 'YYYY-MM-DD HH:MM:SS'，level 可精确过滤（如 ERROR）。"""
        # First try to fetch from MySQL if configured
        if pymysql:
            conn = self.get_mysql_connection()
            if conn:
                try:
                    with conn.cursor() as cursor:
                        query = "SELECT * FROM system_logs WHERE 1=1"
                        params = []
                        if device_id:
                            query += " AND device_id = %s"
                            params.append(device_id)
                        if start_date:
                            query += " AND timestamp >= %s"
                            params.append(start_date)
                        if end_date:
                            query += " AND timestamp <= %s"
                            params.append(end_date)
                        if level:
                            query += " AND UPPER(level) = %s"
                            params.append(str(level).upper())
                        query += " ORDER BY timestamp DESC LIMIT %s OFFSET %s"
                        params.extend([limit, offset])
                        
                        cursor.execute(query, params)
                        rows = cursor.fetchall()
                        
                        # SQLite: id, level, message, timestamp, module, device_id, sync_status, sync_timestamp
                        result = []
                        for row in rows:
                            result.append((
                                row.get('id'),
                                row.get('level'),
                                row.get('message'),
                                row.get('timestamp'),
                                row.get('module'),
                                row.get('device_id'),
                                'synced',
                                row.get('sync_timestamp')
                            ))
                        return result
                except Exception as e:
                    logger.error(f"Failed to fetch system logs from MySQL: {e}")
                finally:
                    conn.close()

        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            query = "SELECT * FROM system_logs WHERE 1=1"
            params = []
            if device_id:
                query += " AND device_id = ?"
                params.append(device_id)
            if start_date:
                query += " AND timestamp >= ?"
                params.append(start_date)
            if end_date:
                query += " AND timestamp <= ?"
                params.append(end_date)
            if level:
                query += " AND UPPER(level) = ?"
                params.append(str(level).upper())
            query += " ORDER BY timestamp DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])
            
            cursor.execute(query, params)
            rows = cursor.fetchall()
            conn.close()
            return rows
        except Exception as e:
            logger.error(f"Failed to get system logs: {e}")
            return []

    def get_admin_logs(self, limit=100, offset=0, start_date=None, end_date=None, search="", device_id=""):
        # First try to fetch from MySQL if configured
        if pymysql:
            conn = self.get_mysql_connection()
            if conn:
                try:
                    with conn.cursor() as cursor:
                        query = "SELECT * FROM admin_logs WHERE 1=1"
                        params = []
                        
                        if start_date:
                            query += " AND timestamp >= %s"
                            params.append(start_date)
                        if end_date:
                            query += " AND timestamp <= %s"
                            params.append(end_date)
                        if search:
                            query += " AND (admin_name LIKE %s OR action LIKE %s OR target LIKE %s)"
                            params.extend([f"%{search}%", f"%{search}%", f"%{search}%"])
                        if device_id:
                            query += " AND device_id = %s"
                            params.append(device_id)
                            
                        query += " ORDER BY timestamp DESC LIMIT %s OFFSET %s"
                        params.extend([limit, offset])
                        
                        cursor.execute(query, params)
                        rows = cursor.fetchall()
                        
                        # SQLite: id, admin_name, action, target, details, sensitivity, timestamp, device_id, sync_status, sync_timestamp
                        result = []
                        for row in rows:
                            result.append((
                                row.get('id'),
                                row.get('admin_name'),
                                row.get('action'),
                                row.get('target'),
                                row.get('details'),
                                row.get('sensitivity'),
                                row.get('timestamp'),
                                row.get('device_id'),
                                'synced',
                                row.get('sync_timestamp')
                            ))
                        return result
                except Exception as e:
                    logger.error(f"Failed to fetch admin logs from MySQL: {e}")
                finally:
                    conn.close()

        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            query = "SELECT * FROM admin_logs WHERE 1=1"
            params = []
            
            if start_date:
                query += " AND timestamp >= ?"
                params.append(start_date)
            if end_date:
                query += " AND timestamp <= ?"
                params.append(end_date)
            if search:
                query += " AND (admin_name LIKE ? OR action LIKE ? OR target LIKE ?)"
                params.extend([f"%{search}%", f"%{search}%", f"%{search}%"])
            if device_id:
                query += " AND device_id = ?"
                params.append(device_id)
                
            query += " ORDER BY timestamp DESC LIMIT ? OFFSET ?"
            params.extend([limit, offset])
            
            cursor.execute(query, params)
            rows = cursor.fetchall()
            conn.close()
            return rows
        except Exception as e:
            logger.error(f"Failed to get admin logs: {e}")
            return []

    def _encrypt_embedding(self, embedding):
        return encrypt_embedding(self.config_manager, embedding)

    def _decrypt_embedding(self, encrypted_data):
        return decrypt_embedding(self.config_manager, encrypted_data)

    def get_image_path(self, name, device_id='admin'):
        return compute_image_path(self.face_images_dir, name, device_id)

    def save_face_image(self, name, face_image, device_id='admin'):
        return self.face_store.save_image(name, device_id, face_image)

    def load_face_image(self, name, device_id=None):
        if device_id:
            img = self.face_store.load_image(name, device_id)
            if img is not None:
                return img

        user_faces = getattr(self, 'database', {}).get(name, [])
        if isinstance(user_faces, list):
            for face in user_faces:
                img = self.face_store.load_image(name, face.get('device_id', 'admin'))
                if img is not None:
                    return img

        return self.face_store.load_image(name, 'admin')

    def delete_face_image(self, name, device_id='admin'):
        return self.face_store.delete_image(name, device_id)

    def get_face_meta(self, device_id=None):
        return self.face_store.get_meta(device_id)

    def check_face_image_exists(self, name, device_id=None):
        if device_id:
            if self.face_store.image_exists(name, device_id):
                return True

        user_faces = getattr(self, 'database', {}).get(name, [])
        if isinstance(user_faces, list):
            for face in user_faces:
                if self.face_store.image_exists(name, face.get('device_id', 'admin')):
                    return True

        return self.face_store.image_exists(name, 'admin')

    def load_faces_from_db(self):
        return self.face_store.load_faces()

    def load_admins_from_db(self):
        admins = set()
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute("SELECT user_name FROM admins")
            rows = cursor.fetchall()
            conn.close()
            admins = {row[0] for row in rows}
        except Exception as e:
            logger.error(f"Failed to load admins from DB: {e}")
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
            
        # Migrate admins
        admin_pkl = self.database_path.replace(".pkl", "_admin.pkl")
        if not admins and os.path.exists(admin_pkl):
             try:
                with open(admin_pkl, "rb") as f:
                    old_admins = safe_pickle_load(f)
                for name in old_admins:
                    self.set_admin_db(name)
                    admins.add(name)
                logger.info("Migrated admins from pickle to SQLite")
                
                # Rename the pickle file to prevent re-migration of deleted users
                try:
                    new_path = admin_pkl + ".migrated"
                    if os.path.exists(new_path):
                        os.remove(new_path)
                    os.rename(admin_pkl, new_path)
                    logger.info(f"Renamed legacy admin database to {new_path}")
                except Exception as e:
                    logger.warning(f"Failed to rename legacy admin database: {e}")
                    
             except Exception as e:
                logger.error(f"Admin migration failed: {e}")
        
        # If SQLite admins populated but legacy pickle exists, rename it
        elif admins and os.path.exists(admin_pkl):
            try:
                new_path = admin_pkl + ".migrated"
                if os.path.exists(new_path):
                    os.remove(new_path)
                os.rename(admin_pkl, new_path)
                logger.info(f"Renamed legacy admin database {admin_pkl} to .migrated (SQLite already populated)")
            except Exception as e:
                logger.warning(f"Failed to rename legacy admin database: {e}")
                
        return admins

    def add_face_to_db(self, name, embedding, groups='all', list_type='white', metadata=None, device_id=None, sync_status='pending'):
        if device_id is None:
            device_id = getattr(self, 'device_id', 'admin')
        return self.face_store.add_face(name, embedding, groups, list_type, metadata, device_id, sync_status)

    def mark_face_as_deleted(self, name, device_id=None, sync_status='pending_delete'):
        """Mark face as deleted instead of removing it immediately to allow syncing the deletion"""
        self.face_store.mark_deleted(name, device_id, sync_status)

    def delete_face_from_db(self, name, device_id=None):
        return self.face_store.delete_face(name, device_id)

    # ---------- 云边协同：写代理与对账 ----------

    def _proxy_cm(self):
        """写代理使用的配置（纯边缘节点读 ``edge.ini`` 的云端/同步设置）。"""
        return edge_sync_config_manager(self.config_manager)

    def _should_proxy_to_cloud(self):
        """是否作为边缘瘦客户端把写操作代理到远端云（云边分离 + 本地缓存后端）。

        防自代理死锁：本机角色显式含 cloud（纯云或云边一体）时本地库即权威，绝不向外代理；
        推导出的远端地址若指向本机同端口 Web 同样拒绝代理（避免自调用递归耗尽服务线程）。
        """
        if isinstance(self.face_store, CloudFaceStore):
            return False
        cm = self._proxy_cm()
        enabled = bool(cm.get_cloud_enabled()) if cm is not self.config_manager else bool(self.cloud_enabled)
        if not enabled:
            return False
        env_services = str(os.environ.get('CAOS_NODE_SERVICES') or '').strip()
        ini_services = ''
        try:
            ini_services = str((cm.get_section('Deployment') or {}).get('services') or '').strip()
        except Exception:
            pass
        roles_raw = env_services or ini_services
        if roles_raw:
            roles = {s.strip().lower() for s in roles_raw.split(',') if s.strip()}
            if 'cloud' in roles:
                return False
        try:
            if endpoint_points_to_local_web(self._cloud_endpoint(), self.config_manager):
                if not getattr(self, '_proxy_self_warned', False):
                    logger.warning('检测到 Sync/Cloud 目标地址指向本机 Web，已禁止自代理写以防死循环')
                    self._proxy_self_warned = True
                return False
        except Exception:
            pass
        return True

    def _cloud_endpoint(self):
        return self._proxy_cm().get_cloud_endpoint()

    def _cloud_reachable(self, timeout=3):
        """连通性检测：轻量探测云端 meta 接口"""
        try:
            resp = send_signed_request(
                'GET',
                f"{self._cloud_endpoint()}/api/face/sync/meta",
                self._proxy_cm(),
                params={'device_id': getattr(self, 'device_id', None)},
                timeout=timeout,
            )
            return resp.status_code == 200
        except Exception:
            return False

    def _push_face_to_cloud(self, name, embedding, face_image, groups, list_type, metadata, device_id):
        """乐观直写：POST /api/face/sync/push 到云端，成功后由调用方直写本地缓存"""
        url = f"{self._cloud_endpoint()}/api/face/sync/push"
        data = {
            'name': name,
            'groups': groups,
            'list_type': list_type,
            'metadata': json.dumps(metadata or {}),
            'device_id': device_id,
            'embedding': base64.b64encode(
                np.asarray(embedding, dtype=np.float32).tobytes()
            ).decode('utf-8'),
        }
        files = {}
        if face_image is not None:
            ok, buf = cv2.imencode('.jpg', face_image, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
            if ok:
                files['file'] = ('face.jpg', buf.tobytes(), 'image/jpeg')
        resp = send_signed_request(
            'POST', url, self._proxy_cm(), data=data, files=files, timeout=15
        )
        if resp.status_code != 200:
            raise RuntimeError(f"云端写入失败 (HTTP {resp.status_code})")

    def _delete_face_on_cloud(self, name, device_id):
        """乐观直写删除：DELETE /api/face/<name> 到云端"""
        url = f"{self._cloud_endpoint()}/api/face/{name}"
        params = {'device_id': device_id} if device_id else None
        resp = send_signed_request(
            'DELETE', url, self._proxy_cm(), params=params, timeout=15
        )
        if resp.status_code not in (200, 404):
            raise RuntimeError(f"云端删除失败 (HTTP {resp.status_code})")

    def _delete_face_local_cache(self, name, device_id=None):
        """物理删除本地缓存中的一条人脸（内存 + SQLite + 图片 + 管理员标记）"""
        self.delete_face_from_db(name, device_id)
        if name not in self.database:
            return
        if device_id:
            self.database[name] = [f for f in self.database[name] if f['device_id'] != device_id]
            self.delete_face_image(name, device_id)
            if not self.database[name]:
                del self.database[name]
        else:
            for f in self.database[name]:
                self.delete_face_image(name, f.get('device_id', 'admin'))
            del self.database[name]
        if name not in self.database and name in self.admin_users:
            self.admin_users.remove(name)
            self.remove_admin_db(name)

    def _apply_remote_face(self, user):
        """将云端下发的一条人脸写入本地缓存（内存 + SQLite + 图片）"""
        name = user['name']
        embedding = np.array(user['embedding'], dtype=np.float32)
        groups = user.get('groups', 'all')
        list_type = user.get('list_type', 'white')
        metadata = user.get('metadata', {})
        is_admin = user.get('is_admin', False)
        face_image_b64 = user.get('face_image')
        device_id = user.get('device_id', 'admin')

        if name not in self.database:
            self.database[name] = []
        self.database[name] = [f for f in self.database[name] if f['device_id'] != device_id]
        self.database[name].append({
            'embedding': embedding,
            'groups': groups,
            'list_type': list_type,
            'metadata': metadata,
            'device_id': device_id
        })
        self.add_face_to_db(name, embedding, groups, list_type, metadata, device_id, sync_status='synced')

        if face_image_b64:
            try:
                img_data = base64.b64decode(face_image_b64)
                nparr = np.frombuffer(img_data, np.uint8)
                face_image = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
                if face_image is not None:
                    self.save_face_image(name, face_image, device_id)
            except Exception as ie:
                logger.error(f"Image save error for {name}: {ie}")

        if is_admin:
            self.set_as_admin(name)
        elif self.is_admin(name):
            self.remove_admin(name)

    def _pull_single_face(self, name, device_id):
        """按需拉取单条人脸并写本地缓存"""
        try:
            resp = send_signed_request(
                'GET',
                f"{self._cloud_endpoint()}/api/face/sync/one",
                self.config_manager,
                params={'name': name, 'device_id': device_id},
                timeout=15,
            )
            if resp.status_code != 200:
                logger.warning(f"Pull single face failed for {name}: HTTP {resp.status_code}")
                return False
            self._apply_remote_face(resp.json())
            return True
        except Exception as e:
            logger.error(f"Pull single face error for {name}: {e}")
            return False

    def _report_face_conflict(self, key, kind, local, remote, base=None):
        """把一条无法自动裁决的人脸差异登记到云端 conflict_audit（签名请求）。"""
        try:
            resp = send_signed_request(
                'POST',
                f"{self._cloud_endpoint()}/api/sync/conflicts",
                self.config_manager,
                json={'object_key': key, 'kind': kind, 'local': local,
                      'remote': remote, 'base': base or {},
                      'device_id': getattr(self, 'device_id', '') or ''},
                timeout=10,
            )
            return resp.status_code == 200
        except Exception as e:
            logger.warning(f"Report conflict failed for {key}: {e}")
            return False

    def reconcile_faces_from_cloud(self):
        """对账：拉云端元数据清单 → 本地 diff → 差异拉取/删除（仅云边分离模式）。

        离线保护：本地 ``sync_status='pending'`` 表示有尚未上云的改动，
        此时即使云端版本不同也不覆盖、不删除，登记冲突交给后台裁决。
        """
        if not self._should_proxy_to_cloud():
            return True, "单机模式无需对账"
        device_id = getattr(self, 'device_id', None)
        try:
            resp = send_signed_request(
                'GET',
                f"{self._cloud_endpoint()}/api/face/sync/meta",
                self.config_manager,
                params={'device_id': device_id},
                timeout=15,
            )
            if resp.status_code != 200:
                return False, f"获取云端元数据失败 (HTTP {resp.status_code})"
            remote_meta = resp.json()
        except Exception as e:
            return False, f"获取云端元数据失败: {e}"

        local_meta = {f"{m['name']}\x00{m['device_id']}": m for m in self.get_face_meta(device_id)}
        remote_keys = set()
        added = updated = deleted = conflicts = 0

        for r in remote_meta:
            key = f"{r['name']}\x00{r['device_id']}"
            remote_keys.add(key)
            if key not in local_meta:
                if self._pull_single_face(r['name'], r['device_id']):
                    added += 1
                continue

            l = local_meta[key]
            if (r.get('updated_at') or '') == (l.get('updated_at') or ''):
                continue
            if (l.get('sync_status') or 'synced') == 'pending':
                # 本地有未上云的改动：不覆盖，登记「双方都改」
                if self._report_face_conflict(key, 'both_modified', l, r):
                    conflicts += 1
                continue
            if self._pull_single_face(r['name'], r['device_id']):
                updated += 1

        # 本地有、云端无：已同步过的按云端删除处理；本地 pending 的不能删，登记冲突
        for key, l in local_meta.items():
            if key in remote_keys:
                continue
            if (l.get('sync_status') or 'synced') == 'pending':
                if self._report_face_conflict(key, 'local_added_remote_missing', l, {}):
                    conflicts += 1
                continue
            self._delete_face_local_cache(l['name'], l['device_id'])
            deleted += 1

        logger.info(f"Reconcile complete: {added} added, {updated} updated, "
                    f"{deleted} deleted, {conflicts} conflicts")
        return True, f"对账完成: 新增 {added}, 更新 {updated}, 删除 {deleted}, 冲突 {conflicts}"

    def reconcile_faces_async(self):
        """后台异步对账（线程池执行，不阻塞调用方）"""
        if not self._should_proxy_to_cloud():
            return
        self._write_executor.submit(self.reconcile_faces_from_cloud)

    def set_admin_db(self, name):
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute("INSERT OR IGNORE INTO admins (user_name) VALUES (?)", (name,))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            logger.error(f"Failed to set admin in DB: {e}")
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def remove_admin_db(self, name):
        conn = None
        try:
            conn = sqlite3.connect(self.sqlite_path)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM admins WHERE user_name=?", (name,))
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            logger.error(f"Failed to remove admin from DB: {e}")
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

def _face_row_belongs_to_device(device_id_col, metadata, target_device) -> bool:
    target = str(target_device or '').strip()
    if not target:
        return True
    if isinstance(metadata, str):
        try:
            import json as _json
            metadata = _json.loads(metadata)
        except Exception:
            metadata = {}
    meta = metadata if isinstance(metadata, dict) else {}
    scope = str(meta.get('device_scope') or '').strip().lower()
    if scope == 'global':
        return True
    if scope == 'devices':
        try:
            from biometrics.device_scope import meta_allows_device
            return bool(meta_allows_device(meta, target))
        except Exception:
            bound = meta.get('bound_devices') or []
            if isinstance(bound, str):
                bound = [x.strip() for x in bound.replace('|', ',').split(',') if x.strip()]
            return target in bound
    # 未声明 device_scope / bound_devices 的历史行按统一口径视为全局可用
    # （与 biometrics.device_scope.meta_allows_device / meta_allows_web_login 保持一致），
    # 不能因 device_id 列登记的是某台设备号（如边缘回填的 caos-terminal-01）就排斥 Web 后台登录。
    if 'device_scope' not in meta and 'bound_devices' not in meta:
        return True
    dev_ids = [d.strip() for d in str(device_id_col or 'admin').split(',') if d.strip()]
    return 'admin' in dev_ids or target in dev_ids or target.upper() in [d.upper() for d in dev_ids]


class SyncDatabaseManager(DatabaseManagerBase):
    def __init__(self, database_path="./dd/face_database.pkl", sqlite_path="./dd/records.db", face_store=None):
        super().__init__(database_path, sqlite_path, face_store=face_store)
        self.database = self.load_faces_from_db()
        self.admin_users = self.load_admins_from_db()

    def add_face(self, name, embedding, face_image=None, groups='all', list_type='white', metadata=None, device_id=None, proxy=True):
        if device_id is None:
            device_id = getattr(self, 'device_id', 'admin')

        # 云边分离模式（边缘端）：离线拒绝，在线则代理到云端，成功后直写本地缓存
        # proxy=False 用于云端接收端自己写入（不能再代理回自己）
        if proxy and self._should_proxy_to_cloud():
            if not self._cloud_reachable():
                raise RuntimeError("未连接云端，人脸库只读，无法写入")
            self._push_face_to_cloud(name, embedding, face_image, groups, list_type, metadata, device_id)
            sync_status = 'synced'
        else:
            sync_status = 'pending'

        if name not in self.database:
            self.database[name] = []
        self.database[name] = [f for f in self.database[name] if f['device_id'] != device_id]
        self.database[name].append({
            'embedding': embedding,
            'groups': groups,
            'list_type': list_type,
            'metadata': metadata or {},
            'device_id': device_id
        })
        if face_image is not None:
            self.save_face_image(name, face_image, device_id)
        self.add_face_to_db(name, embedding, groups, list_type, metadata, device_id, sync_status=sync_status)
        self.add_system_log("INFO", f"Added face for user: {name}", "FaceManager")

    def delete_face(self, name, device_id=None, sync_status='pending_delete', proxy=True):
        # 云边分离模式（边缘端）：离线拒绝，在线则先删云端，成功后直删本地缓存
        # proxy=False 用于接收同步请求时本地落库，绝不再向外转发删除（防回声/自代理递归）
        if proxy and self._should_proxy_to_cloud():
            if not self._cloud_reachable():
                raise RuntimeError("未连接云端，人脸库只读，无法删除")
            self._delete_face_on_cloud(name, device_id)
            self._delete_face_local_cache(name, device_id)
            self.add_system_log("INFO", f"Deleted face for user: {name}", "FaceManager")
            return True

        if not proxy:
            # 接收端/本地权威落库：直接物理删除，不生成 pending_delete 墓碑，避免向云端回声重发删除。
            if name in self.database:
                if device_id:
                    self.database[name] = [f for f in self.database[name] if f['device_id'] != device_id]
                    self.delete_face_image(name, device_id)
                    self.delete_face_from_db(name, device_id)
                    if not self.database[name]:
                        del self.database[name]
                        if name in self.admin_users:
                            self.admin_users.remove(name)
                            self.remove_admin_db(name)
                    self.add_system_log("INFO", f"Deleted face locally (no proxy) for user: {name}", "FaceManager")
                    return True
                for f in self.database[name]:
                    self.delete_face_image(name, f['device_id'])
                self.delete_face_from_db(name)
                del self.database[name]
                if name in self.admin_users:
                    self.admin_users.remove(name)
                    self.remove_admin_db(name)
                self.add_system_log("INFO", f"Deleted all local faces (no proxy) for user: {name}", "FaceManager")
                return True
            return False

        if name in self.database:
            if device_id:
                self.database[name] = [f for f in self.database[name] if f['device_id'] != device_id]
                self.delete_face_image(name, device_id)
                # Instead of physical delete, mark as pending_delete
                self.mark_face_as_deleted(name, device_id, sync_status)
                if not self.database[name]:
                    del self.database[name]
                    if name in self.admin_users:
                        self.admin_users.remove(name)
                        self.remove_admin_db(name)
                self.add_system_log("INFO", f"Deleted face for user: {name} (Device: {device_id})", "FaceManager")
                return True
            else:
                for f in self.database[name]:
                    self.delete_face_image(name, f['device_id'])
                    self.mark_face_as_deleted(name, f['device_id'], sync_status)
                del self.database[name]
                if name in self.admin_users:
                    self.admin_users.remove(name)
                    self.remove_admin_db(name)
                self.add_system_log("INFO", f"Deleted all faces for user: {name}", "FaceManager")
                return True
        return False

    def get_all_names(self):
        return list(self.database.keys())

    def name_exists(self, name):
        return name in self.database

    def set_as_admin(self, name):
        if name in self.database:
            self.admin_users.add(name)
            self.set_admin_db(name)
            self.add_system_log("INFO", f"Set user as admin: {name}", "AuthManager")
            return True
        return False

    def is_admin(self, name):
        return name in self.admin_users

    def remove_admin(self, name):
        if name in self.admin_users:
            self.admin_users.remove(name)
            self.remove_admin_db(name)
            self.add_system_log("INFO", f"Removed admin rights from: {name}", "AuthManager")
            return True
        return False

    def _flat_face_rows(self):
        out = []
        if self.database:
            for name, face_list in self.database.items():
                for face in (face_list or []):
                    if isinstance(face, dict) and face.get('embedding') is not None:
                        out.append((name, face))
        return out

    def _local_face_row(self, device_id_col, metadata) -> bool:
        return _face_row_belongs_to_device(device_id_col, metadata, self.device_id)

    def _match_best_from_rows(self, embedding, threshold, device_id=None):
        flat = self._flat_face_rows()
        if device_id:
            flat = [(n, f) for n, f in flat
                    if _face_row_belongs_to_device(f.get('device_id', 'admin'), f.get('metadata'), device_id)]
        if not flat:
            return None, 0, None, None
        try:
            q = np.asarray(embedding, dtype=np.float32).reshape(-1)
            qn = float(np.linalg.norm(q)) or 1.0
            mat = np.asarray([np.asarray(f['embedding'], dtype=np.float32).reshape(-1) for _, f in flat], dtype=np.float32)
            norms = np.linalg.norm(mat, axis=1)
            norms[norms == 0] = 1.0
            sims = (mat @ q) / (norms * qn)
            bi = int(np.argmax(sims))
            sim = float(sims[bi])
        except Exception:
            return None, 0, None, None
        if (1.0 - sim) < float(threshold):
            n, f0 = flat[bi]
            return n, sim, f0.get('groups', 'all'), f0.get('list_type', 'white')
        return None, 0, None, None

    def build_nn_model(self):
        if not self.database:
            return None, []
        embeddings = []
        names = []
        for name, face_list in self.database.items():
            for face in face_list:
                embeddings.append(face['embedding'])
                names.append(name)
        if not embeddings:
            return None, []
        nn_model = NearestNeighbors(n_neighbors=1, metric="cosine")
        nn_model.fit(embeddings)
        return nn_model, names

    def find_best_match(self, embedding, threshold=0.6, device_id=None):
        return self._match_best_from_rows(embedding, threshold, device_id=device_id)

    def sync_faces_from_remote(self, host, port, protocol='http'):
        try:
            url = f"{protocol}://{host}:{port}/api/face/sync/all?device_id={self.device_id}"
            logger.info(f"Syncing faces from {url}...")
            response = send_signed_request(
                'GET', url, self.config_manager, timeout=60
            )
            
            if response.status_code == 200:
                users = response.json()
                count = 0
                updated = 0
                remote_names = set()
                
                for user in users:
                    name = user['name']
                    remote_names.add(name)
                    # Handle embedding list to numpy
                    embedding_list = user['embedding']
                    embedding = np.array(embedding_list, dtype=np.float32)
                    
                    groups = user.get('groups', 'all')
                    list_type = user.get('list_type', 'white')
                    metadata = user.get('metadata', {})
                    is_admin = user.get('is_admin', False)
                    face_image_b64 = user.get('face_image')
                    device_id = user.get('device_id', 'admin')
                    
                    # Check if this face belongs to this device (device_scope global/devices, multi-device list, 'admin' global mirror)
                    if not self._local_face_row(device_id, metadata):
                        continue
                    
                    exists = self.name_exists(name)
                    
                    # Update Memory
                    if name not in self.database:
                        self.database[name] = []
                    self.database[name] = [f for f in self.database[name] if f['device_id'] != device_id]
                    self.database[name].append({
                        'embedding': embedding,
                        'groups': groups,
                        'list_type': list_type,
                        'metadata': metadata,
                        'device_id': device_id
                    })
                    
                    # Update SQLite
                    # If the face is from ANOTHER device, we just save it as 'synced' locally so it doesn't push back
                    # If the face is from OUR device, it might be already 'pending' or 'synced', we shouldn't overwrite 
                    # a 'pending' state with 'synced' just from pulling, unless we want to confirm it's synced.
                    # But the server has it, so it IS synced.
                    self.add_face_to_db(name, embedding, groups, list_type, metadata, device_id, sync_status='synced')
                    
                    # Save Image
                    if face_image_b64:
                        try:
                            img_data = base64.b64decode(face_image_b64)
                            nparr = np.frombuffer(img_data, np.uint8)
                            face_image = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
                            if face_image is not None:
                                self.save_face_image(name, face_image, device_id)
                        except Exception as ie:
                            logger.error(f"Image save error for {name}: {ie}")
                            
                    # Admin
                    if is_admin:
                        self.set_as_admin(name)
                    else:
                        if self.is_admin(name):
                            self.remove_admin(name)
                            
                    if exists:
                        updated += 1
                    else:
                        count += 1
                        
                # Handle deletions: Remove local faces that are not on the remote server
                # BUT wait! We only want to delete them if they have already been synced to the server.
                # If a local face is 'pending' (newly created locally), we MUST NOT delete it.
                
                # Logic:
                # 1. Get all local faces
                # 2. For each local face, check if it exists in remote list (match name AND device_id)
                # 3. If not in remote list AND sync_status is 'synced', then delete it.
                
                sqlite_conn = sqlite3.connect(self.sqlite_path)
                sqlite_cursor = sqlite_conn.cursor()
                
                # Get all local faces with device_id and sync_status
                sqlite_cursor.execute("SELECT user_name, device_id, sync_status FROM faces")
                local_faces = sqlite_cursor.fetchall() # list of (name, device_id, sync_status)
                
                deleted_count = 0
                
                # Build remote set for fast lookup: (name, device_id)
                remote_face_set = set()
                for user in users:
                    r_name = user['name']
                    r_device_id = str(user.get('device_id', 'admin'))
                    r_meta = user.get('metadata', {})
                    if _face_row_belongs_to_device(r_device_id, r_meta, self.device_id):
                        remote_face_set.add((r_name, r_device_id))
                        for dev in r_device_id.split(','):
                            if dev.strip():
                                remote_face_set.add((r_name, dev.strip()))

                logger.info(f"Remote faces count: {len(remote_face_set)}. Local faces count: {len(local_faces)}")
                

                for l_name, l_device_id, l_sync_status in local_faces:
                    l_device_id = str(l_device_id or 'admin')
                    l_dev_ids = [d.strip() for d in l_device_id.split(',') if d.strip()]
                    belongs_to_us = (self.device_id in l_dev_ids) or (l_device_id == 'admin' and self.device_id != 'admin')
                    # Only clean local 'synced' cache rows missing on remote; never delete 'pending' rows; always proxy=False to avoid cloud echo deletes.
                    if belongs_to_us and (l_name, l_device_id) not in remote_face_set:
                        if l_sync_status == 'synced':
                            if l_name in self.database:
                                has_device = any(f.get('device_id', 'admin') == l_device_id for f in self.database[l_name])
                                if has_device:
                                    try:
                                        self.delete_face(l_name, l_device_id, proxy=False)
                                    except TypeError:
                                        self.delete_face(l_name, l_device_id)
                                    deleted_count += 1
                        elif l_sync_status == 'pending':
                            pass

                sqlite_conn.close()
                        
                logger.info(f"Sync complete: {count} new, {updated} updated, {deleted_count} deleted")
                return True, f"同步成功: 新增 {count}, 更新 {updated}, 删除 {deleted_count}。本地新录入数据仍保留。"
            else:
                return False, f"HTTP Error: {response.status_code}"
        except Exception as e:
            logger.error(f"Sync faces failed: {e}")
            return False, f"同步失败: {str(e)}"

    def _add_face_sync(self, name, embedding, groups='all', list_type='white'):
        self.add_face(name, embedding, groups=groups, list_type=list_type)

class AsyncDatabaseManager(DatabaseManagerBase):
    def __init__(self, database_path="./dd/face_database.pkl", sqlite_path="./dd/records.db", face_store=None):
        super().__init__(database_path, sqlite_path, face_store=face_store)
        self.database = self.load_faces_from_db()
        self.admin_users = self.load_admins_from_db()

    def add_face(self, name, embedding, face_image=None, groups='all', list_type='white', metadata=None, device_id=None):
        if device_id is None:
            device_id = getattr(self, 'device_id', 'admin')
        # 云边分离模式（边缘端）：离线拒绝，在线则代理到云端，成功后直写本地缓存
        if self._should_proxy_to_cloud():
            if not self._cloud_reachable():
                raise RuntimeError("未连接云端，人脸库只读，无法写入")
            self._push_face_to_cloud(name, embedding, face_image, groups, list_type, metadata, device_id)
            sync_status = 'synced'
        else:
            sync_status = 'pending'
        self._add_face_sync(name, embedding, groups, list_type, metadata, device_id, sync_status=sync_status)
        if face_image is not None:
            self.save_face_image(name, face_image, device_id)

    async def add_face_async(self, name, embedding, groups='all', list_type='white', metadata=None, device_id=None):
        if device_id is None:
            device_id = getattr(self, 'device_id', 'admin')
        await asyncio.to_thread(self._add_face_sync, name, embedding, groups, list_type, metadata, device_id)

    def _add_face_sync(self, name, embedding, groups='all', list_type='white', metadata=None, device_id=None, sync_status='pending'):
        if device_id is None:
            device_id = getattr(self, 'device_id', 'admin')
        try:
            if name not in self.database:
                self.database[name] = []
            
            # Remove existing face for this device_id
            self.database[name] = [f for f in self.database[name] if f['device_id'] != device_id]
            
            self.database[name].append({
                'embedding': embedding,
                'groups': groups,
                'list_type': list_type,
                'metadata': metadata or {},
                'device_id': device_id
            })
            self.add_face_to_db(name, embedding, groups, list_type, metadata, device_id, sync_status=sync_status)
            self.add_system_log("INFO", f"Added face for user: {name} (Device: {device_id})", "FaceManager")
        except Exception as e:
            logger.error(f"Failed to add face: {e}")
            raise e

    async def delete_face_async(self, name, device_id=None):
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor() as executor:
            return await loop.run_in_executor(executor, self._delete_face_sync, name, device_id)

    def _delete_face_sync(self, name, device_id=None, proxy=True):
        # 云边分离模式（边缘端）：离线拒绝，在线则先删云端，成功后直删本地缓存
        if proxy and self._should_proxy_to_cloud():
            if not self._cloud_reachable():
                raise RuntimeError("未连接云端，人脸库只读，无法删除")
            self._delete_face_on_cloud(name, device_id)
            self._delete_face_local_cache(name, device_id)
            self.add_system_log("INFO", f"Deleted face for user: {name}", "FaceManager")
            return True

        if name in self.database:
            if device_id:
                self.database[name] = [f for f in self.database[name] if f['device_id'] != device_id]
                self.delete_face_image(name, device_id)
                self.delete_face_from_db(name, device_id)
                if not self.database[name]:
                    del self.database[name]
                    if name in self.admin_users:
                        self.admin_users.remove(name)
                        self.remove_admin_db(name)
                self.add_system_log("INFO", f"Deleted face for user: {name} (Device: {device_id})", "FaceManager")
                return True
            else:
                for f in self.database[name]:
                    self.delete_face_image(name, f['device_id'])
                del self.database[name]
                if name in self.admin_users:
                    self.admin_users.remove(name)
                    self.remove_admin_db(name)
                self.delete_face_from_db(name)
                self.add_system_log("INFO", f"Deleted all faces for user: {name}", "FaceManager")
                return True
        return False

    def delete_face(self, name, device_id=None, proxy=True):
        return self._delete_face_sync(name, device_id, proxy=proxy)

    def get_all_names(self):
        return list(self.database.keys())

    def name_exists(self, name):
        return name in self.database

    async def set_as_admin_async(self, name):
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor() as executor:
            return await loop.run_in_executor(executor, self._set_as_admin_sync, name)

    def _set_as_admin_sync(self, name):
        if name in self.database:
            self.admin_users.add(name)
            self.set_admin_db(name)
            self.add_system_log("INFO", f"Set user as admin: {name}", "AuthManager")
            return True
        return False

    def set_as_admin(self, name):
        return self._set_as_admin_sync(name)

    def remove_admin(self, name):
        return self._remove_admin_sync(name)

    def is_admin(self, name):
        return name in self.admin_users

    async def remove_admin_async(self, name):
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor() as executor:
            return await loop.run_in_executor(executor, self._remove_admin_sync, name)

    def _remove_admin_sync(self, name):
        if name in self.admin_users:
            self.admin_users.remove(name)
            self.remove_admin_db(name)
            self.add_system_log("INFO", f"Removed admin rights from: {name}", "AuthManager")
            return True
        return False

    def _flat_face_rows(self):
        out = []
        if self.database:
            for name, face_list in self.database.items():
                for face in (face_list or []):
                    if isinstance(face, dict) and face.get('embedding') is not None:
                        out.append((name, face))
        return out

    def _local_face_row(self, device_id_col, metadata) -> bool:
        return _face_row_belongs_to_device(device_id_col, metadata, self.device_id)

    def _match_best_from_rows(self, embedding, threshold, device_id=None):
        flat = self._flat_face_rows()
        if device_id:
            flat = [(n, f) for n, f in flat
                    if _face_row_belongs_to_device(f.get('device_id', 'admin'), f.get('metadata'), device_id)]
        if not flat:
            return None, 0, None, None
        try:
            q = np.asarray(embedding, dtype=np.float32).reshape(-1)
            qn = float(np.linalg.norm(q)) or 1.0
            mat = np.asarray([np.asarray(f['embedding'], dtype=np.float32).reshape(-1) for _, f in flat], dtype=np.float32)
            norms = np.linalg.norm(mat, axis=1)
            norms[norms == 0] = 1.0
            sims = (mat @ q) / (norms * qn)
            bi = int(np.argmax(sims))
            sim = float(sims[bi])
        except Exception:
            return None, 0, None, None
        if (1.0 - sim) < float(threshold):
            n, f0 = flat[bi]
            return n, sim, f0.get('groups', 'all'), f0.get('list_type', 'white')
        return None, 0, None, None

    def build_nn_model(self):
        if not self.database:
            return None, []
        embeddings = []
        names = []
        for name, face_list in self.database.items():
            for face in face_list:
                embeddings.append(face['embedding'])
                names.append(name)
        if not embeddings:
            return None, []
        nn_model = NearestNeighbors(n_neighbors=1, metric="cosine")
        nn_model.fit(embeddings)
        return nn_model, names

    async def find_best_match_async(self, embedding, threshold=0.6):
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor() as executor:
            return await loop.run_in_executor(executor, self._find_best_match_sync, embedding, threshold)

    def _find_best_match_sync(self, embedding, threshold, device_id=None):
        return self._match_best_from_rows(embedding, threshold, device_id=device_id)

    def find_best_match(self, embedding, threshold=0.6, device_id=None):
        return self._find_best_match_sync(embedding, threshold, device_id)

    def sync_faces_from_remote(self, host, port, protocol='http'):
        # Use sync logic but wrapped if needed, or just block (it's a maintenance task)
        try:
            url = f"{protocol}://{host}:{port}/api/face/sync/all?device_id={self.device_id}"
            logger.info(f"AsyncManager: Syncing faces from {url}...")
            response = send_signed_request(
                'GET', url, self.config_manager, timeout=60
            )
            
            if response.status_code == 200:
                users = response.json()
                count = 0
                updated = 0
                remote_names = set()
                
                for user in users:
                    name = user['name']
                    remote_names.add(name)
                    embedding_list = user['embedding']
                    embedding = np.array(embedding_list, dtype=np.float32)
                    
                    groups = user.get('groups', 'all')
                    list_type = user.get('list_type', 'white')
                    metadata = user.get('metadata', {})
                    is_admin = user.get('is_admin', False)
                    face_image_b64 = user.get('face_image')
                    device_id = user.get('device_id', 'admin')
                    
                    # Check if this face belongs to this device (device_scope global/devices, multi-device list, 'admin' global mirror)
                    if not self._local_face_row(device_id, metadata):
                        continue
                    
                    exists = self.name_exists(name)
                    
                    # Update Memory
                    if name not in self.database:
                        self.database[name] = []
                    self.database[name] = [f for f in self.database[name] if f['device_id'] != device_id]
                    self.database[name].append({
                        'embedding': embedding,
                        'groups': groups,
                        'list_type': list_type,
                        'metadata': metadata,
                        'device_id': device_id
                    })
                    
                    # Update SQLite
                    self.add_face_to_db(name, embedding, groups, list_type, metadata, device_id, sync_status='synced')
                    
                    # Save Image
                    if face_image_b64:
                        try:
                            img_data = base64.b64decode(face_image_b64)
                            nparr = np.frombuffer(img_data, np.uint8)
                            face_image = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
                            if face_image is not None:
                                self.save_face_image(name, face_image, device_id)
                        except Exception as ie:
                            logger.error(f"Image save error for {name}: {ie}")
                            
                    # Admin
                    if is_admin:
                        self.set_as_admin(name)
                    else:
                        if self.is_admin(name):
                            self.remove_admin(name)
                            
                    if exists:
                        updated += 1
                    else:
                        count += 1
                        
                # Handle deletions: Remove local faces that are not on the remote server
                # Logic:
                # 1. Get all local faces
                # 2. For each local face, check if it exists in remote list (match name AND device_id)
                # 3. If not in remote list AND sync_status is 'synced', then delete it.
                
                sqlite_conn = sqlite3.connect(self.sqlite_path)
                sqlite_cursor = sqlite_conn.cursor()
                
                # Get all local faces with device_id and sync_status
                sqlite_cursor.execute("SELECT user_name, device_id, sync_status FROM faces")
                local_faces = sqlite_cursor.fetchall() # list of (name, device_id, sync_status)
                
                deleted_count = 0
                
                # Build remote set for fast lookup: (name, device_id)
                remote_face_set = set()
                for user in users:
                    r_name = user['name']
                    r_device_id = str(user.get('device_id', 'admin'))
                    r_meta = user.get('metadata', {})
                    if _face_row_belongs_to_device(r_device_id, r_meta, self.device_id):
                        remote_face_set.add((r_name, r_device_id))
                        for dev in r_device_id.split(','):
                            if dev.strip():
                                remote_face_set.add((r_name, dev.strip()))


                for l_name, l_device_id, l_sync_status in local_faces:
                    l_device_id = str(l_device_id or 'admin')
                    l_dev_ids = [d.strip() for d in l_device_id.split(',') if d.strip()]
                    belongs_to_us = (self.device_id in l_dev_ids) or (l_device_id == 'admin' and self.device_id != 'admin')
                    # Only clean local 'synced' cache rows missing on remote; never delete 'pending' rows; always proxy=False to avoid cloud echo deletes.
                    if belongs_to_us and (l_name, l_device_id) not in remote_face_set:
                        if l_sync_status == 'synced':
                            if l_name in self.database:
                                has_device = any(f.get('device_id', 'admin') == l_device_id for f in self.database[l_name])
                                if has_device:
                                    try:
                                        self.delete_face(l_name, l_device_id, proxy=False)
                                    except TypeError:
                                        self.delete_face(l_name, l_device_id)
                                    deleted_count += 1
                        elif l_sync_status == 'pending':
                            pass

                sqlite_conn.close()
                        
                logger.info(f"AsyncManager: Sync complete: {count} new, {updated} updated, {deleted_count} deleted")
                return True, f"同步成功: 新增 {count}, 更新 {updated}, 删除 {deleted_count}。本地新录入数据仍保留。"
            else:
                return False, f"HTTP Error: {response.status_code}"
        except Exception as e:
            logger.error(f"Sync faces failed: {e}")
            return False, f"同步失败: {str(e)}"
