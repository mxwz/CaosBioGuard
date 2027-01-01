import sys
import os

# 受控后台子进程防孤儿：仅当 launch.py 注入 CAOS_PDEATHSIG=1 时生效（pytest 直接 import 不触发）
if os.environ.get('CAOS_PDEATHSIG') == '1':
    try:
        _root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if _root_dir not in sys.path:
            sys.path.insert(0, _root_dir)
        from process_guard import arm_parent_death_signal as _arm_pds
        _exp_ppid = int(str(os.environ.get('CAOS_LAUNCHER_PID') or '0') or 0) or None
        _arm_pds(expected_ppid=_exp_ppid)
    except Exception:
        pass
import json
import logging
import hmac
import secrets
import hashlib
import ipaddress
import base64
import configparser
import time
import threading
from collections import deque
import atexit
from typing import List, Optional
from functools import wraps
from datetime import timedelta
from urllib.parse import urlparse
from flask import Flask, render_template, request, jsonify, redirect, url_for, flash, send_from_directory, session, Response
from werkzeug.utils import secure_filename
import cv2
import numpy as np
from dotenv import load_dotenv, find_dotenv

def _verify_caos_origin():
    """System origin verification watermark"""
    return "CAOS-BIOGUARD-WEBADMIN-WATERMARK-2026-X79-UNAUTHORIZED-USE-PROHIBITED"

# Add parent directory to path to import managers
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from managers import SyncDatabaseManager, ConfigManager, DatabaseLogHandler, LocalFaceStore, CloudFaceStore, FaceStoreRegistry, auto_migrate_local_faces_to_cloud, migrate_cloud_faces_to_local, check_cloud_mode_switch
from agent_tools.tools import agent_bp, init_agent_tools, build_tool_registry
from agent_tools.mcp import mcp_bp
from agent_tools import build_catalog, build_assistant, build_agency, build_mind
from notify import init_notify_center, get_notify_center, Event
from registry import init_registry_center, get_registry_center
from biometrics import BioSample, BioTemplate, CaptureRepository
from biometrics.sync_server import init_sync_receiver

config_manager = ConfigManager()
app = Flask(__name__)


def _max_upload_bytes() -> int:
    """全局请求体上限（默认 256 MiB，可经 [WebAdmin] max_upload_mb 调整，范围 64..4096 MiB）。"""
    try:
        mb = int((config_manager.get_section('WebAdmin') or {}).get('max_upload_mb') or 256)
    except Exception:
        mb = 256
    return max(64, min(4096, mb)) * 1024 * 1024


app.config.setdefault('MAX_CONTENT_LENGTH', _max_upload_bytes())


def _resolve_flask_secret(cm):
    value = os.environ.get('CAOS_FLASK_SECRET_KEY')
    if not value:
        value = str((cm.get_section('Security') or {}).get('flask_secret_key') or '')
    if value:
        return value
    if os.environ.get('FLASK_ENV', 'development').lower() == 'production':
        raise RuntimeError('生产环境必须设置 CAOS_FLASK_SECRET_KEY 或 [Security] flask_secret_key')
    logging.getLogger(__name__).warning('未配置 Flask 密钥，开发环境使用临时随机密钥，重启后会话失效')
    return secrets.token_hex(32)


app.secret_key = _resolve_flask_secret(config_manager)
app.config.setdefault('SESSION_COOKIE_SAMESITE', 'Lax')
app.config.setdefault('SESSION_COOKIE_HTTPONLY', True)

# Initialize managers
# Ensure we are using absolute paths based on the project root
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The data is located in sideUI/dd and sideUI/face_images
DATA_ROOT = os.environ.get('CAOS_DATA_DIR', '').strip() or BASE_DIR
DB_PATH = os.path.join(DATA_ROOT, "sideUI", "dd", "face_database.pkl")
SQLITE_PATH = os.path.join(DATA_ROOT, "sideUI", "dd", "records.db")
FACE_IMAGES_DIR = os.path.join(DATA_ROOT, "sideUI", "face_images")
UPLOAD_FOLDER = os.path.join(DATA_ROOT, "web_admin", "uploads")

# 云边同步接收端：边缘端 POST /api/sync/events（HMAC + 幂等），落在本地 SQLite
SYNC_INBOX_PATH = os.path.join(DATA_ROOT, "dd", "sync_inbox.db")
sync_inbox = init_sync_receiver(app, config_manager, SYNC_INBOX_PATH)

# 云端→单机模式切换检测：enabled 从 True 变为 False 时，自动反向迁移（MySQL+R2 → 本地 SQLite+目录）
# 必须在 face_store / db_manager 构造前执行，确保后续用本地后端加载到迁移后的数据
switched_to_standalone, current_enabled = check_cloud_mode_switch(config_manager)
if switched_to_standalone:
    try:
        cloud_store = CloudFaceStore(config_manager)
        if migrate_cloud_faces_to_local(config_manager, cloud_store, SQLITE_PATH, FACE_IMAGES_DIR, DB_PATH):
            config_manager.set_cloud_enabled_last(current_enabled)
            logging.getLogger(__name__).info("已从云端模式切换为单机模式，人脸数据已自动迁回本地")
        else:
            logging.getLogger(__name__).error("云端→单机反向迁移失败，本地保持原状，请检查 [MySQL]/[S3] 配置")
    except Exception as e:
        logging.getLogger(__name__).error(f"云端→单机反向迁移异常：{e}")
else:
    # 非切换场景：仅同步记录本次状态，避免重复触发
    config_manager.set_cloud_enabled_last(current_enabled)

# 根据 [Cloud] enabled 选择人脸存储后端：本地 SQLite / 云端 MySQL+R2。
# 边缘端也会把 [Cloud] enabled 打开表示“连远端云端”，但边缘没有 MySQL，
# 此时必须继续用本地 SQLite；只有配了 MySQL 才切 CloudFaceStore。
use_cloud_store = config_manager.use_cloud_face_store()
if use_cloud_store:
    face_store = CloudFaceStore(config_manager)
else:
    face_store = LocalFaceStore(config_manager, SQLITE_PATH, FACE_IMAGES_DIR, DB_PATH)

# 云边分离模式下：云端人脸库为空时，自动把本地 SQLite + 图片目录迁移到云端 MySQL + R2（无需手动操作）
# 必须在 db_manager 创建前执行，确保内存人脸库加载到迁移后的数据
if use_cloud_store:
    try:
        auto_migrate_local_faces_to_cloud(
            config_manager, face_store, SQLITE_PATH, FACE_IMAGES_DIR, DB_PATH
        )
    except Exception as e:
        logging.getLogger(__name__).error(f"人脸数据自动迁移失败，请检查 [MySQL]/[S3] 配置：{e}")

db_manager = SyncDatabaseManager(database_path=DB_PATH, sqlite_path=SQLITE_PATH, face_store=face_store)
# Override face_images_dir to be absolute (LocalFaceStore 已拿到绝对路径，此处保持属性一致)
db_manager.face_images_dir = FACE_IMAGES_DIR
if not os.path.exists(FACE_IMAGES_DIR):
    os.makedirs(FACE_IMAGES_DIR)
capture_repo = CaptureRepository(
    os.path.join(DATA_ROOT, 'dd', 'capture_versions.db'),
    config_manager=config_manager,
)


def _project_sync_event(device_id: str, event_type: str, payload: dict,
                        created_at: float) -> None:
    """把边缘同步事件落成可查询的数据：刷新设备在线状态 + 写记录表。"""
    device_id = (device_id or '').strip()
    if device_id:
        client_ip = ''
        try:
            from flask import has_request_context, request
            if has_request_context():
                # 使用 TrustedProxyMiddleware 已按代理共享令牌与可信链清洗后的 remote_addr；
                # 直接取原始 X-Forwarded-For 最左段会把客户端伪造的前缀当成真实设备 IP。
                client_ip = (request.remote_addr or '').strip()
        except Exception:
            client_ip = ''
        # 端侧常把云端地址写成 127.0.0.1（同一台机器），回环地址对详情/摄像头没用，换成本机局域网 IP
        if client_ip in ('127.0.0.1', '::1', 'localhost'):
            try:
                from managers import detect_lan_ip
                client_ip = detect_lan_ip()
            except Exception:
                client_ip = ''
        db_manager.touch_device(device_id, ip=client_ip)
    if event_type in ('attendance', 'access'):
        db_manager.add_sync_record(device_id, event_type, payload)
        # 认知运行时（Mind）：把同步落库的认证事件投递到进程内事件总线（观察模式）。
        # 投递失败绝不能影响同步投影；幂等键与边缘 outbox 的组成一致，重放只会计入一次。
        try:
            from agent_tools.mind.bus import emit_global
            passed = bool(payload.get('passed'))
            subject = str(payload.get('subject') or '')
            modality = str(payload.get('modality') or '')
            raw_ts = payload.get('ts')
            try:
                event_ts = float(raw_ts)
            except (TypeError, ValueError):
                event_ts = float(created_at or 0) or None
            emit_global(
                'auth.passed' if passed else 'auth.denied',
                node=device_id, source='sync', ts=event_ts,
                payload={
                    'subject': subject,
                    'modality': modality,
                    'purpose': str(payload.get('purpose') or event_type),
                    'passed': passed,
                    'score': payload.get('score'),
                    'liveness': payload.get('liveness'),
                    'detail': str(payload.get('detail') or ''),
                },
                dedupe_key=(
                    f"mind:{device_id}:{event_type}:{raw_ts}:"
                    f"{subject}:{modality}:{int(passed)}"
                ),
            )
        except Exception:
            logging.getLogger(__name__).warning('认知运行时事件投递失败', exc_info=True)


# 同步接收端只负责收件去重，投影到业务表由这里挂上去
sync_inbox.project = _project_sync_event


def _edge_apply_conflict_command(command: dict) -> tuple[bool, str]:
    """执行云端下发的冲突裁决：use_remote 删本地，keep_local 重新推云端。"""
    from managers import send_signed_request  # 延迟导入，避免模块循环
    payload = command.get('payload') or {}
    object_key = str(payload.get('object_key') or '')
    resolution = str(payload.get('resolution') or '')
    if '\x00' not in object_key:
        return False, 'object_key 格式错误'
    name, device_id = object_key.split('\x00', 1)

    if resolution == 'use_remote':
        db_manager._delete_face_local_cache(name, device_id or None)
        return True, '已按云端版本删除本地缓存'

    if resolution == 'keep_local':
        faces = db_manager.database.get(name) or []
        target = next((f for f in faces if (f.get('device_id') or 'admin') == (device_id or 'admin')), None)
        if target is None:
            return False, '本地已找不到该人脸，无法保留'
        image = db_manager.load_face_image(name, device_id or 'admin')
        db_manager._push_face_to_cloud(
            name, target['embedding'], image, target.get('groups', 'all'),
            target.get('list_type', 'white'), target.get('metadata') or {}, device_id or 'admin')
        db_manager.add_face_to_db(
            name, target['embedding'], target.get('groups', 'all'),
            target.get('list_type', 'white'), target.get('metadata') or {},
            device_id or 'admin', sync_status='synced')
        return True, '已把本地版本重新推送到云端'

    return False, f'未知裁决：{resolution}'


def _edge_sync_section() -> tuple[dict, object]:
    """返回边缘同步应使用的 [Sync] 配置（含 edge 角色且由 launch.py 运行时注入时读 edge.ini）。

    每次从磁盘重读 ini，确保后台修改 endpoint / device_id / secret 后无需重启即可生效。
    """
    import configparser as _cp
    from managers import edge_sync_config_manager
    cm = edge_sync_config_manager(config_manager)
    path = str(getattr(cm, 'config_path', '') or '')
    if path and os.path.exists(path):
        try:
            parser = _cp.ConfigParser()
            parser.read(path, encoding='utf-8')
            return dict(parser.items('Sync')) if parser.has_section('Sync') else {}, cm
        except Exception:
            pass
    return dict(config_manager.get_section('Sync') or {}), cm


def _edge_command_loop() -> None:
    """边缘轮询云端命令；从 edge.ini（或本进程 [Sync]）读 endpoint，并携带设备私钥签名与归属 device_id。"""
    from managers import send_signed_request, local_edge_device_headers
    import time as _time
    while True:
        section, cm_for_sign = _edge_sync_section()
        endpoint = str(section.get('endpoint') or '').strip()
        device_id = str(section.get('device_id') or '').strip()
        if not endpoint:
            _time.sleep(10)
            continue
        cmd_params = {'device_id': device_id} if device_id else {}
        base = endpoint.split('/api/sync/')[0].rstrip('/')
        try:
            dev_headers = local_edge_device_headers(cm_for_sign)
            resp = send_signed_request(
                'GET', f'{base}/api/sync/commands', cm_for_sign,
                params=cmd_params, timeout=10, extra_headers=dev_headers)
            if resp.status_code != 200:
                _time.sleep(10)
                continue
            for cmd in resp.json().get('data') or []:
                try:
                    cmd_type = str((cmd or {}).get('type') or '')
                    if cmd_type.startswith('mind.'):
                        # 认知运行时语音接管：mind.play / mind.live.{start,turn,end}
                        from agent_tools.mind.edge import get_edge_executor
                        ok, message = get_edge_executor().handle(cmd)
                    else:
                        ok, message = _edge_apply_conflict_command(cmd)
                except Exception as exc:  # noqa: BLE001
                    ok, message = False, f'执行异常：{exc}'
                ack_body = {'ok': ok, 'message': message}
                if device_id:
                    ack_body['device_id'] = device_id
                # mind.live.listen 需要先把 1-8 秒麦克风录音传完再回执，单独放宽超时
                ack_timeout = 30 if cmd_type == 'mind.live.listen' else 10
                send_signed_request(
                    'POST', f"{base}/api/sync/commands/{cmd['id']}/ack", cm_for_sign,
                    json=ack_body, params=cmd_params,
                    extra_headers=local_edge_device_headers(cm_for_sign) or dev_headers, timeout=ack_timeout)
        except Exception:
            pass
        _time.sleep(10)


def _should_start_edge_command_loop() -> bool:
    env_services = str(os.environ.get('CAOS_NODE_SERVICES') or '').strip()
    if env_services:
        roles = {s.strip().lower() for s in env_services.split(',') if s.strip()}
        return 'edge' in roles
    return bool(config_manager.get_cloud_enabled() and not use_cloud_store)


if _should_start_edge_command_loop():
    import threading as _threading
    _threading.Thread(target=_edge_command_loop, name='sync-commands', daemon=True).start()

# Agent 工具层：复用云端单例，作为独立 Blueprint 注册
def _agent_face_encoder(img_bytes):
    """对话式录入人脸时的编码器：解码图片 → 人脸检测 → 返回嵌入。

    只有真的调用「新增人脸」工具时才会触发模型加载，平时不占内存。
    """
    import numpy as _np
    import cv2 as _cv2

    img = _cv2.imdecode(_np.frombuffer(img_bytes, _np.uint8), _cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError('无效的图片文件')
    if not hasattr(app, 'face_app') or app.face_app is None:
        load_face_model()
    faces = app.face_app.get(img)
    return img, [
        {
            'embedding': face.embedding,
            'det_score': float(getattr(face, 'det_score', 0.8) or 0.8),
        }
        for face in faces
    ]


init_agent_tools(db_manager, config_manager, face_store,
                 face_encoder=_agent_face_encoder, capture_repo=capture_repo)
app.register_blueprint(agent_bp)
# MCP 适配层：与 OpenAPI 复用同一批工具，供 Claude/Cursor/Dify 等 MCP 客户端消费
app.register_blueprint(mcp_bp)

# 多生物特征 API：Web / 手机 PWA / 微信小程序共用（Bearer token 或管理员 session）
from web_admin.biometric_api import create_biometric_blueprint
_biometric_bp = create_biometric_blueprint(config_manager, BASE_DIR)


def _provide_face_subjects():
    """供多因子人员列表补充纯人脸名册（人脸主档在 db_manager / face_store，不在 biometrics.db）。"""
    names = set()
    try:
        meta = db_manager.get_face_meta(None) or {}
        if isinstance(meta, dict):
            names.update(str(k) for k in meta.keys() if k)
    except Exception:
        pass
    try:
        db = getattr(db_manager, 'database', None)
        if isinstance(db, dict):
            names.update(str(k) for k in db.keys() if k)
    except Exception:
        pass
    return sorted(names)


_biometric_bp.face_subjects_provider = _provide_face_subjects
app.register_blueprint(_biometric_bp)

from web_admin.features_api import (create_features_blueprint, match_login_modality,
                                    verify_signature_login, _read_wav)
from web_admin.admin_roles import (DEFAULT_ADMIN_MODALITIES, get_role, load_roles,
                                   normalize_login_modalities)
from web_admin import admin_security
app.register_blueprint(create_features_blueprint(config_manager, BASE_DIR))


def _bio_sync_apply_action(action: str, payload: dict, operator: str) -> dict:
    """云端接收边缘代理写后在本地权威库执行（proxy_if_edge=False，防二次代理回环）。"""
    from biometrics.store import BioTemplateStore
    from web_admin import feature_ops as _fops
    store = BioTemplateStore(os.path.join(BASE_DIR, 'dd', 'biometrics.db'),
                             config_manager=config_manager)
    ctx = _fops.FeatureContext(BASE_DIR, config_manager, store=store)
    _st, _res = _fops.run_action(ctx, action, payload or {}, operator, proxy_if_edge=False)
    _res = dict(_res or {})
    _res['_status'] = int(_st)
    return _res


from web_admin import feature_sync as _feature_sync
_feature_sync.register_sync_routes(
    app, config_manager, BASE_DIR, _bio_sync_apply_action,
    store_factory=lambda: __import__('biometrics.store', fromlist=['BioTemplateStore']).BioTemplateStore(
        os.path.join(BASE_DIR, 'dd', 'biometrics.db'), config_manager=config_manager),
    db_manager_getter=lambda: db_manager,
)
from web_admin.mobile_api import create_mobile_blueprint
app.register_blueprint(create_mobile_blueprint(config_manager, db_manager, BASE_DIR))
# 移动管理端聚合接口：Web 后台核心运营能力的移动端 JSON 入口
# 该模块属于移动端可选组件，缺失时不影响 Web 后台主流程启动
try:
    from web_admin.mobile_admin_api import create_mobile_admin_blueprint
except ImportError:
    create_mobile_admin_blueprint = None
if create_mobile_admin_blueprint is not None:
    app.register_blueprint(create_mobile_admin_blueprint(config_manager, db_manager, BASE_DIR))
# 边缘机位只读服务：云端远程「检测机位 + 看快照」的数据来源，由边缘单元提供
from web_admin.edge_camera import create_edge_camera_blueprint
from web_admin import cloud_devices
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.exceptions import InvalidSignature
app.register_blueprint(create_edge_camera_blueprint(config_manager, BASE_DIR))
# 边缘指纹采集器服务：云端经边缘单元管理拔插式指纹采集器（注册/选用/参数）
from web_admin.edge_fingerprint import create_edge_fingerprint_blueprint
app.register_blueprint(create_edge_fingerprint_blueprint(config_manager, BASE_DIR))
# 边缘安全服务：只提供「清空端侧管理员 PIN」，同样要求端侧 IPC 在线，无离线降级
from web_admin.edge_security import create_edge_security_blueprint
app.register_blueprint(create_edge_security_blueprint(config_manager, BASE_DIR))

# 注册中心：统一登记并管理三类注册器（通知渠道 / 人脸存储后端 / Agent 工具）
_notify_registry = init_notify_center(config_manager, db_manager)
init_registry_center()
_registry_center = get_registry_center()
_registry_center.register(_notify_registry)
_registry_center.register(FaceStoreRegistry(config_manager, SQLITE_PATH, FACE_IMAGES_DIR, DB_PATH))
_tool_registry = build_tool_registry()
_registry_center.register(_tool_registry)

# 能力目录：工具 / 插件 / 技能的唯一装配点，供 Agent 中心与 AI 助手共用
_capability_catalog = build_catalog(_tool_registry)

try:
    from version import CURRENT_VERSION as _CURRENT_VERSION
    _assistant_version = str(_CURRENT_VERSION)
except Exception:
    _assistant_version = ''

# Agent 中心：可管理的名册、定时巡检日报、运行日志分析与 Web 管理页
_agency_bp, _agency_store, _agency_service = build_agency(
    db_manager, config_manager, _tool_registry, _capability_catalog, BASE_DIR,
    version_text=_assistant_version,
)
app.register_blueprint(_agency_bp)

# AI 助手：自建对话（模型提供商 + 工具/技能/MCP）与模型服务设置页
_assistant_bp, _model_center_bp, _assistant_store, _assistant_service, _telemetry = build_assistant(
    db_manager, config_manager, _tool_registry, _capability_catalog, BASE_DIR,
    version_text=_assistant_version, agency=_agency_service,
)
app.register_blueprint(_assistant_bp)
app.register_blueprint(_model_center_bp)
from agent_tools.stats import create_stats_blueprint
app.register_blueprint(create_stats_blueprint(_telemetry, version_text=_assistant_version))
_agency_service.attach_providers(_assistant_store)
_agency_service.attach_runner(_assistant_service.runner)
atexit.register(_agency_service.shutdown)

# 认知运行时（Mind）：常驻观察模式，订阅全局事件总线（认证同步事件 + 设备探针）。
# 当前只读、只记账与复盘，不注册任何执行器；详细设计见 docs/cognitive-runtime-design.md。
_mind_bp, _mind_store, _mind_service = build_mind(
    db_manager, config_manager, BASE_DIR,
    version_text=_assistant_version, assistant_store=_assistant_store,
    telemetry=_telemetry, sync_store=sync_inbox,
)
app.register_blueprint(_mind_bp)
atexit.register(_mind_service.shutdown)
# LS showed config.ini in arcface root AND sideUI/config.ini?
# LS showed:
# arcface/config.ini
# arcface/sideUI/config.ini (Not explicitly shown but sideUI_unified uses config.ini)
# sideUI_unified.py: line 1773: default "config.ini" (relative to script if run from script dir?)
# config_manager uses base_dir of the script file (managers.py).
# managers.py is in arcface root.
# So managers.py will look for config.ini in arcface root.
# But sideUI_unified.py (before my change) used base_dir of itself (sideUI).
# So sideUI_unified.py was using sideUI/config.ini.

# Now sideUI_unified.py imports ConfigManager from managers.py.
# managers.py uses base_dir of managers.py (arcface root).
# So sideUI_unified.py will now use arcface/config.ini!
# This is a change in behavior. I should probably point ConfigManager to sideUI/config.ini.

# But ConfigManager in managers.py takes config_path argument.
# In sideUI_unified.py, it instantiates ConfigManager().
# So it uses default.
# I should change managers.py to accept an absolute path or relative to something specific?
# Or I should change sideUI_unified.py to pass the correct path.

# Let's check sideUI_unified.py instantiation of ConfigManager.
# line 2009: self.config_manager = ConfigManager()
# It uses default.

# So if I want to preserve behavior, I should make sure managers.py uses sideUI/config.ini if called from sideUI_unified?
# Or I should just accept that it uses arcface/config.ini now.
# But arcface/config.ini might be different.
# Let's try to make managers.py use the config relative to the calling script? No, that's messy.
# I should just specify the path.

# Better: Update sideUI_unified.py to pass the path.
# self.config_manager = ConfigManager(os.path.join(os.path.dirname(__file__), "config.ini"))
# This ensures it uses sideUI/config.ini.

# And for database, sideUI_unified.py instantiates SyncDatabaseManager().
# managers.py default is ./dd/face_database.pkl.
# If managers.py is in arcface, and we run sideUI_unified.py (cwd=sideUI), then ./dd is sideUI/dd.
# So database path is fine if CWD is correct.

# But config path in managers.py uses __file__ (managers.py location).
# So it will look in arcface/config.ini.
# I MUST update sideUI_unified.py to pass the config path.

if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER

# Configure Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _bearer_token() -> str:
    authorization = request.headers.get('Authorization', '')
    return authorization[7:].strip() if authorization.startswith('Bearer ') else ''


def _expected_token(kind: str) -> str:
    if kind == 'agent':
        return (os.environ.get('CAOS_AGENT_TOKEN')
                or str((config_manager.get_section('Agent') or {}).get('api_token') or '')
                or str(config_manager.get_web_admin_config().get('token') or ''))
    return (os.environ.get('CAOS_SYNC_TOKEN')
            or str((config_manager.get_section('Security') or {}).get('sync_token') or '')
            or str((config_manager.get_section('Sync') or {}).get('token') or '')
            or str(config_manager.get_web_admin_config().get('token') or ''))


def _sync_hmac_secret() -> str:
    return (os.environ.get('CAOS_SYNC_HMAC_SECRET')
            or os.environ.get('CAOS_HMAC_SECRET')
            or str((config_manager.get_section('Sync') or {}).get('hmac_secret') or '')
            or str((config_manager.get_section('Security') or {}).get('sync_hmac_secret') or '')
            or str((config_manager.get_section('Sync') or {}).get('secret') or ''))


def _sync_hmac_secrets() -> list[str]:
    """所有合法候选同步密钥（含 env 与 ini 各密钥字段，供统一 V2 验签）。"""
    from web_admin.device_guard import secret_candidates
    return secret_candidates(config_manager)


def _valid_sync_signature() -> bool:
    from web_admin.device_guard import verify_flask_request_signature
    ok, _reason = verify_flask_request_signature(config_manager, request)
    return bool(ok)


def _valid_device_signature(uid: str, pubkey: str, timestamp: str,
                            signature: str) -> bool:
    if not uid or not pubkey or not timestamp or not signature:
        return False
    try:
        if abs(time.time() - float(timestamp)) > 300:
            return False
        raw = base64.b64decode(pubkey, validate=True)
        public = Ed25519PublicKey.from_public_bytes(raw)
        payload = f'{uid}.{timestamp}.'.encode('utf-8')
        public.verify(base64.b64decode(signature, validate=True), payload)
        return True
    except Exception:
        return False


def _device_access() -> tuple[str, bool, str]:
    """校验设备身份，返回 (状态, 是否可信, 原因)。

    统一委托给 ``device_guard.evaluate_device_access``：先验 Ed25519 私钥签名再登记，
    并做 device_id 标签碰撞防冒用检查。
    """
    from web_admin.device_guard import evaluate_device_access
    state, trusted, reason, _info = evaluate_device_access(request)
    return state, trusted, reason


def require_bearer(kind: str = 'sync'):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if kind == 'sync':
                # V2 HMAC 绑定 method + path/query + body + nonce（防篡改防重放），且下方每个 sync 路由
                # 均执行 check_sync_operation 校验设备审批状态与 device_id 归属。
                # 跨机部署时边缘本地 WebAdmin.token 与云端 WebAdmin.token 可能不同，故 V2 通过即放行；
                # 配置了 HMAC 密钥但 V2 无效时直接拒绝（禁止降级为静态 Bearer 重放）。
                if _valid_sync_signature():
                    return fn(*args, **kwargs)
                from biometrics.sync import allow_legacy_signature
                if _sync_hmac_secret() and not allow_legacy_signature(config_manager):
                    return jsonify({'message': 'invalid or expired sync signature'}), 401
            expected = _expected_token(kind)
            if not expected or not _bearer_token() or not hmac.compare_digest(_bearer_token(), expected):
                return jsonify({'message': 'invalid or missing bearer token'}), 401
            return fn(*args, **kwargs)
        return wrapper
    return decorator

# Add Database Log Handler
db_handler = DatabaseLogHandler(db_manager)
db_handler.setLevel(logging.INFO)
logging.getLogger().addHandler(db_handler)

# Initialize Face Analysis Model (Preload)
def load_face_model():
    """Load Face Analysis Model（CPU 环境自动降级，避免强制 CUDA）。"""
    if hasattr(app, 'face_app') and app.face_app is not None:
        return

    logger.info("Loading Face Analysis Model... This may take a while.")
    try:
        from biometrics.engines.face import FaceEngine
        app.face_app = FaceEngine().get_face_app()
        logger.info("Face Analysis Model loaded successfully.")
    except Exception as e:
        logger.error(f"Failed to load Face Analysis Model: {e}")
        app.face_app = None

# 默认懒加载，避免导入 Web 应用或运行测试时阻塞在模型下载上。
# 需要启动即预热时，设置 CAOS_PRELOAD_FACE=1。
app.face_app = None
if (
    os.environ.get('WERKZEUG_RUN_MAIN') == 'true'
    or os.environ.get('CAOS_PRELOAD_FACE', '').lower() in ('1', 'true', 'yes')
):
    load_face_model()
else:
    logger.info("Face model lazy loading enabled; set CAOS_PRELOAD_FACE=1 to preload.")

_MOBILE_CORS_ORIGINS = frozenset({
    'https://localhost', 'capacitor://localhost', 'http://localhost',
    'https://127.0.0.1', 'http://127.0.0.1',
})
_CORS_METHODS = 'GET, POST, PUT, PATCH, DELETE, OPTIONS'
_CORS_ALLOW_HEADERS = (
    'Content-Type, Authorization, X-Sync-Timestamp, X-Sync-Signature, '
    'X-Sync-Version, X-Sync-Nonce, X-Caos-Timestamp, X-Caos-Signature, '
    'X-Caos-Version, X-Caos-Nonce, X-Caos-Device, X-Device-UID, X-Device-PubKey, '
    'X-Device-Hardware, X-Device-Board, X-Device-Timestamp, X-Device-Signature, '
    'X-Device-SigVer, X-Device-Hardware-Alt, '
    'X-Auth-Token, X-Mobile-Subject'
)


def _cors_config():
    try:
        raw = (config_manager.get_section('WebAdmin') or {}).get('cors_origins', '')
    except Exception:
        raw = ''
    raw_text = ','.join(str(x).strip() for x in raw if str(x).strip()) if isinstance(raw, (list, tuple, set)) else str(raw or '').strip()
    if isinstance(raw, (list, tuple, set)):
        allowed = [str(item).strip() for item in raw if str(item).strip()]
    else:
        allowed = [item.strip() for item in raw_text.split(',') if item.strip()]
    return raw_text, allowed


# --- Trusted HTTPS reverse proxy headers (X-Forwarded-For / X-Forwarded-Proto) ---
_PROXY_TOKEN_CACHE = {'ts': 0.0, 'value': '', 'lock': None}


def _default_proxy_token():
    """读取共享代理令牌：优先环境变量 CAOS_PROXY_TOKEN，其次 dd/tls/proxy_token 文件（2 秒缓存）。"""
    env_tok = str(os.environ.get('CAOS_PROXY_TOKEN') or '').strip()
    if env_tok:
        return env_tok
    now = time.time()
    if now - _PROXY_TOKEN_CACHE['ts'] < 2.0:
        return _PROXY_TOKEN_CACHE['value']
    val = ''
    try:
        tok_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            'dd', 'tls', 'proxy_token',
        )
        if os.path.exists(tok_file):
            with open(tok_file, 'r', encoding='utf-8') as fh:
                val = fh.read().strip()
    except Exception:
        val = ''
    _PROXY_TOKEN_CACHE['ts'] = now
    _PROXY_TOKEN_CACHE['value'] = val
    return val


def _ip_in_trusted_spec(ip_str, spec):
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(spec, str):
        parts = [p.strip() for p in spec.split(',') if p.strip()]
    elif isinstance(spec, (list, tuple, set)):
        parts = [str(p).strip() for p in spec if str(p).strip()]
    else:
        parts = []
    for item in parts:
        low = item.lower()
        if low == 'loopback':
            if ip_obj.is_loopback:
                return True
            continue
        try:
            if '/' in item:
                if ip_obj in ipaddress.ip_network(item, strict=False):
                    return True
            elif ip_obj == ipaddress.ip_address(item):
                return True
        except ValueError:
            continue
    return False


class TrustedProxyMiddleware:
    """仅当直连来源是可信代理（默认仅回环）且共享令牌匹配时，才采纳 X-Forwarded-For / X-Forwarded-Proto。

    从右往左遍历 XFF 链并跳过可信代理，因此客户端自带的伪造前缀（如 6.6.6.6）不会生效。
    """

    def __init__(self, app=None, trusted_proxies='127.0.0.1,::1', expected_token=None, _app=None):
        self.app = _app if _app is not None else app
        self.trusted_proxies = trusted_proxies
        self.expected_token = expected_token

    def _spec(self):
        if self.trusted_proxies is not None:
            return self.trusted_proxies
        try:
            val = (config_manager.get_section('WebAdmin') or {}).get('trusted_proxies')
            if val:
                return val
        except Exception:
            pass
        return '127.0.0.1,::1'

    def _token(self):
        if self.expected_token is None:
            return _default_proxy_token()
        if callable(self.expected_token):
            try:
                return str(self.expected_token() or '').strip()
            except Exception:
                return ''
        return str(self.expected_token or '').strip()

    def __call__(self, environ, start_response):
        try:
            spec = self._spec()
            remote = str(environ.get('REMOTE_ADDR') or '').strip()
            if _ip_in_trusted_spec(remote, spec):
                expected = self._token()
                given = str(environ.get('HTTP_X_CAOS_PROXY_TOKEN') or '').strip()
                token_ok = True
                if expected:
                    token_ok = bool(given) and hmac.compare_digest(given, expected)
                if token_ok:
                    xff = str(environ.get('HTTP_X_FORWARDED_FOR') or '')
                    if xff:
                        for cand in reversed([c.strip() for c in xff.split(',')]):
                            if not cand:
                                continue
                            try:
                                cand_ip = str(ipaddress.ip_address(cand))
                            except ValueError:
                                continue
                            if _ip_in_trusted_spec(cand_ip, spec):
                                continue
                            environ['REMOTE_ADDR'] = cand_ip
                            break
                    # 与 XFF 从右往左的信任模型一致：取最右侧（离可信代理最近的一跳）
                    proto = str(environ.get('HTTP_X_FORWARDED_PROTO') or '').split(',')[-1].strip().lower()
                    if proto == 'https':
                        environ['wsgi.url_scheme'] = 'https'
                        environ['HTTPS'] = 'on'
                    elif proto == 'http':
                        environ['wsgi.url_scheme'] = 'http'
                        environ.pop('HTTPS', None)
        except Exception:
            pass
        return self.app(environ, start_response)


if not isinstance(app.wsgi_app, TrustedProxyMiddleware):
    app.wsgi_app = TrustedProxyMiddleware(app.wsgi_app, trusted_proxies=None, expected_token=_default_proxy_token)


def _origin_allowed_for_csrf(origin: str) -> bool:
    from urllib.parse import urlparse
    netloc = urlparse(origin).netloc.lower()
    if not netloc:
        return False
    if netloc == request.host.lower():
        return True
    _raw_text, allowed = _cors_config()
    # 注意：'*' 绝不作为 CSRF 可信 Origin（即使 CORS 允许 '*' 读取公开响应，也不允许跨站携带 Cookie 写操作）
    if '*' not in allowed and origin in allowed:
        return True
    if request.path.startswith('/api/') and origin in _MOBILE_CORS_ORIGINS:
        return True
    return False


STRICT_CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https:; "
    "font-src 'self' data:; "
    "connect-src 'self' ws: wss:; "
    "media-src 'self' blob: data: https:; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'self'; "
    "form-action 'self'"
)
LEGACY_CSP_POLICY = "frame-ancestors 'self'"
_STRICT_CSP_CACHE = {'at': 0.0, 'value': True}


def _strict_csp_enabled() -> bool:
    """严格 script-src CSP 开关（默认开启）。

    优先级：环境变量 ``CAOS_STRICT_CSP`` > ``cloud.ini`` ``[Security] strict_csp`` > 默认 True。
    配置读取带 5 秒缓存，避免每个响应都做磁盘读取；改配置最多 5 秒内生效，无需重启。
    """
    import time as _time

    env_val = os.environ.get('CAOS_STRICT_CSP')
    if env_val is not None and str(env_val).strip() != '':
        return str(env_val).strip().lower() not in ('0', 'false', 'no', 'off')

    now = _time.monotonic()
    if now - _STRICT_CSP_CACHE['at'] < 5.0:
        return _STRICT_CSP_CACHE['value']
    enabled = True
    try:
        raw = (config_manager.get_section('Security') or {}).get('strict_csp', True)
        if isinstance(raw, str):
            enabled = raw.strip().lower() not in ('0', 'false', 'no', 'off', '')
        else:
            enabled = bool(raw)
    except Exception:
        enabled = True
    _STRICT_CSP_CACHE['at'] = now
    _STRICT_CSP_CACHE['value'] = enabled
    return enabled


def _apply_cors_policy(response):
    """统一 CORS 与安全响应头：'*' 不带凭据；白名单回显凭据并保留全部自定义头。"""
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault(
        'Content-Security-Policy',
        STRICT_CSP_POLICY if _strict_csp_enabled() else LEGACY_CSP_POLICY,
    )
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')

    origin = request.headers.get('Origin', '').strip()
    if not origin:
        return response
    raw_text, allowed = _cors_config()
    if raw_text == '*':
        response.headers['Access-Control-Allow-Origin'] = '*'
        response.headers.pop('Access-Control-Allow-Credentials', None)
        response.headers['Access-Control-Allow-Methods'] = _CORS_METHODS
        response.headers['Access-Control-Allow-Headers'] = _CORS_ALLOW_HEADERS
        return response
    if origin in allowed or (origin in _MOBILE_CORS_ORIGINS and request.path.startswith('/api/')):
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = _CORS_METHODS
        response.headers['Access-Control-Allow-Headers'] = _CORS_ALLOW_HEADERS
        prev_vary = response.headers.get('Vary', '')
        if 'Origin' not in prev_vary:
            response.headers['Vary'] = (prev_vary + ', Origin') if prev_vary else 'Origin'
    return response


@app.after_request
def apply_cors(response):
    """统一按 CORS 策略与安全响应头处理响应。"""
    return _apply_cors_policy(response)

# --- Auth Setup ---
def hash_password(password, salt):
    """MD5(password + salt)，仅用于兼容旧口令。"""
    return hashlib.md5((password + salt).encode()).hexdigest()


def hash_password_pbkdf2(password: str, iterations: int = 200_000) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        'sha256', password.encode('utf-8'), bytes.fromhex(salt), iterations
    ).hex()
    return f'pbkdf2_sha256${iterations}${salt}${digest}'


def verify_password(password: str, stored: str, legacy_salt: str = '') -> bool:
    if stored and stored.startswith('pbkdf2_sha256$'):
        try:
            _algorithm, iterations, salt, digest = stored.split('$')
            expected = hashlib.pbkdf2_hmac(
                'sha256', password.encode('utf-8'),
                bytes.fromhex(salt), int(iterations),
            ).hex()
            return hmac.compare_digest(digest, expected)
        except (TypeError, ValueError):
            return False
    return hmac.compare_digest(hash_password(password, legacy_salt), stored)


_LOGIN_ATTEMPTS: dict[str, dict] = {}
_LOGIN_LOCK = threading.Lock()
_LOGIN_WINDOW_SEC = 900.0
_LOGIN_MAX_FAILURES = 5
_LOGIN_ATTEMPTS_MAX = 5000
_LOOPBACK_FAIL_WINDOW = 60.0
_LOOPBACK_GLOBAL_MAX = 30
_LOOPBACK_FAIL_TS: 'deque' = deque()


def _is_loopback_ip(ip: str) -> bool:
    return ip in ('127.0.0.1', '::1', 'localhost', '::ffff:127.0.0.1')


def _is_loopback_key(key: str) -> bool:
    return key.startswith('loopback:') or _is_loopback_ip(str(key))


def _login_bucket_key(ip: str) -> str:
    """回环 IP（如 HTTPS TCP 代理后所有来源都是 127.0.0.1）按浏览器会话分桶，避免一人失误全员连坐。"""
    ip = str(ip or 'unknown')
    if not _is_loopback_ip(ip):
        return ip
    try:
        bid = session.get('_login_bucket')
        if not bid:
            bid = secrets.token_hex(12)
            session['_login_bucket'] = bid
            session.modified = True
        return f'loopback:{ip}|{bid}'
    except RuntimeError:
        return f'loopback:{ip}'


def _prune_loopback_window(now: float) -> None:
    while _LOOPBACK_FAIL_TS and now - _LOOPBACK_FAIL_TS[0] > _LOOPBACK_FAIL_WINDOW:
        _LOOPBACK_FAIL_TS.popleft()


def _login_rate_limited(key: str) -> bool:
    now = time.time()
    with _LOGIN_LOCK:
        if _is_loopback_key(key):
            _prune_loopback_window(now)
            if len(_LOOPBACK_FAIL_TS) >= _LOOPBACK_GLOBAL_MAX:
                return True
        record = _LOGIN_ATTEMPTS.get(key)
        if not record:
            return False
        if now - record.get('updated', now) > _LOGIN_WINDOW_SEC:
            _LOGIN_ATTEMPTS.pop(key, None)
            return False
        return bool(record.get('blocked_until', 0) and now < record['blocked_until'])


def _record_failed_login(key: str) -> None:
    now = time.time()
    cap = max(10, int(_LOGIN_ATTEMPTS_MAX))
    with _LOGIN_LOCK:
        if _is_loopback_key(key):
            _prune_loopback_window(now)
            _LOOPBACK_FAIL_TS.append(now)
            while len(_LOOPBACK_FAIL_TS) > 1000:
                _LOOPBACK_FAIL_TS.popleft()
        for k, rec in list(_LOGIN_ATTEMPTS.items()):
            if now - rec.get('updated', 0) > _LOGIN_WINDOW_SEC:
                _LOGIN_ATTEMPTS.pop(k, None)
        if len(_LOGIN_ATTEMPTS) >= cap and key not in _LOGIN_ATTEMPTS:
            # 优先淘汰未封禁的最旧条目，再按最旧 updated 淘汰，保证字典有界
            victims = sorted(
                _LOGIN_ATTEMPTS.items(),
                key=lambda kv: (kv[1].get('blocked_until', 0) > now, kv[1].get('updated', 0)),
            )
            for k, _ in victims[:max(1, len(_LOGIN_ATTEMPTS) - cap + 1)]:
                _LOGIN_ATTEMPTS.pop(k, None)
        rec = _LOGIN_ATTEMPTS.get(key) or {'count': 0, 'blocked_until': 0.0, 'updated': now}
        count = int(rec.get('count', 0)) + 1
        blocked_until = (now + _LOGIN_WINDOW_SEC if count >= _LOGIN_MAX_FAILURES
                         else float(rec.get('blocked_until', 0) or 0))
        _LOGIN_ATTEMPTS[key] = {'count': count, 'blocked_until': blocked_until, 'updated': now}


def _clear_login_attempts(key: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_ATTEMPTS.pop(key, None)

def setup_auth():
    """Setup Admin Auth"""
    # Use get_web_admin_config which now supports token
    config = config_manager.get_web_admin_config()
    token = config.get('token')
    salt = config.get('salt')
    
    # Check if we should print credentials (only in child process or if not debugging)
    should_print = os.environ.get('WERKZEUG_RUN_MAIN') == 'true'

    if not token or not salt:
        # Generate new credentials
        plain_password = secrets.token_hex(12) # 24 chars
        salt = secrets.token_hex(4) # retained for legacy compatibility
        hashed_token = hash_password_pbkdf2(plain_password)

        # Save back to config
        config_manager.set_web_admin_config(
            host=config['host'],
            port=config['port'],
            token=hashed_token,
            salt=salt
        )
        
        app.config['ADMIN_TOKEN'] = hashed_token
        app.config['ADMIN_SALT'] = salt
        
        if should_print:
            print("\n" + "="*50)
            print(f"WEB ADMIN INITIAL PASSWORD: {plain_password}")
            print(f"SALT: {salt}")
            print("="*50 + "\n")
        else:
            # Waitress 下没有 Werkzeug 子进程，首次生成的密码必须落到日志，
            # 否则新机器没有任何入口可以登录后台。
            print(f"WEB ADMIN INITIAL PASSWORD: {plain_password}", flush=True)
        logger.warning("Generated new admin token hash; initial password is in web_admin.log")
    else:
        app.config['ADMIN_TOKEN'] = token
        app.config['ADMIN_SALT'] = salt
        if should_print:
            logger.info(f"Loaded existing admin token (Encrypted)")
            # print("\n" + "="*50)
            # print(f"WEB ADMIN ACCESS TOKEN: (HIDDEN)")
            # print("="*50 + "\n")

# Run auth setup
setup_auth()

# Session configuration
app.permanent_session_lifetime = timedelta(days=1)

@app.route('/api/health')
def health():
    """给端侧/外部探活用的极轻接口：不登录也能访问，只回服务是否在。"""
    services = []
    cloud_id = ''
    try:
        services = sorted(config_manager.get_services())
        cloud_id = str((config_manager.get_section('Deployment') or {}).get('cloud_id') or '')
    except Exception:
        pass
    try:
        from version import CURRENT_VERSION as _app_ver
    except Exception:
        _app_ver = ''
    return jsonify({'ok': True, 'service': 'caos-web-admin',
                    'time': time.time(), 'version': os.environ.get('CAOS_VERSION') or _app_ver,
                    'services': services, 'cloud_id': cloud_id})


@app.route('/favicon.ico')
def favicon_ico():
    """浏览器默认会直接请求根路径的 /favicon.ico，这里显式返回静态图标，避免 404 噪声。"""
    return send_from_directory(app.static_folder, 'favicon.ico', mimetype='image/vnd.microsoft.icon')


@app.before_request
def check_auth():
    """Check authentication before request"""
    # CORS 预检不携带 Authorization，直接交给 after_request 补响应头。
    if request.method == 'OPTIONS' and request.path.startswith('/api/'):
        return None

    # 跨进程会话吊销守卫：撤管理员/拉黑/改密/清空密码/删除登录模板后，下一次请求立即清退旧会话
    if session.get('logged_in') and request.endpoint not in ('login', 'logout', 'static', 'favicon_ico'):
        try:
            _sess_ok, _sess_reason = admin_security.session_matches_subject(
                BASE_DIR, dict(session), config_manager)
        except Exception as _guard_exc:
            logger.warning('会话吊销守卫异常，按安全策略清退会话: %s', _guard_exc)
            _sess_ok, _sess_reason = False, 'session_guard_error'
        if not _sess_ok:
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify({'ok': False, 'status': 'error', 'error': 'session_revoked',
                                'message': '登录状态已失效或权限已变更，请重新登录'}), 401
            flash('登录状态已失效或权限已变更，请重新登录', 'error')
            return redirect(url_for('login'))

    # Allow API endpoints to bypass session auth (they should use tokens if needed, but for now we open them for client sync)
    allowed_endpoints = ['login', 'login_2fa', 'logout', 'static', 'favicon_ico', 'about_badge_svg', 'sync_config', 'api_face_sync_push', 'api_face_sync_meta', 'api_face_sync_one', 'api_face_sync_all', 'api_face_delete', 'mobile_app', 'health', 'api_sync_events', 'api_sync_conflicts', 'api_sync_commands', 'api_sync_command_ack', 'api_sync_bio_changes', 'api_sync_bio_apply', 'api_sync_bio_apply_outbox', 'api_voice_challenge_start']
    
    # We must explicitly allow the delete method, since the endpoint name might be generated differently
    if request.path.startswith('/api/face/') and request.method == 'DELETE':
        return None

    # Agent 工具层端点：独立 Bearer token，不使用浏览器会话
    if request.path.startswith('/api/agent/'):
        expected = _expected_token('agent')
        if expected and _bearer_token() and hmac.compare_digest(_bearer_token(), expected):
            return None
        return jsonify({'message': 'invalid or missing agent token'}), 401

    # 移动端 / 第三方客户端：Bearer token 逐请求桥接为 Flask session，
    # 让 /api/features/*、/api/device_* 等既有后台 API 不必各自实现 token 鉴权。
    if request.path.startswith('/api/') and not session.get('logged_in'):
        token = _bearer_token() or request.headers.get('X-Auth-Token', '').strip()
        expected = str((config_manager.get_web_admin_config() or {}).get('token') or '')
        token_match = False
        if token and expected:
            if expected.startswith('pbkdf2_sha256$'):
                try:
                    token_match = bool(verify_password(token, expected, app.config.get('ADMIN_SALT') or ''))
                except Exception:
                    token_match = False
            else:
                token_match = hmac.compare_digest(token, expected)
        if token_match:
            session['logged_in'] = True
            session['user'] = 'admin'
            session['last_active'] = time.time()
            session['auth_epoch'] = admin_security.get_auth_epoch(BASE_DIR, 'admin')

    # 多模态 API / 手机端 API：Blueprint 内部用 Bearer token 或 session 双向鉴权；
    # 但若凭的是 Cookie 会话，同样必须执行空闲超时检查，不能绕过 10 分钟超时。
    if request.path.startswith('/api/biometrics/') or request.path.startswith('/api/mobile/'):
        if session.get('logged_in'):
            now = time.time()
            last = session.get('last_active')
            timeout = config_manager.get_session_timeout() * 60
            if last is not None and timeout > 0 and now - last > timeout:
                session.clear()
                return None
            session['last_active'] = now
        return None

    # 边缘机位 API：由 edge_camera 蓝图自己做 HMAC / token 校验。
    # 不能落进会话重定向，否则云端代理和本机回环请求都会拿到登录页 HTML。
    if request.path.startswith('/api/edge/'):
        return None
        
    if request.endpoint and request.endpoint not in allowed_endpoints:
        # Check if user is logged in
        if not session.get('logged_in'):
            return redirect(url_for('login'))

        # 空闲超时：默认 10 分钟无操作自动退出（可在安全设置中调整）
        now = time.time()
        last = session.get('last_active')
        if last is None:
            session['last_active'] = now
        else:
            timeout = config_manager.get_session_timeout() * 60
            if timeout > 0 and now - last > timeout:
                session.clear()
                flash('登录已超时，请重新登录', 'error')
                return redirect(url_for('login'))
            session['last_active'] = now


def add_mobile_cors_headers(response):
    """兼容外部引用保留该函数名；CORS 统一由 apply_cors -> _apply_cors_policy 执行。"""
    return _apply_cors_policy(response)


@app.before_request
def csrf_protect():
    """Cookie 会话防跨站写：拦截 Sec-Fetch-Site: cross-site 与不可信 Origin。

    携带 Authorization / X-Auth-Token / X-Sync-Signature 的请求豁免（非简单请求头无法被跨站
    表单伪造，且接口自身已验 token/签名）；无 Origin 的 curl/脚本/测试客户端保持兼容。
    """
    _max_body = app.config.get('MAX_CONTENT_LENGTH')
    _req_len = request.content_length
    if _max_body and _req_len is not None and _req_len > int(_max_body):
        return jsonify({'success': False, 'message': '请求体超过允许的大小上限'}), 413
    if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return None
    if (request.headers.get('Authorization', '').strip()
            or request.headers.get('X-Auth-Token', '').strip()
            or request.headers.get('X-Sync-Signature', '').strip()):
        return None
    if request.headers.get('Sec-Fetch-Site', '').strip().lower() == 'cross-site':
        return jsonify({'message': '跨站请求已被 CSRF 策略拒绝'}), 403
    origin = request.headers.get('Origin', '').strip()
    if origin and origin != 'null' and not _origin_allowed_for_csrf(origin):
        return jsonify({'message': '请求 Origin 不受信任'}), 403
    return None


@app.errorhandler(413)
def _payload_too_large_handler(_err):
    """统一 413 JSON 响应（含 Flask/Werkzeug 解析 multipart 时的超限）。"""
    return jsonify({'success': False, 'message': '上传内容超过允许的大小上限'}), 413


def _legacy_admin_modalities(name: str) -> List[str]:
    """旧数据兜底：没有 admin_roles.json 时，从人脸记录 metadata 推断登录钥匙。"""
    mods = set()
    for face in (db_manager.database or {}).get(name, []):
        metadata = face.get('metadata') or {}
        if metadata.get('is_admin'):
            raw = metadata.get('admin_modalities') or []
            if isinstance(raw, str):
                raw = [m.strip() for m in raw.split(',') if m.strip()]
            mods.update(m for m in normalize_login_modalities(raw) if m in DEFAULT_ADMIN_MODALITIES)
            if not raw:
                mods.add('face')
        elif face.get('device_id') == 'admin':
            mods.add('face')
    return [m for m in DEFAULT_ADMIN_MODALITIES if m in mods]


def _is_subject_blacklisted_web(name: str) -> bool:
    name = str(name or '').strip()
    if not name or name == 'admin':
        return False
    role = get_role(BASE_DIR, name)
    if role and str(role.get('list_type') or '').lower() == 'black':
        return True
    try:
        import sqlite3 as _sq
        bdb = os.path.join(BASE_DIR, 'dd', 'biometrics.db')
        if os.path.exists(bdb):
            c = _sq.connect(bdb, timeout=3.0)
            try:
                r = c.execute('SELECT list_type FROM bio_subject_meta WHERE subject=?', (name,)).fetchone()
                if r and str(r[0] or '').lower() == 'black':
                    return True
            except Exception:
                pass
            finally:
                c.close()
    except Exception:
        pass
    for face in (db_manager.database or {}).get(name, []):
        if isinstance(face, dict) and str(face.get('list_type') or '').lower() == 'black':
            return True
    return False


def _admin_role_for_login(name: str) -> Optional[dict]:
    if not name:
        return None
    if name != 'admin' and admin_security.is_revoked(BASE_DIR, name):
        return None
    if _is_subject_blacklisted_web(name):
        return None
    role = get_role(BASE_DIR, name)
    if role:
        if not role.get('is_admin'):
            return None
        d = dict(role)
        lm = d.get('login_modalities')
        if lm is None and name != 'admin':
            lm = ['face']
        d['login_modalities'] = [m for m in normalize_login_modalities(lm or [])
                                 if m in DEFAULT_ADMIN_MODALITIES]
        return d
    if name == 'admin':
        return {'is_admin': True, 'is_super': True, 'login_modalities': list(DEFAULT_ADMIN_MODALITIES)}
    mods = _legacy_admin_modalities(name)
    if mods and admin_security.is_revoked(BASE_DIR, name) is False:
        return {'is_admin': True, 'is_super': False, 'login_modalities': mods}
    return None


def _available_admin_login_modalities() -> List[str]:
    mods = set()
    names = set((load_roles(BASE_DIR) or {}).keys()) | set((db_manager.database or {}).keys())
    for name in names:
        role = _admin_role_for_login(name)
        if role:
            mods.update(m for m in normalize_login_modalities(role.get('login_modalities') or [])
                        if m in DEFAULT_ADMIN_MODALITIES)
    return [m for m in DEFAULT_ADMIN_MODALITIES if m in mods]


def _admin_bio_modalities() -> list:
    """返回后台三种生物登录方式（人脸 / 声纹·数字口令 / 签名）的启用状态与 Web 范围可登录录入人数。"""
    avail = set(_available_admin_login_modalities())
    face_cnt = 0
    sig_cnt = 0
    vc_cnt = 0
    try:
        flat_fn = getattr(db_manager, '_flat_face_rows', None)
        if callable(flat_fn):
            from managers import _face_row_belongs_to_device
            face_names = {n for n, f in flat_fn()
                          if _face_row_belongs_to_device(f.get('device_id', 'admin'), f.get('metadata'), 'WEB')}
            face_cnt = len(face_names)
    except Exception:
        face_cnt = 0
    db_path = os.path.join(BASE_DIR, 'dd', 'biometrics.db')
    if os.path.exists(db_path):
        try:
            from biometrics.store import BioTemplateStore
            _st = BioTemplateStore(db_path, config_manager=config_manager)
            sig_cnt = len(_load_web_eligible_subjects(_st, 'signature'))
            vc_cnt = len(_load_web_eligible_subjects(_st, 'voiceprint', voice_v2_only=True))
        except Exception as exc:
            logger.debug('统计生物登录录入人数失败: %s', exc)
    return [
        {'key': 'face', 'allowed': 'face' in avail, 'enrolled': int(face_cnt)},
        {'key': 'voice_challenge', 'allowed': 'voice_challenge' in avail, 'enrolled': int(vc_cnt)},
        {'key': 'signature', 'allowed': 'signature' in avail, 'enrolled': int(sig_cnt)},
    ]


def _subject_allows_web_login(store, subject: str, modality: str, voice_v2_only: bool = False) -> bool:
    """登录完成前对单个主体单模态做范围/版本复核（只查该人该模态几行，不做全库模板解密）。

    全量 ``_load_web_eligible_subjects`` 用于登录页候选统计；登录核验收尾阶段无需解密
    全库上千份签名向量（签名模板含大量轨迹数组，全量解密在树莓派上会拖慢每次登录数百毫秒）。
    """
    from biometrics.engines.voiceprint import is_v2_voice_template
    from biometrics.device_scope import meta_allows_web_login
    try:
        with store._lock, store._conn() as conn:
            rows = conn.execute(
                'SELECT meta, template FROM bio_templates WHERE subject=? AND modality=?',
                (str(subject), str(modality))).fetchall()
    except Exception:
        return False
    saw_allowed = False
    for r in rows:
        m_plain = {}
        try:
            raw_m = r['meta'] if isinstance(r['meta'], dict) else json.loads(r['meta'] or '{}')
            m_plain = raw_m if isinstance(raw_m, dict) else {}
        except Exception:
            m_plain = {}
        # 明文 meta 若声明了设备范围，先按明文筛掉明显不在 Web 范围的行（无需解密）
        if 'device_scope' in m_plain or 'bound_devices' in m_plain:
            if not meta_allows_web_login(m_plain):
                continue
        try:
            t = BioTemplate.decode(store.cipher.decrypt(r['template']))
        except Exception:
            continue
        md = t.meta if isinstance(t.meta, dict) else {}
        if not meta_allows_web_login(md):
            continue
        if voice_v2_only and not is_v2_voice_template(t):
            continue
        saw_allowed = True
        break
    return saw_allowed


def _face_db_allows_web(name: str) -> bool:
    """Web 人脸登录范围判定：以实际参与比对的 ``db_manager`` 人脸镜像范围为准（无镜像行时依赖匹配接口自身的范围筛选）。"""
    from managers import _face_row_belongs_to_device
    flat_fn = getattr(db_manager, '_flat_face_rows', None)
    if not callable(flat_fn):
        return True
    rows = [(n, f) for n, f in flat_fn() if n == name]
    if not rows:
        return True
    return any(_face_row_belongs_to_device(f.get('device_id', 'admin'), f.get('metadata'), 'WEB')
               for _, f in rows)


def _load_web_eligible_subjects(store, store_mod, voice_v2_only=False) -> set:
    """从生物模板权威库统计允许在 Web 后台登录的人员集合（严格按模板 meta 的设备范围过滤）。"""
    from biometrics.device_scope import meta_allows_web_login
    from biometrics.types import BioTemplate
    modality = {'face': 'face', 'signature': 'signature', 'voiceprint': 'voiceprint'}.get(
        str(store_mod or ''), str(store_mod or ''))
    if modality == 'face':
        out = set()
        flat_fn = getattr(db_manager, '_flat_face_rows', None)
        if callable(flat_fn):
            from managers import _face_row_belongs_to_device
            for n, f in flat_fn():
                if _face_row_belongs_to_device(f.get('device_id', 'admin'), f.get('metadata'), 'WEB'):
                    out.add(n)
        return out
    is_v2 = None
    if modality == 'voiceprint' and voice_v2_only:
        from biometrics.engines.voiceprint import is_v2_voice_template as is_v2
    allowed = set()
    with store._lock, store._conn() as conn:
        rows = conn.execute('SELECT subject, template, meta FROM bio_templates WHERE modality=?',
                            (modality,)).fetchall()
    for r in rows:
        try:
            sm = json.loads(r['meta'] or '{}')
        except Exception:
            sm = {}
        if isinstance(sm, dict) and sm.get('device_scope') and not meta_allows_web_login(sm):
            continue
        try:
            t = BioTemplate.decode(store.cipher.decrypt(r['template']))
        except Exception:
            continue
        if not meta_allows_web_login(getattr(t, 'meta', None)):
            continue
        if is_v2 is not None and not is_v2(t):
            continue
        allowed.add(str(r['subject']))
    return allowed


def _verify_web_face_liveness(img, bbox, kps=None):
    """Web 后台人脸登录 PAD 活体门控（比对前执行；strict 模式缺模型或退回启发式一律拒绝）。"""
    try:
        from biometrics.liveness import FaceLivenessDetector, LivenessPolicy
        from biometrics import pad_iic as _pad_mod
    except Exception as exc:
        return False, f'活体检测模块不可用，请使用密码登录（{exc}）'
    ksec = {}
    try:
        ksec = config_manager.get_section('Kiosk') or {}
    except Exception:
        ksec = {}
    mode = str(ksec.get('liveness_mode') or 'strict').strip().lower()
    if mode == 'off':
        return True, ''
    try:
        thr = float(ksec.get('liveness_threshold') or 0.60)
    except Exception:
        thr = 0.60
    try:
        model = _pad_mod.load_default_pad_model()
    except Exception:
        model = None
    if model is None and mode in ('strict', 'model'):
        return False, '活体检测模型未加载（严格模式禁止降级放行），请使用密码或签名登录'
    try:
        pol = LivenessPolicy()
        pol.passive_threshold = thr
    except Exception:
        pol = None
    try:
        det = FaceLivenessDetector(model, pol) if pol is not None else FaceLivenessDetector(model)
        report = det.evaluate(img, bbox, kps)
    except Exception as exc:
        return False, f'活体检测执行异常，请重试或使用密码登录（{exc}）'
    if not getattr(report, 'passed', False):
        reason = '；'.join(list(getattr(report, 'reasons', None) or [])[:2]) or '活体分数未达标'
        return False, f'活体检测未通过（{reason}），请本人正对摄像头后重试，或改用密码/签名登录'
    if mode in ('strict', 'model') and getattr(report, 'mode', '') != 'model':
        return False, '活体检测未通过模型判定（strict 模式拒绝启发式降级），请使用密码登录'
    return True, ''


_LOGIN_2FA_PENDING_TTL = 300.0


def _login_totp_store():
    """打开 TOTP 凭据所在生物特征库（只用于登录二次验证与绑定检测）。"""
    from biometrics.store import BioTemplateStore
    return BioTemplateStore(os.path.join(BASE_DIR, 'dd', 'biometrics.db'),
                            config_manager=config_manager)


def _login_2fa_required_for(name: str) -> bool:
    """该管理员账号是否绑定了登录二次验证（TOTP）。

    登录第一因子阶段只读检查 sqlite 凭据表，不构造 BioTemplateStore（避免无谓初始化/解密开销）；
    数据库不存在、表未创建或未确认绑定时均视为未绑定。真正的动态码校验仍走 totp 模块。
    """
    import sqlite3
    db_path = os.path.join(BASE_DIR, 'dd', 'biometrics.db')
    if not os.path.isfile(db_path):
        return False
    try:
        uri = 'file:' + db_path.replace('?', '%3F').replace('#', '%23') + '?mode=ro'
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            row = conn.execute(
                'SELECT confirmed_at FROM bio_totp_credentials WHERE subject=?', (str(name),)
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return False
    return bool(row and row[0])


def _finalize_login_session(name: str, login_type: str, *, via_2fa: bool = False,
                            flash_msg: str = ''):
    """签发正式登录会话（所有第一因子 + 可选 TOTP 二次验证均通过后调用）。"""
    session.clear()
    session.permanent = True
    session['logged_in'] = True
    session['user'] = name
    if name == 'admin':
        session['display_name'] = 'admin'
    else:
        try:
            from web_admin import identity as _identity_mod
            from biometrics import BioTemplateStore as _BTS
            _id_store = _BTS(os.path.join(BASE_DIR, 'dd', 'biometrics.db'), config_manager=config_manager)
            session['display_name'] = _identity_mod.get_person(_id_store, name)['display_name']
        except Exception:
            session['display_name'] = name
    session['login_type'] = login_type
    session['auth_epoch'] = admin_security.get_auth_epoch(BASE_DIR, name)
    session['user_avatar_device'] = 'admin'
    session['last_active'] = time.time()
    if via_2fa:
        session['login_2fa'] = True
    if login_type == 'password':
        log_detail = f'{name} 密码登录成功' + ('（已通过动态码二次验证）' if via_2fa else '')
    else:
        log_detail = f'{login_type} login success' + (' (2FA)' if via_2fa else '')
    try:
        db_manager.add_admin_log(name, 'login', 'web_admin', log_detail, 'high')
    except Exception as exc:
        logger.warning('记录登录日志失败: %s', exc)
    flash(flash_msg or f'欢迎回来, {name}', 'success')
    return redirect(url_for('index'))


def _begin_login_after_primary(name: str, login_type: str, *, flash_msg: str = ''):
    """第一因子通过后的分流：绑定 TOTP 则进入待二次验证态，否则直接签发会话。"""
    try:
        need_2fa = _login_2fa_required_for(name)
    except Exception as exc:
        logger.warning('检查登录动态码 2FA 状态失败: %s', exc)
        flash('登录二次验证状态检查失败，请稍后重试', 'error')
        return redirect(url_for('login'))
    if not need_2fa:
        return _finalize_login_session(name, login_type, via_2fa=False, flash_msg=flash_msg)
    bucket = session.get('_login_bucket')  # 保留回环限流分桶，避免进入 2FA 后被换桶绕过
    session.clear()  # 防会话固定：二次验证通过后再签发正式会话
    session.permanent = True
    if bucket:
        session['_login_bucket'] = bucket
    session['pending_2fa'] = True
    session['pending_user'] = name
    session['pending_login_type'] = login_type
    session['pending_2fa_ts'] = time.time()
    try:
        if name == 'admin':
            session['pending_display_name'] = 'admin'
        else:
            from web_admin import identity as _identity_mod
            from biometrics import BioTemplateStore as _BTS
            _id_store = _BTS(os.path.join(BASE_DIR, 'dd', 'biometrics.db'), config_manager=config_manager)
            session['pending_display_name'] = _identity_mod.get_person(_id_store, name)['display_name']
    except Exception:
        session['pending_display_name'] = name
    return redirect(url_for('login_2fa'))


def _clear_pending_2fa():
    for k in ('pending_2fa', 'pending_user', 'pending_login_type', 'pending_2fa_ts', 'pending_display_name'):
        session.pop(k, None)


def _complete_feature_login(name: str, modality: str):
    role = _admin_role_for_login(name)
    login_key = 'voice_challenge' if modality in ('voiceprint', 'voice_challenge') else str(modality)
    if not role or login_key not in (role.get('login_modalities') or []):
        flash('该账号未启用当前登录方式或已被列入黑名单', 'error')
        return redirect(url_for('login'))
    # 校验该模态确有允许 Web 登录设备范围的模板
    store_mod = 'voiceprint' if login_key == 'voice_challenge' else login_key
    db_path = os.path.join(BASE_DIR, 'dd', 'biometrics.db')
    if os.path.exists(db_path) or store_mod == 'face':
        try:
            from biometrics.store import BioTemplateStore
            if store_mod == 'face':
                _ok_scope = _face_db_allows_web(name)
            else:
                _st = BioTemplateStore(db_path, config_manager=config_manager)
                _ok_scope = _subject_allows_web_login(
                    _st, name, store_mod, voice_v2_only=(store_mod == 'voiceprint'))
            if not _ok_scope:
                flash('该特征的适用设备范围未包含 Web 后台登录（请在特征管理中开启全局或勾选 Web 后台）', 'error')
                return redirect(url_for('login'))
        except Exception as _se:
            logger.warning('登录范围校验失败，按安全策略拒绝登录: %s', _se)
            flash('登录权限状态校验异常，请稍后重试或使用密码登录', 'error')
            return redirect(url_for('login'))
    return _begin_login_after_primary(name, login_key)


# ---------------------------------------------------------------------------
# 声纹数字口令登录（voice_challenge）：一次性随机口令 + 限时有效 + 1:1 声纹核验
# ---------------------------------------------------------------------------
_VOICE_LOGIN_CHALLENGES = {}
_VOICE_CHALLENGE_LOCK = __import__('threading').Lock()
_VOICE_START_RL = {}
_VOICE_LOGIN_SVC = {}


def _voice_login_service(vc_store):
    if 'svc' not in _VOICE_LOGIN_SVC:
        from biometrics import BiometricRegistry
        from biometrics.service import BiometricService
        _VOICE_LOGIN_SVC['svc'] = BiometricService(
            BiometricRegistry(config_manager=config_manager), vc_store,
            config_manager=config_manager)
    return _VOICE_LOGIN_SVC['svc']


@app.route('/api/login/voice_challenge/start', methods=['POST'])
def api_voice_challenge_start():
    ip = request.remote_addr or 'unknown'
    now = time.time()
    with _VOICE_CHALLENGE_LOCK:
        arr = [t for t in _VOICE_START_RL.get(ip, []) if now - t < 60.0]
        if len(arr) >= 12:
            return jsonify({'ok': False, 'status': 'error', 'message': '获取口令过于频繁，请 1 分钟后再试'}), 429
        arr.append(now)
        _VOICE_START_RL[ip] = arr
        for k in list(_VOICE_LOGIN_CHALLENGES.keys()):
            if now - _VOICE_LOGIN_CHALLENGES[k].get('ts', 0) > 120.0:
                _VOICE_LOGIN_CHALLENGES.pop(k, None)
        while len(_VOICE_LOGIN_CHALLENGES) >= 500:
            _VOICE_LOGIN_CHALLENGES.pop(next(iter(_VOICE_LOGIN_CHALLENGES)))
        from biometrics.voice_challenge import generate_challenge
        digits = generate_challenge()
        import secrets as _sec
        cid = _sec.token_urlsafe(24)
        _VOICE_LOGIN_CHALLENGES[cid] = {'digits': digits, 'ts': now}
    return jsonify({'ok': True, 'status': 'ok', 'challenge_id': cid,
                    'digits': digits, 'text': digits, 'expires_in': 120})


def _try_voice_challenge_login(form, files):
    import tempfile
    cid = str(form.get('challenge_id') or '').strip()
    with _VOICE_CHALLENGE_LOCK:
        entry = _VOICE_LOGIN_CHALLENGES.pop(cid, None)  # 一次性消费：任何尝试后立即作废，防重放与爆破
    if not entry or (time.time() - float(entry.get('ts') or 0)) > 120.0:
        return False, '', '数字口令未获取、已过期或已被使用，请点击「获取数字口令」重新获取', ''
    digits = str(entry.get('digits') or '')
    wav_bytes = b''
    fobj = files.get('audio_file') if files else None
    if fobj is not None:
        wav_bytes = fobj.read()
    if not wav_bytes:
        raw_b64 = str(form.get('audio_data') or form.get('sample_data') or '').strip()
        if ',' in raw_b64 and raw_b64.startswith('data:'):
            raw_b64 = raw_b64.split(',', 1)[1]
        try:
            wav_bytes = base64.b64decode(raw_b64, validate=False) if raw_b64 else b''
        except Exception:
            wav_bytes = b''
    if len(wav_bytes) < 200:
        return False, '', '未接收到有效的朗读音频，请录音后提交', ''
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as tf:
            tf.write(wav_bytes)
            tmp_path = tf.name
        from biometrics.store import BioTemplateStore
        from biometrics import voice_challenge as _vc_mod
        vc_store = BioTemplateStore(os.path.join(BASE_DIR, 'dd', 'biometrics.db'),
                                    config_manager=config_manager)
        vc_svc = _voice_login_service(vc_store)
        voice_username = str(form.get('voice_username') or '').strip()
        candidates = []
        if voice_username:
            candidates = [voice_username]
        else:
            pool = ['admin'] + sorted(load_roles(BASE_DIR).keys())
            for nm in dict.fromkeys(pool):
                r = _admin_role_for_login(nm)
                if r and 'voice_challenge' in (r.get('login_modalities') or []):
                    candidates.append(nm)
            candidates = candidates[:40]
        last_reason = '声纹相似度或口令朗读不匹配'
        # 性能与防爆破优化：仅对真实可解码 WAV 预计算一次口令内容与 16k 重采样波形，
        # 供多候选复用（内容不匹配直接拒绝）；不可预解码的音频仍走原 verify_voice_factor 内部解码路径。
        try:
            content_res, pair_res = _vc_mod.prepare_voice_factor_audio(tmp_path, target_digits=digits)
        except Exception:
            content_res, pair_res = None, None
        if pair_res is not None and content_res is not None and not content_res.get('passed'):
            return False, (candidates[0] if len(candidates) == 1 else ''), str(content_res.get('reason') or '口令内容不匹配'), ''
        extra_pre_kw = ({'precomputed_content': content_res, 'precomputed_pair': pair_res}
                        if pair_res is not None else {})
        for subj in candidates:
            role = _admin_role_for_login(subj)
            if not role or 'voice_challenge' not in (role.get('login_modalities') or []):
                last_reason = '该账号未启用「声纹口令」管理员登录权限'
                continue
            try:
                res = _vc_mod.verify_voice_factor(
                    vc_svc, vc_store, subj, tmp_path, target_digits=digits, **extra_pre_kw)
            except Exception as exc:
                logger.warning('声纹口令核验异常 subject=%s: %s', subj, exc)
                continue
            if res.get('passed'):
                if _is_subject_blacklisted_web(subj):
                    return False, subj, '该账号已被列入黑名单', ''
                return True, subj, '', digits
            last_reason = str(res.get('reason') or last_reason)
        return False, (candidates[0] if len(candidates) == 1 else ''), last_reason, ''
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


@app.route('/login', methods=['GET', 'POST'])
def login():
    """Login Page"""
    if request.method == 'POST':
        ip = request.remote_addr or 'unknown'
        rate_key = _login_bucket_key(ip)
        if _login_rate_limited(rate_key):
            flash('登录失败次数过多，请 15 分钟后再试', 'error')
            return render_template('login.html', login_modalities=_available_admin_login_modalities(),
                                   bio_modalities=_admin_bio_modalities()), 429
        login_type = request.form.get('login_type')

        # 安全铁律：后台登录一律禁止自由朗读声纹（无随机口令内容校验，录音可重放），
        # 声纹仅允许现场「声纹·数字口令挑战」；此处直接拒绝并计入登录失败限流。
        if login_type == 'voiceprint':
            db_manager.add_admin_log('unknown', 'login_failed', 'web_admin',
                                     'Voiceprint free-speech login rejected (disabled by security policy)',
                                     'high')
            _record_failed_login(rate_key)
            flash('安全策略已禁止自由朗读声纹登录后台，请使用密码、人脸、声纹数字口令或签名登录', 'error')
            return redirect(url_for('login'))

        if login_type == 'password':
            password = request.form.get('password') or ''
            username_in = (request.form.get('username') or '').strip() or 'admin'
            auth_user = None
            try:
                from web_admin import feature_ops as _fops
                # 密码登录只查角色与凭据库，不构建 BioTemplateStore：
                # 最小 config.ini（未生成 Fernet key）或加密库未就绪时也必须能用密码登录
                _fctx_pwd = _fops.FeatureContext(
                    BASE_DIR, config_manager, defer_store=True, ip=request.remote_addr or '')
                auth_user, _new_h = _fops.authenticate_password(_fctx_pwd, username_in, password)
            except Exception as _pexc:
                logger.error('密码登录校验异常: %s', _pexc)
            if auth_user:
                _clear_login_attempts(rate_key)
                return _begin_login_after_primary(auth_user, 'password', flash_msg='登录成功')
            db_manager.add_admin_log(username_in or 'unknown', 'login_failed', 'web_admin',
                                     'Password login failed（密码错误、非管理员账号或未设置密码）', 'medium')
            flash('账号或密码错误（非内置管理员需在管理员名单内并已设置登录密码）', 'error')
            _record_failed_login(rate_key)
            return redirect(url_for('login'))

        elif login_type == 'voice_challenge':
            ok_vc, subj_vc, reason_vc, _digits_used = _try_voice_challenge_login(request.form, request.files)
            if ok_vc and subj_vc:
                _clear_login_attempts(rate_key)
                return _complete_feature_login(subj_vc, 'voice_challenge')
            db_manager.add_admin_log(subj_vc or 'voice_challenge', 'login_failed', 'web_admin',
                                     f'声纹口令登录失败：{reason_vc}', 'medium')
            flash(f'声纹口令登录未通过：{reason_vc}', 'error')
            _record_failed_login(rate_key)
            return redirect(url_for('login'))
                
        elif login_type == 'face':
            image_data = request.form.get('image_data')
            if not image_data:
                flash('未接收到图像数据', 'error')
            else:
                try:
                    # Decode base64 image
                    if ',' in image_data:
                        image_data = image_data.split(',', 1)[1]

                    img_bytes = base64.b64decode(image_data)
                    nparr = np.frombuffer(img_bytes, np.uint8)
                    img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)

                    if img is None:
                        flash('无效的图像数据', 'error')
                    else:
                        if not hasattr(app, 'face_app') or app.face_app is None:
                            load_face_model()

                        if hasattr(app, 'face_app') and app.face_app:
                            faces = app.face_app.get(img)
                            if not faces:
                                flash('未检测到人脸，请正对摄像头', 'error')
                            elif len(faces) > 1:
                                flash('检测到多张人脸，请确保画面中只有本人一人', 'error')
                            else:
                                # 先做 PAD 活体门控，再做模板比对（防照片直接匹配后台账号）
                                ok_live, live_reason = _verify_web_face_liveness(
                                    img, faces[0].bbox, getattr(faces[0], 'kps', None))
                                if not ok_live:
                                    db_manager.add_admin_log(
                                        'unknown', 'login_failed', 'web_admin',
                                        f'Face login liveness rejected: {live_reason}', 'medium')
                                    flash(live_reason, 'error')
                                    _record_failed_login(rate_key)
                                    return redirect(url_for('login'))
                                embedding = faces[0].embedding
                                try:
                                    match_name, similarity, matched_device, _ = db_manager.find_best_match(embedding, device_id='WEB')
                                except TypeError:
                                    match_name, similarity, matched_device, _ = db_manager.find_best_match(embedding)

                                if match_name and similarity > 0.6:
                                    role = _admin_role_for_login(match_name)
                                    if role and 'face' in (role.get('login_modalities') or []):
                                        _clear_login_attempts(rate_key)
                                        return _complete_feature_login(match_name, 'face')
                                    db_manager.add_admin_log(match_name, 'login_failed', 'web_admin',
                                                             'Face login failed: not allowed', 'medium')
                                    flash('该人脸未启用“人脸”后台登录权限，请使用密码登录', 'error')
                                else:
                                    flash('人脸验证未通过，请正对摄像头后重试或使用密码登录', 'error')
                        else:
                            flash('人脸识别模型加载失败，请联系管理员', 'error')

                except Exception as e:
                    flash('登录验证未通过，请重试或使用密码登录', 'error')
                    logger.error(f"Login error: {e}")

        elif login_type == 'signature':
            sample_data = request.form.get('sample_data') or request.form.get('image_data') or ''
            strokes_raw = request.form.get('strokes') or ''
            if not strokes_raw and not sample_data:
                flash('请先在签名框内手写签名再提交', 'error')
            else:
                try:
                    result = verify_signature_login(
                        config_manager, BASE_DIR,
                        strokes_raw=strokes_raw or None,
                        image_data=sample_data or None,
                        input_type=request.form.get('input_type'),
                        t_unit=request.form.get('t_unit') or 's',
                    )
                    role = _admin_role_for_login(result.subject) if result.passed else None
                    if result.passed and role and login_type in (role.get('login_modalities') or []):
                        _clear_login_attempts(rate_key)
                        return _complete_feature_login(result.subject, login_type)
                    db_manager.add_admin_log(result.subject or 'unknown', 'login_failed', 'web_admin',
                                             f'{login_type} login failed: score={result.score:.3f}', 'medium')
                    flash('签名验证未通过，请按平时习惯完整书写后再试' if not result.passed
                          else '该签名未启用后台登录权限', 'error')
                except Exception as e:
                    flash('登录验证出现异常，请重试', 'error')
                    logger.error(f"{login_type} login error: {e}")

        # If POST failed, redirect back to login (flashed messages will show)
        _record_failed_login(rate_key)
        return redirect(url_for('login'))

    # GET request
    if session.get('pending_2fa') and request.args.get('cancel') == '1':
        session.clear()
        flash('已取消登录', 'info')
        return redirect(url_for('login'))
    if session.get('pending_2fa'):
        return redirect(url_for('login_2fa'))
    return render_template('login.html', login_modalities=_available_admin_login_modalities(),
                           bio_modalities=_admin_bio_modalities())


@app.route('/login/2fa', methods=['GET', 'POST'])
def login_2fa():
    """云端 Web 后台登录二次验证（TOTP 动态码，独立于门禁通行策略）。"""
    if session.get('logged_in'):
        return redirect(url_for('index'))
    pending = bool(session.get('pending_2fa') and session.get('pending_user'))
    if not pending:
        flash('请先完成账号验证，再输入动态码', 'info')
        return redirect(url_for('login'))
    user = str(session.get('pending_user') or '')
    login_type = str(session.get('pending_login_type') or '')
    try:
        pending_ts = float(session.get('pending_2fa_ts') or 0)
    except (TypeError, ValueError):
        pending_ts = 0.0
    if pending_ts <= 0 or (time.time() - pending_ts) > _LOGIN_2FA_PENDING_TTL:
        session.clear()
        flash('二次验证已超时，请重新登录', 'error')
        return redirect(url_for('login'))
    display_name = str(session.get('pending_display_name') or user)
    # 角色/黑名单在 2FA 待确认期间仍可能变化，进入验证与提交时都重新确认
    role = _admin_role_for_login(user)
    if not role or _is_subject_blacklisted_web(user):
        session.clear()
        flash('该账号已失去后台登录权限，请重新登录', 'error')
        return redirect(url_for('login'))
    try:
        still_bound = _login_2fa_required_for(user)
    except Exception as exc:
        logger.warning('读取登录动态码状态失败: %s', exc)
        still_bound = True
    if not still_bound:
        session.clear()
        flash('该账号的动态码二次验证已解绑，请重新登录', 'error')
        return redirect(url_for('login'))

    if request.method == 'POST':
        rate_key = _login_bucket_key(request.remote_addr or 'unknown')
        if _login_rate_limited(rate_key):
            flash('验证失败次数过多，请 15 分钟后再试', 'error')
            return render_template('login_totp.html', pending_user=display_name,
                                   pending_login_type=login_type), 429
        code_raw = str(request.form.get('code') or '').strip().replace(' ', '')
        if len(code_raw) != 6 or not code_raw.isdigit():
            _record_failed_login(rate_key)
            db_manager.add_admin_log(user, 'login_failed', 'web_admin',
                                     '登录动态码 2FA 格式无效', 'medium')
            flash('请输入身份验证器上的 6 位数字动态码', 'error')
            return render_template('login_totp.html', pending_user=display_name,
                                   pending_login_type=login_type), 400
        try:
            from biometrics import totp as _totp_mod
            out = _totp_mod.verify_for_subject(_login_totp_store(), user, code_raw)
        except Exception as exc:
            logger.warning('登录动态码校验异常: %s', exc)
            _record_failed_login(rate_key)
            flash('动态码校验异常，请稍后重试', 'error')
            return render_template('login_totp.html', pending_user=display_name,
                                   pending_login_type=login_type), 500
        if out.get('passed'):
            _clear_login_attempts(rate_key)
            return _finalize_login_session(
                user, login_type, via_2fa=True,
                flash_msg=('登录成功，已通过动态码二次验证' if login_type == 'password'
                           else f'欢迎回来, {user}'))
        _record_failed_login(rate_key)
        reason = str(out.get('reason') or '动态码验证失败')
        if out.get('locked'):
            flash('动态码连续错误次数过多，请稍后再试', 'error')
        elif out.get('replay'):
            flash('该动态码已使用过，请等待身份验证器刷新后输入新的 6 位码', 'error')
        else:
            flash(f'动态码验证失败：{reason}', 'error')
        try:
            db_manager.add_admin_log(user, 'login_failed', 'web_admin',
                                     f'登录动态码 2FA 未通过：{reason}', 'medium')
        except Exception:
            pass
        return render_template('login_totp.html', pending_user=display_name,
                               pending_login_type=login_type), 400

    return render_template('login_totp.html', pending_user=display_name,
                           pending_login_type=login_type)


@app.route('/logout')
def logout():
    """Logout"""
    user = session.get('user', 'unknown')
    db_manager.add_admin_log(user, 'logout', 'web_admin', 'User logged out', 'normal')
    session.clear()
    flash('已退出登录', 'info')
    return redirect(url_for('login'))

# --- Routes ---

def _refresh_registered_devices():
    """把云端已批准设备补登到本地 device_info，供仪表盘和设备管理共用。

    以前只有打开「设备管理」才做这一步，所以刚登录仪表盘会看到 0 台在线；
    现在首页也先补登，在线数不会因为“没进过设备页”而少算。
    """
    for row in cloud_devices.by_status('approved'):
        try:
            db_manager.register_device(
                row.get('device_id') or row.get('key'),
                machine_code=str(row.get('board') or '')[:32],
                uid=row.get('uid') or '',
                last_seen=row.get('last_seen') or None,
            )
        except Exception as exc:
            logger.debug('补登已批准设备失败: %s', exc)


@app.route('/')
def index():
    """Dashboard"""
    _refresh_registered_devices()
    total_users = 0
    all_names = db_manager.get_all_names()
    for name in all_names:
        user_faces = db_manager.database.get(name, [])
        total_users += len(user_faces)
    
    # Get device stats（只统计已注册边缘终端，云端 Web 主机本身不算设备）
    devices = db_manager.get_all_devices()
    online_devices = sum(1 for d in devices if d.get('is_online'))
    total_devices = len(devices)
    
    # Get today's attendance count
    attendance_records = db_manager.get_attendance_records(limit=1000)
    today_attendance = 0
    from datetime import datetime
    today_str = datetime.now().strftime("%Y-%m-%d")
    for record in attendance_records:
        if str(record[2]).startswith(today_str):
            today_attendance += 1

    # Get today's access count
    access_records = db_manager.get_access_records(limit=1000)
    today_access = 0
    for record in access_records:
        # Schema: id, user_name, timestamp, direction, status, ...
        # record[2] is timestamp
        if str(record[2]).startswith(today_str) and str(record[4]) == "Allowed":
            today_access += 1

    current_mode = config_manager.get_mode()
    mysql_config = config_manager.get_mysql_config()
    database_backend = config_manager.get_database_backend()
    try:
        services = config_manager.get_services()
    except Exception:
        services = {'cloud', 'edge'}
    try:
        web_config = config_manager.get_web_admin_config()
    except Exception:
        web_config = {'protocol': 'http', 'host': '0.0.0.0', 'port': 6100}
    try:
        pending_devices = len(cloud_devices.by_status('pending'))
    except Exception:
        pending_devices = 0
    edge_last_seen = ''
    for device in devices:
        value = str(device.get('last_seen') or '').strip()
        if value and value > edge_last_seen:
            edge_last_seen = value
    if {'cloud', 'edge'} <= services:
        deployment = '云端 + 边缘一体'
    elif 'edge' in services:
        deployment = '仅边缘节点'
    else:
        deployment = '仅云端'
    try:
        from biometrics.hardware import runtime_metrics
        runtime = runtime_metrics()
    except Exception:
        runtime = {}
    import platform as platform_module
    mode_labels = {
        'test': '测试模式',
        'attendance': '考勤模式',
        'access': '门禁模式',
        'access control': '门禁模式',
        'production': '正式模式',
    }
    system_status = {
        'scope': '云端服务（Web 后台所在主机）',
        'deployment': deployment,
        'mode': mode_labels.get(str(current_mode).lower(), str(current_mode or '未设置')),
        'database': ('MySQL · ' + mysql_config['host']) if database_backend == 'mysql'
                    else 'SQLite（本地）',
        'web': f"{web_config.get('protocol', 'http')}://{web_config.get('host', '0.0.0.0')}:{web_config.get('port', 6100)}",
        'platform': f"{platform_module.system()} {platform_module.release()} · {platform_module.machine()}",
        'python': platform_module.python_version(),
        'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }
    system_status.update(runtime)
    
    return render_template('index.html', 
                           total_users=total_users, 
                           today_attendance=today_attendance,
                           today_access=today_access,
                           current_mode=current_mode,
                           mysql_host=mysql_config['host'],
                           online_devices=online_devices,
                           total_devices=total_devices,
                           system_status=system_status)


@app.route('/ai_assistant')
def ai_assistant():
    """AI 助手：内置 Agent（自建对话）+ 可选 Dify 实例"""
    dify = {'enabled': False, 'embed_url': '', 'title': 'Dify 智能助手', 'note': ''}
    try:
        from agent_tools.assistant import dify_config
        dify = dify_config(_assistant_store)
    except Exception:
        app.logger.exception('load dify config failed')
    return render_template('ai_assistant.html', dify=dify)


@app.route('/agent_reports')
def agent_reports():
    """巡检日报列表"""
    reports = db_manager.get_agent_reports(limit=100)
    try:
        from agent_tools.agency.inspection_report import derive_report_meta, render_report_html
    except Exception:
        derive_report_meta = None
        render_report_html = None
    for item in reports or []:
        content = item.get('content') or ''
        item['summary'] = item.get('summary') or ''
        item['categories'] = item.get('categories') or []
        item['html'] = ''
        if derive_report_meta is not None:
            try:
                meta = derive_report_meta(content, item.get('status') or 'normal',
                                          item.get('summary'), item.get('categories'))
                item['status'] = meta['status']
                item['summary'] = meta['summary']
                item['categories'] = meta['categories']
            except Exception:
                app.logger.exception('derive inspection report meta failed')
        if render_report_html is not None:
            try:
                item['html'] = render_report_html(content)
            except Exception:
                app.logger.exception('render inspection report html failed')
    try:
        agent_info = _agency_service.page_brief('inspection_agent')
    except Exception:
        agent_info = {}
    return render_template('agent_reports.html', reports=reports, agent_info=agent_info)


@app.route('/api/agent/report', methods=['POST'])
def api_agent_report():
    """接收 Dify 定时工作流推送的巡检日报（token 鉴权）"""
    from datetime import datetime
    web = config_manager.get_web_admin_config()
    token = web.get('token', '')
    auth = request.headers.get('Authorization', '')
    provided = auth.replace('Bearer ', '').strip() if auth else request.headers.get('X-Auth-Token', '')
    if not token or provided != token:
        return jsonify({'status': 'error', 'error': 'unauthorized'}), 401

    data = request.get_json(silent=True) or {}
    report_date = data.get('report_date') or datetime.now().strftime('%Y-%m-%d')
    title = data.get('title') or f'巡检日报 {report_date}'
    content = data.get('content') or ''
    status = data.get('status') or 'normal'

    if not content:
        return jsonify({'status': 'error', 'error': 'missing content'}), 400

    if db_manager.save_agent_report(report_date, title, content, status):
        db_manager.add_admin_log('agent', 'report_push', 'agent_reports', f'{report_date}: {title}', 'normal')
        # 异常日报触发通知（后台线程分发，不阻塞响应）
        if status in ('warning', 'critical'):
            center = get_notify_center()
            if center:
                center.dispatch_async(Event(
                    type='agent_report',
                    level=status,
                    title=title,
                    content=content,
                    meta={'report_date': report_date},
                ))
        return jsonify({'status': 'ok'})
    return jsonify({'status': 'error', 'error': 'save failed'}), 500

@app.route('/statistics')
def statistics():
    """Statistics Page with advanced time filtering"""
    from datetime import datetime, timedelta
    
    time_range = request.args.get('time_range', 'today')
    start_date_str = request.args.get('start_date')
    end_date_str = request.args.get('end_date')
    device_id = request.args.get('device_id', 'all')
    
    start_date = None
    end_date = None
    
    now = datetime.now()
    today = now.date()
    
    if time_range == 'today':
        start_date = datetime.combine(today, datetime.min.time())
        end_date = now
    elif time_range == 'yesterday':
        start_date = datetime.combine(today - timedelta(days=1), datetime.min.time())
        end_date = datetime.combine(today - timedelta(days=1), datetime.max.time())
    elif time_range == 'this_week':
        start_date = datetime.combine(today - timedelta(days=today.weekday()), datetime.min.time())
        end_date = now
    elif time_range == 'this_month':
        start_date = datetime.combine(today.replace(day=1), datetime.min.time())
        end_date = now
    elif time_range == 'last_month':
        last_month_end = today.replace(day=1) - timedelta(days=1)
        start_date = datetime.combine(last_month_end.replace(day=1), datetime.min.time())
        end_date = datetime.combine(last_month_end, datetime.max.time())
    elif time_range == 'this_year':
        start_date = datetime.combine(today.replace(month=1, day=1), datetime.min.time())
        end_date = now
    elif time_range == 'last_week':
        # Last week (Monday to Sunday)
        start_of_this_week = today - timedelta(days=today.weekday())
        start_date = datetime.combine(start_of_this_week - timedelta(days=7), datetime.min.time())
        end_date = datetime.combine(start_of_this_week - timedelta(days=1), datetime.max.time())
    elif time_range == 'last_year':
        last_year_end = today.replace(month=1, day=1) - timedelta(days=1)
        start_date = datetime.combine(last_year_end.replace(month=1, day=1), datetime.min.time())
        end_date = datetime.combine(last_year_end, datetime.max.time())
    elif time_range == 'custom' and start_date_str and end_date_str:
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%dT%H:%M')
            end_date = datetime.strptime(end_date_str, '%Y-%m-%dT%H:%M')
        except ValueError:
            pass
            
    # Format for DB
    s_str = start_date.strftime('%Y-%m-%d %H:%M:%S') if start_date else None
    e_str = end_date.strftime('%Y-%m-%d %H:%M:%S') if end_date else None
    
    stats = db_manager.get_statistics(start_date=s_str, end_date=e_str, device_id=device_id)
    cloud_devices = db_manager.get_all_devices()
    
    return render_template('statistics.html', 
                           stats=stats, 
                           time_range=time_range,
                           start_date=start_date_str,
                           end_date=end_date_str,
                           selected_device=device_id,
                           cloud_devices=cloud_devices)

@app.route('/device_management')
def device_management():
    """Device Management Page"""
    local_device = db_manager.get_local_device_info()
    # 已批准 = 已注册：每次打开顺手补登一次，老部署不用重新点批准
    _refresh_registered_devices()
    device_rows = db_manager.get_all_devices()
    # 审批卡片按名单切换：pending 默认；white/black/silent 对应三个名单按钮
    list_filter = (request.args.get('list') or 'pending').strip().lower()
    status_map = {'pending': 'pending', 'white': 'approved', 'black': 'blocked',
                  'silent': 'silent', 'approved': 'approved', 'blocked': 'blocked'}
    status = status_map.get(list_filter, 'pending')
    pending_devices = cloud_devices.by_status(status)
    return render_template('devices.html', local_device=local_device,
                           devices=device_rows, pending_devices=pending_devices,
                           list_filter=list_filter, list_status=status)


@app.route('/devices/approval/<device_id>/<action>', methods=['POST'])
def decide_device_access(device_id, action):
    """边缘接入审批：白名单 / 静默 24h / 黑名单 / 移出后重新申请。"""
    current = cloud_devices.status(device_id)
    if action == 'approve':
        if current == 'blocked':
            flash('该设备在黑名单，请先移出黑名单再批准', 'error')
            return redirect(url_for('device_management'))
        cloud_devices.set_status(device_id, 'approved')
        note = '已加入白名单'
        # 通过审批即进入“已注册设备”，写本地库（MySQL 只是可选后端）
        record = cloud_devices.get(device_id)
        db_manager.register_device(
            record.get('device_id') or device_id,
            machine_code=str(record.get('board') or '')[:32],
            uid=record.get('uid') or '',
            last_seen=record.get('last_seen') or None,
        )
    elif action == 'reject':
        cloud_devices.set_status(device_id, 'silent')
        note = '已拒绝，进入 24 小时静默名单'
    elif action == 'block':
        if current == 'approved':
            flash('该设备在白名单，请先移出白名单再加入黑名单', 'error')
            return redirect(url_for('device_management'))
        cloud_devices.set_status(device_id, 'blocked')
        note = '已加入黑名单'
    elif action == 'release':
        cloud_devices.release(device_id)
        note = '已移出名单，回到待审批'
    else:
        flash('未知审批动作', 'error')
        return redirect(url_for('device_management'))
    user = session.get('user', 'admin')
    db_manager.add_admin_log(user, f'device_{action}', device_id, note, 'high')
    flash(f'设备 {device_id} {note}', 'success')
    return redirect(url_for('device_management'))

@app.route('/devices/delete/<device_id>', methods=['POST'])
def delete_device(device_id):
    """Unbind device"""
    user = session.get('user', 'admin')
    
    # Prevent unbinding the local device
    local_device = db_manager.get_local_device_info()
    if local_device and local_device.get('device_id') == device_id:
        db_manager.add_admin_log(user, 'delete_device_failed', device_id, 'Attempted to unbind local device', 'medium')
        flash('不能解绑本机设备', 'error')
        return redirect(url_for('device_management'))
        
    if db_manager.delete_device(device_id):
        db_manager.add_admin_log(user, 'delete_device', device_id, 'Device unbound', 'high')
        flash('设备已解绑', 'success')
    else:
        db_manager.add_admin_log(user, 'delete_device_failed', device_id, 'Failed to unbind device', 'medium')
        flash('解绑失败', 'error')
    return redirect(url_for('device_management'))

@app.route('/api/device_settings/<device_id>', methods=['GET', 'POST'])
def device_settings_api(device_id):
    if 'user' not in session:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    device_id = _canonical_device_id(device_id)
        
    if request.method == 'GET':
        details = db_manager.get_device_details(device_id)
        if details:
            return jsonify({
                'success': True, 
                'business_mode': details.get('business_mode', 'Test'),
                'startup_mode': details.get('startup_mode', 'Sync')
            })
        return jsonify({'success': False, 'message': 'Device not found'}), 404
        
    elif request.method == 'POST':
        data = request.json
        business_mode = data.get('business_mode')
        startup_mode = data.get('startup_mode')
        
        # update server db
        from datetime import datetime
        updated_at = datetime.now().timestamp()
        if db_manager.update_device_config(device_id, business_mode, startup_mode, updated_at):
            return jsonify({'success': True, 'message': 'Settings updated'})
        return jsonify({'success': False, 'message': 'Failed to update settings'}), 500

def _device_is_online(details: dict) -> bool:
    """详情页在线状态与设备列表保持同一口径：最近 90 秒有上报。"""
    if details.get('is_online') is not None:
        return bool(details.get('is_online'))
    last_seen = details.get('last_seen')
    if not last_seen:
        return False
    try:
        from datetime import datetime
        if hasattr(last_seen, 'timestamp'):
            stamp = last_seen
        else:
            stamp = datetime.strptime(str(last_seen)[:19], '%Y-%m-%d %H:%M:%S')
        return (datetime.now() - stamp).total_seconds() < 90
    except Exception:
        return False

def _canonical_device_id(device_id: str) -> str:
    """把端侧 Kiosk 编号映射到上云 Sync 编号，详情/设置按同一台机器查询。"""
    device_id = str(device_id or '').strip()
    if not device_id:
        return device_id
    pairs = []
    try:
        pairs.append((config_manager.get_section('Kiosk') or {},
                      config_manager.get_section('Sync') or {}))
    except Exception:
        pass
    for filename in ('edge.ini', 'cloud.ini', 'config.ini'):
        path = os.path.join(BASE_DIR, filename)
        if not os.path.exists(path):
            continue
        try:
            parser = configparser.ConfigParser()
            parser.read(path, encoding='utf-8')
            kiosk = dict(parser['Kiosk']) if parser.has_section('Kiosk') else {}
            sync = dict(parser['Sync']) if parser.has_section('Sync') else {}
            pairs.append((kiosk, sync))
        except Exception:
            continue
    aliases = {}
    for kiosk_sec, sync_sec in pairs:
        kiosk = str(kiosk_sec.get('device_id') or '').strip()
        sync = str(sync_sec.get('device_id') or '').strip()
        if kiosk and sync:
            aliases[kiosk] = sync
            aliases[sync] = sync
    return aliases.get(device_id, device_id)


@app.route('/api/device_details/<device_id>')
def device_details(device_id):
    """Get device details JSON"""
    device_id = _canonical_device_id(device_id)
    details = db_manager.get_device_details(device_id)
    if details:
        # 本机详情里没上报的硬件字段，用实时系统信息补上，避免整页都是“未上报”
        is_local = False
        try:
            from managers import detect_lan_ip
            ip = str(details.get('ip_address') or '').split(':')[0]
            local_id = str((db_manager.get_local_device_info() or {}).get('device_id') or '')
            if (ip and ip == detect_lan_ip()) or (local_id and device_id == local_id):
                is_local = True
                from biometrics.hardware import system_profile
                pf = system_profile()
                live = db_manager.collect_system_info() or {}

                def _fill(field, value):
                    if not details.get(field) and value:
                        details[field] = value

                def _live(field, value):
                    if value:
                        details[field] = value

                # 本机能直接探测的字段以实时结果为准，避免旧上报值或空值残留
                _live('processor_info', '%s (%s 核)' % (
                    pf.get('processor') or pf.get('machine') or '未知', pf.get('cpu_count') or 0))
                _live('memory_capacity', ('%s GB' % pf['memory_gb']) if pf.get('memory_gb') else '')
                _live('os_compatibility', ('%s %s' % (pf.get('system') or '', pf.get('release') or '')).strip())
                _live('arch', pf.get('machine'))
                _live('storage_info', pf.get('storage_info'))
                _live('expansion_slots', pf.get('expansion_slots'))
                _live('model', pf.get('model'))
                _live('manufacturer', pf.get('manufacturer'))
                _live('serial_number', pf.get('serial_number'))
                _live('production_date', pf.get('production_date'))
                _live('firmware_version', live.get('firmware_version'))
                _live('network_interface', live.get('network_interface'))
                _live('power_status', live.get('power_status'))
                _live('run_status', live.get('run_status'))
                _live('start_time', live.get('start_time'))
                _live('runtime_duration', live.get('runtime_duration'))
                _live('resource_usage', live.get('resource_usage'))
                _fill('device_type', '边缘终端')
        except Exception as exc:
            logger.debug('本机详情补充系统信息失败: %s', exc)
        details['is_online'] = True if is_local else _device_is_online(details)
        return jsonify({'success': True, 'data': details})
    return jsonify({'success': False, 'message': 'Device not found'})

# ----------------------------------------------------------------------------
# 云端 → 边缘：摄像头只读检测与快照（不提供写入，机位切换仍在边缘终端管理台）
# ----------------------------------------------------------------------------
def _edge_base_url(device_id):
    """边缘单元的访问地址：优先用设备上报 IP，端口/协议跟 WebAdmin 配置一致。"""
    details = db_manager.get_device_details(device_id) or {}
    host = str(details.get('ip_address') or '').strip()
    if not host:
        raise ValueError('该设备还没有上报 IP 地址，云端不知道去哪里连它')
    if host.startswith('http://') or host.startswith('https://'):
        return host.rstrip('/')
    web_cfg = config_manager.get_web_admin_config() or {}
    scheme = str(os.environ.get('CAOS_EDGE_SCHEME')
                 or web_cfg.get('protocol') or 'http').strip().lower()
    port = str(os.environ.get('CAOS_EDGE_PORT') or web_cfg.get('port') or '6100').strip()
    return f'{scheme}://{host}:{port}'


def _local_edge_url(path: str) -> str:
    """一体化部署：云端和边缘同进程同端口，走回环访问自己的 edge 蓝图。"""
    web_cfg = config_manager.get_web_admin_config() or {}
    port = str(os.environ.get('CAOS_EDGE_PORT') or web_cfg.get('port') or '6100').strip()
    return f'http://127.0.0.1:{port}{path}'


def _edge_headers(body=b'', method: str = 'GET', url: str = ''):
    """云边同一套 HMAC V2：绑定 method + path/query + body + nonce，边缘端 edge_camera 按 V2 校验。"""
    from biometrics.sync import sync_auth_headers
    target = url or request.path
    body_bytes = body if isinstance(body, bytes) else str(body or '').encode('utf-8')
    headers = {}
    secret = _sync_hmac_secret()
    if secret:
        headers.update(sync_auth_headers(secret, method, target, body_bytes, style='sync'))
    else:
        token = _expected_token('sync')
        if token:
            headers['Authorization'] = f'Bearer {token}'
    return headers


@app.route('/api/local_camera_apply', methods=['POST'])
def api_local_camera_apply():
    """本机（一体化部署）改采集分辨率：直接打回环的 edge_camera，不依赖云端设备表。

    单机模式没有注册设备，设备详情里的摄像头 tab 用不上，常规设置页走这里。
    """
    if 'user' not in session:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
    import urllib.error
    import urllib.request
    body = request.get_data() or b'{}'
    headers = _edge_headers(body, method='POST', url='/api/edge/cameras/apply')
    headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(_local_edge_url('/api/edge/cameras/apply'),
                                 data=body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return Response(resp.read(), status=resp.status, mimetype='application/json')
    except urllib.error.HTTPError as exc:
        # 400（分辨率不在白名单）/409（端侧终端不在线）要原样透传，界面才能提示原因
        return Response(exc.read(), status=exc.code, mimetype='application/json')
    except Exception as exc:
        return jsonify({'ok': False, 'message': f'边缘机位服务不可达：{exc}'}), 502


@app.route('/api/local_pin_reset', methods=['POST'])
def api_local_pin_reset():
    """本机清空端侧管理员 PIN：安全设置页调用，走回环到边缘安全服务。

    这里只转发，真正的执行在端侧 UI 的 IPC；端侧没运行就原样返回 409，
    界面据此提示「现场或 SSH 处理」，不做写配置的降级。
    """
    if 'user' not in session:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
    import urllib.error
    import urllib.request
    body = b'{"confirm": true}'
    headers = _edge_headers(body, method='POST', url='/api/edge/security/pin-reset')
    headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(_local_edge_url('/api/edge/security/pin-reset'),
                                 data=body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = resp.read()
        db_manager.add_admin_log(session.get('user', 'admin'), 'security_action',
                                 'edge_pin_reset', 'Cleared terminal admin PIN', 'high')
        return Response(payload, status=200, mimetype='application/json')
    except urllib.error.HTTPError as exc:
        # 409 = 端侧界面没在运行；400/401 也原样透传，界面才能说清原因
        return Response(exc.read(), status=exc.code, mimetype='application/json')
    except Exception as exc:
        return jsonify({'ok': False, 'message': f'边缘安全服务不可达：{exc}'}), 502


@app.route('/api/local_cameras')
def api_local_cameras():
    """本机摄像头枚举（含当前分辨率与可选档位），供「常规设置 → 摄像头采集」使用。"""
    if 'user' not in session:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
    import urllib.request
    url = _local_edge_url('/api/edge/cameras')
    if request.args.get('refresh'):
        url += '?refresh=1'
    try:
        req = urllib.request.Request(url, headers=_edge_headers(method='GET', url=url))
        with urllib.request.urlopen(req, timeout=20) as resp:
            return Response(resp.read(), status=200, mimetype='application/json')
    except Exception as exc:
        return jsonify({'ok': False, 'message': f'边缘机位服务不可达：{exc}'}), 502


@app.route('/api/device_cameras/<device_id>')
def api_device_cameras(device_id):
    """代理边缘端的机位枚举；只读，失败时把原因原样带回来。"""
    if 'user' not in session:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
    import urllib.request
    try:
        url = _edge_base_url(device_id) + '/api/edge/cameras'
        if request.args.get('refresh'):
            url += '?refresh=1'
        req = urllib.request.Request(url, headers=_edge_headers(method='GET', url=url))
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = resp.read()
        return Response(payload, status=200, mimetype='application/json')
    except Exception as exc:
        return jsonify({'ok': False,
                        'message': f'边缘端不可达或未启用机位服务：{exc}'}), 502


_CAM_SNAPSHOT_CACHE: dict = {}
_CAM_SNAPSHOT_LOCK = threading.Lock()
_CAM_SNAPSHOT_TTL = 1.0  # 与边缘 0.8s 快照节奏对齐，吸收多标签页/手动刷新叠加


@app.route('/api/device_camera_snapshot/<device_id>')
def api_device_camera_snapshot(device_id):
    """代理一张边缘快照（串行轮询 1fps 左右，短 TTL 服务端合帧防止抓图风暴）。"""
    if 'user' not in session:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
    import urllib.request
    import urllib.parse
    key = request.args.get('key', '')
    ck = (device_id, key)
    now = time.time()
    with _CAM_SNAPSHOT_LOCK:
        hit = _CAM_SNAPSHOT_CACHE.get(ck)
        if hit and now - hit[0] < _CAM_SNAPSHOT_TTL:
            response = Response(hit[1], status=200, mimetype='image/jpeg')
            response.headers['Cache-Control'] = 'no-store, max-age=0'
            response.headers['X-Snapshot-Cache'] = 'hit'
            return response
    try:
        url = (_edge_base_url(device_id) + '/api/edge/cameras/snapshot?key='
               + urllib.parse.quote(key, safe=':'))
        req = urllib.request.Request(url, headers=_edge_headers(method='GET', url=url))
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = resp.read()
        with _CAM_SNAPSHOT_LOCK:
            for k_old, v_old in list(_CAM_SNAPSHOT_CACHE.items()):
                if time.time() - v_old[0] > 10.0:
                    _CAM_SNAPSHOT_CACHE.pop(k_old, None)
            if len(_CAM_SNAPSHOT_CACHE) >= 64:
                oldest_k = min(_CAM_SNAPSHOT_CACHE, key=lambda k: _CAM_SNAPSHOT_CACHE[k][0])
                _CAM_SNAPSHOT_CACHE.pop(oldest_k, None)
            _CAM_SNAPSHOT_CACHE[ck] = (time.time(), payload)
        response = Response(payload, status=200, mimetype='image/jpeg')
        response.headers['Cache-Control'] = 'no-store, max-age=0'
        response.headers['X-Snapshot-Cache'] = 'miss'
        return response
    except Exception as exc:
        return jsonify({'ok': False, 'message': f'取画面失败：{exc}'}), 502

@app.route('/api/device_camera_apply/<device_id>', methods=['POST'])
def api_device_camera_apply(device_id):
    """把机位切换请求转给边缘：由端侧热重启采集，等确定回执。

    边缘在端侧界面不在线时会回 409 并拒绝改配置；这里原样透传状态和消息，
    云端界面据此提示“双方都在线才能切换”。
    """
    if 'user' not in session:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
    import json as _json
    import urllib.request
    from urllib.error import HTTPError
    payload = request.get_json(silent=True) or {}
    body = _json.dumps({'backend': payload.get('backend'),
                        'index': payload.get('index'),
                        'width': payload.get('width'),
                        'height': payload.get('height')}).encode('utf-8')
    try:
        headers = _edge_headers(body, method='POST', url='/api/edge/cameras/apply')
        headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(_edge_base_url(device_id) + '/api/edge/cameras/apply',
                                     data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=14) as resp:
            data = resp.read()
        return Response(data, status=200, mimetype='application/json')
    except HTTPError as exc:
        try:
            data = exc.read()
        except Exception:
            data = b''
        if not data:
            data = _json.dumps({'ok': False,
                                'message': f'边缘拒绝切换（HTTP {exc.code}）'}).encode('utf-8')
        return Response(data, status=exc.code if 400 <= exc.code < 600 else 502,
                        mimetype='application/json')
    except Exception as exc:
        return jsonify({'ok': False,
                        'message': f'切换请求失败（边缘端不可达）：{exc}'}), 502


# ----------------------------------------------------------------------------
# 指纹采集器（拔插式）：云端 / 本机 Web → 边缘 edge_fingerprint 蓝图代理
# ----------------------------------------------------------------------------
_FP_ACTIONS = ('register', 'update', 'select', 'remove')
_FP_MAX_BODY = 64 * 1024


def _fp_edge_proxy(base: str, action: str = '', *, is_local: bool = False):
    """把 Web 管理端的采集器请求转发给边缘 /api/edge/fingerprint/collectors。"""
    import urllib.error
    import urllib.request

    if action and action not in _FP_ACTIONS:
        return jsonify({'ok': False, 'message': f'不支持的操作：{action}'}), 400
    path = '/api/edge/fingerprint/collectors' + (f'/{action}' if action else '')
    url = base + path
    method = 'GET'
    body = b''
    if action:
        method = 'POST'
        body = request.get_data() or b'{}'
        if len(body) > _FP_MAX_BODY:
            return jsonify({'ok': False, 'message': '请求体过大'}), 413
        if not body.lstrip().startswith((b'{', b'[')):
            body = b'{}'
    else:
        if request.args.get('refresh'):
            url += '?refresh=1'
    try:
        import urllib.parse
        split = urllib.parse.urlsplit(url)
        sign_target = split.path + (f'?{split.query}' if split.query else '')
        headers = _edge_headers(body, method=method, url=sign_target)
        if action:
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=(body if action else None),
                                     headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=25) as resp:
            return Response(resp.read(), status=resp.status, mimetype='application/json')
    except urllib.error.HTTPError as exc:
        # 400 参数不合法 / 401/404 原样透传，前端才能提示具体原因
        try:
            data = exc.read()
        except Exception:
            data = b''
        if not data:
            data = json.dumps({'ok': False, 'message': f'边缘拒绝请求（HTTP {exc.code}）'}).encode('utf-8')
        return Response(data, status=exc.code if 400 <= exc.code < 600 else 502,
                        mimetype='application/json')
    except Exception as exc:
        return jsonify({'ok': False, 'message': f'边缘指纹采集器服务不可达：{exc}'}), 502


@app.route('/api/local_fingerprint_collectors')
def api_local_fingerprint_collectors():
    """本机（一体化部署）指纹采集器管理：驱动/设备/已注册/当前生效。"""
    if 'user' not in session:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
    return _fp_edge_proxy(_local_edge_url(''), is_local=True)


@app.route('/api/local_fingerprint_collectors/<action>', methods=['POST'])
def api_local_fingerprint_collectors_action(action):
    if 'user' not in session:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
    return _fp_edge_proxy(_local_edge_url(''), action, is_local=True)


@app.route('/api/device_fingerprint_collectors/<device_id>')
def api_device_fingerprint_collectors(device_id):
    """代理边缘端指纹采集器快照（云端设备详情页使用）。"""
    if 'user' not in session:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
    try:
        base = _edge_base_url(device_id)
    except ValueError as exc:
        return jsonify({'ok': False, 'message': str(exc)}), 400
    return _fp_edge_proxy(base)


@app.route('/api/device_fingerprint_collectors/<device_id>/<action>', methods=['POST'])
def api_device_fingerprint_collectors_action(device_id, action):
    if 'user' not in session:
        return jsonify({'ok': False, 'message': 'Unauthorized'}), 401
    try:
        base = _edge_base_url(device_id)
    except ValueError as exc:
        return jsonify({'ok': False, 'message': str(exc)}), 400
    return _fp_edge_proxy(base, action)


def _agent_brief(agent_id):
    """页面头部展示 Agent 状态；Agent 中心异常时不阻断业务页面。"""
    try:
        return _agency_service.page_brief(agent_id)
    except Exception:
        return {}


@app.route('/run_logs')
def run_logs():
    """Run Logs Page"""
    page = int(request.args.get('page', 1))
    per_page = 50
    offset = (page - 1) * per_page
    logs = db_manager.get_system_logs(limit=per_page, offset=offset)
    
    # Simple formatting for logs
    formatted_logs = []
    for log in logs:
        formatted_logs.append({
            'id': log[0],
            'level': log[1],
            'message': log[2],
            'time': log[3],
            'module': log[4],
            'device_id': log[5] if len(log) > 5 else 'local'
        })
        
    return render_template('logs.html', logs=formatted_logs, page=page, agent_info=_agent_brief('log_agent'))

@app.route('/api/clear_logs', methods=['POST'])
def clear_logs():
    """Clear logs"""
    log_type = request.form.get('type', 'system')
    user = session.get('user', 'admin')
    
    # Allow clearing admin logs too
    if log_type not in ['system', 'admin']:
         flash('无效的日志类型', 'error')
         return redirect(request.referrer)

    if db_manager.clear_logs(log_type):
        db_manager.add_admin_log(user, 'clear_logs', log_type, 'Logs cleared', 'high')
        flash('日志已清空', 'success')
    else:
        db_manager.add_admin_log(user, 'clear_logs_failed', log_type, 'Failed to clear logs', 'medium')
        flash('清空失败', 'error')
    return redirect(request.referrer)

@app.route('/faces')
def faces():
    """旧人脸库入口已并入特征管理，保留跳转兼容书签。"""
    return redirect(url_for('features.features_page'))

def _legacy_face_ops_ctx():
    """为旧 /faces/* 路由与同步删除构造 FeatureContext（复用统一加密密钥与 store 初始化）。"""
    from web_admin.feature_ops import FeatureContext
    return FeatureContext(str(BASE_DIR), config_manager,
                          ip=str(request.remote_addr or ''))


@app.route('/faces/add', methods=['POST'])
def add_face():
    """旧录入表单兼容入口：统一委托 feature_ops face_add 原子动作（bio_templates + 镜像 + outbox）。"""
    user = str(session.get('user') or '')
    name = str(request.form.get('name') or '').strip()
    if not name:
        flash('姓名不能为空', 'error')
        return redirect(url_for('faces'))

    groups = request.form.getlist('groups')
    groups_str = ",".join(groups) if groups else "all"
    list_type = request.form.get('list_type', 'white')
    device_ids = [d.strip() for d in request.form.getlist('device_id') if d and d.strip()]
    if not device_ids or 'admin' in device_ids:
        device_ids = ['admin']

    if 'image' not in request.files:
        flash('未找到图片文件', 'error')
        return redirect(url_for('faces'))
    file = request.files['image']
    if file.filename == '':
        flash('未选择图片', 'error')
        return redirect(url_for('faces'))

    metadata = {}
    templates = config_manager.get_templates()
    for template_type in templates:
        for field in templates[template_type]:
            field_name = field['name']
            prefixed_key = f"{template_type}_{field_name}"
            if field['type'] == 'multiselect':
                values = request.form.getlist(prefixed_key) or request.form.getlist(field_name)
                if values:
                    metadata[prefixed_key] = ",".join(values)
            else:
                value = request.form.get(prefixed_key) or request.form.get(field_name)
                if value:
                    metadata[prefixed_key] = value

    try:
        import numpy as np
        import cv2
        file.seek(0)
        img_bytes = file.read()
        img = cv2.imdecode(np.frombuffer(img_bytes, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            flash('无效的图片文件', 'error')
            return redirect(url_for('faces'))
        if not hasattr(app, 'face_app') or app.face_app is None:
            load_face_model()
        faces_found = app.face_app.get(img)
        if not faces_found:
            flash('未检测到人脸，请更换图片', 'error')
            return redirect(url_for('faces'))
        if len(faces_found) > 1:
            flash('检测到多张人脸，请确保图片只有一个人', 'error')
            return redirect(url_for('faces'))

        from web_admin import feature_ops as _fops
        payload = {
            'subject': name,
            'embedding': [float(x) for x in np.asarray(faces_found[0].embedding, dtype=np.float32).reshape(-1)],
            'image_b64': base64.b64encode(img_bytes).decode('ascii'),
            'image_mime': file.mimetype or 'image/jpeg',
            'groups': groups_str,
            'list_type': list_type,
            'device_ids': device_ids,
            'source_device_id': 'admin',
            'extra_meta': metadata,
        }
        code, res = _fops.run_action(_legacy_face_ops_ctx(), 'face_add', payload, user, proxy_if_edge=True)
        flash(res.get('message') or ('添加成功' if res.get('ok') else '添加失败'),
              'success' if (res.get('ok') and code == 200) else 'error')
    except Exception as e:
        logger.error(f'添加人脸失败: {e}', exc_info=True)
        db_manager.add_admin_log(user, 'add_face_failed', name, str(e), 'medium')
        flash(f'添加失败: {e}', 'error')
    return redirect(url_for('faces'))


@app.route('/faces/edit', methods=['POST'])
def edit_face():
    """旧编辑表单兼容入口：范围/分组/名单统一走 scope 原子动作，保证与现场库和 outbox 同步一致。"""
    user = str(session.get('user') or '')
    name = str(request.form.get('name') or '').strip()
    old_device_id = request.form.get('old_device_id', 'admin')
    if not name:
        flash('姓名不能为空', 'error')
        return redirect(url_for('faces'))

    new_device_ids = [d.strip() for d in request.form.getlist('device_id') if d and d.strip()]
    if not new_device_ids:
        new_device_ids = [old_device_id]
    if 'admin' in new_device_ids:
        new_device_ids = ['admin']

    if user != 'admin' and ('admin' in new_device_ids or old_device_id == 'admin'):
        flash('权限不足：只有内置超级管理员 admin 可以把特征设为全局（admin）设备范围', 'error')
        return redirect(url_for('faces'))

    if 'groups' in request.form:
        groups_list = request.form.getlist('groups')
        groups = ",".join(groups_list) if groups_list else "all"
    else:
        groups = 'all'
    list_type = request.form.get('list_type', 'white')

    try:
        from web_admin import feature_ops as _fops
        sc = 'global' if new_device_ids == ['admin'] else 'devices'
        code, res = _fops.run_action(_legacy_face_ops_ctx(), 'scope', {
            'subject': name,
            'device_scope': sc,
            'bound_devices': [] if sc == 'global' else new_device_ids,
            'groups': groups,
            'list_type': list_type,
        }, user, proxy_if_edge=True)
        flash(res.get('message') or ('更新成功' if res.get('ok') else '更新失败'),
              'success' if (res.get('ok') and code == 200) else 'error')
    except Exception as e:
        logger.error(f'编辑人脸失败: {e}', exc_info=True)
        flash(f'更新失败: {e}', 'error')
    return redirect(url_for('faces'))


@app.route('/faces/delete/<name>/<device_id>', methods=['GET', 'POST'])
def delete_face(name, device_id):
    """旧删除链接兼容入口：GET 绝不执行变更；POST 走精细删除统一删现场库与镜像。"""
    if request.method != 'POST':
        flash('为避免链接预取误删，请登录后在「特征管理」页面选择特征并点击删除', 'info')
        return redirect(url_for('features.features_page'))
    user = str(session.get('user') or '')
    from web_admin import feature_ops as _fops
    try:
        code, res = _fops.run_action(_legacy_face_ops_ctx(), 'delete_feature', {
            'subject': name, 'modality': 'face',
        }, user, proxy_if_edge=True)
        flash(res.get('message') or ('删除完成' if res.get('ok') else '删除失败'),
              'success' if (res.get('ok') and code == 200) else 'error')
    except Exception as e:
        logger.error(f'删除人脸异常: {e}', exc_info=True)
        flash(f'删除失败: {e}', 'error')
    return redirect(url_for('faces'))


@app.route('/faces/toggle_admin/<name>', methods=['GET', 'POST'])
def toggle_admin(name):
    """旧设备管理员标志切换：GET 不变更；POST 仅内置 admin 可操作，并同步 face upsert outbox。"""
    if request.method != 'POST':
        flash('请登录后在「特征管理」页面操作管理员授权', 'info')
        return redirect(url_for('features.features_page'))
    user = str(session.get('user') or '')
    if user != 'admin':
        flash('权限不足：只有内置超级管理员 admin 可以切换设备管理员标志', 'error')
        return redirect(url_for('faces'))

    device_id = request.args.get('device_id') or request.form.get('device_id') or ''
    action = request.args.get('action') or request.form.get('action') or ''
    if not device_id:
        flash('未指定设备ID', 'error')
        return redirect(url_for('faces'))
    try:
        user_faces = db_manager.database.get(name, [])
        user_data = next((f for f in user_faces if str(f.get('device_id')) == str(device_id)), None)
        if not user_data:
            flash('未找到该设备下的人脸', 'error')
            return redirect(url_for('faces'))
        metadata = dict(user_data.get('metadata') or {})
        if isinstance(user_data.get('metadata'), str):
            try:
                metadata = dict(json.loads(user_data.get('metadata') or '{}'))
            except Exception:
                metadata = {}
        cur_flag = bool(metadata.get('is_admin'))
        if (cur_flag and action == 'grant') or ((not cur_flag) and action == 'revoke'):
            flash('状态未变化', 'info')
            return redirect(url_for('faces'))
        metadata['is_admin'] = not cur_flag
        db_manager.add_face(name, user_data['embedding'], face_image=None,
                            groups=user_data.get('groups', 'all'),
                            list_type=user_data.get('list_type', 'white'),
                            metadata=metadata, device_id=device_id, proxy=False)
        try:
            import numpy as _np
            from web_admin import feature_ops as _fops
            from web_admin import feature_sync as _fsync
            emb_list = _np.asarray(user_data['embedding'], dtype=_np.float32).reshape(-1).tolist()
            ctx_tmp = _fops.FeatureContext(str(BASE_DIR), config_manager)
            _fsync.record_items(ctx_tmp.store, [_fsync.make_item(
                f'face:{name}|{device_id}', 'face', 'upsert', name, {
                    'name': name, 'device_id': str(device_id),
                    'embedding_json': json.dumps(emb_list),
                    'groups': user_data.get('groups', 'all'),
                    'list_type': user_data.get('list_type', 'white'),
                    'metadata': metadata,
                })])
        except Exception as _se:
            logger.warning('记录 face 标志同步 outbox 失败: %s', _se)
        flash(f'已{"授予" if metadata["is_admin"] else "移除"} {name} 在 {device_id} 的管理员标志', 'success')
    except Exception as e:
        flash(f'操作失败: {e}', 'error')
    return redirect(url_for('faces'))

@app.route('/face_image/<name>')
def face_image(name):
    """优先返回加密采集仓库中的当前人脸原图，旧本地图片作为兼容回退。"""
    device_id = request.args.get('device_id')
    capture = (
        capture_repo.active_version(name, 'face', device_id)
        if device_id else capture_repo.active_any_device(name, 'face')
    )
    if capture is not None:
        return Response(capture.image_bytes, mimetype=capture.image_mime)
    img = db_manager.load_face_image(name, device_id)
    if img is not None:
        ok, buffer = cv2.imencode('.jpg', img)
        if ok:
            return Response(buffer.tobytes(), mimetype='image/jpeg')
    return "Image not found", 404

@app.route('/face_compare', methods=['GET'])
def face_compare():
    """旧人脸比对入口已并入特征比对。"""
    return redirect(url_for('features.compare_page'))


@app.route('/biometrics')
def biometrics():
    """旧「多模态识别」入口已并入特征管理。"""
    return redirect(url_for('features.features_page'))


MOBILE_DIR = os.path.join(BASE_DIR, 'mobile')


@app.route('/m')
@app.route('/m/')
@app.route('/m/<path:filename>')
def mobile_app(filename='index.html'):
    """手机端 PWA（与后台同源，免额外域名）"""
    return send_from_directory(MOBILE_DIR, filename)

@app.route('/api/face_compare', methods=['POST'])
def api_face_compare():
    """API for comparing two uploaded face images"""
    try:
        if 'image1' not in request.files or 'image2' not in request.files:
            return jsonify({'success': False, 'message': '请上传两张图片'}), 400
            
        file1 = request.files['image1']
        file2 = request.files['image2']
        
        if file1.filename == '' or file2.filename == '':
            return jsonify({'success': False, 'message': '请选择两张图片'}), 400

        # Ensure model is loaded
        if not hasattr(app, 'face_app') or app.face_app is None:
             load_face_model()
             
        if not hasattr(app, 'face_app') or app.face_app is None:
            return jsonify({'success': False, 'message': '人脸识别模型加载失败'}), 500

        def get_embedding(file):
            import numpy as np
            import cv2
            
            file.seek(0)
            img_bytes = file.read()
            nparr = np.frombuffer(img_bytes, np.uint8)
            img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
            
            if img is None:
                return None, "无效的图片文件"
                
            faces = app.face_app.get(img)
            if not faces:
                # 证件照/自拍脸占满画面时检测器会漏，补边再试
                padded = cv2.copyMakeBorder(img, 200, 200, 200, 200, cv2.BORDER_REPLICATE)
                faces = app.face_app.get(padded)
            if not faces:
                return None, "未检测到人脸"
            if len(faces) > 1:
                # 默认取最大的人脸
                faces.sort(key=lambda x: (x.bbox[2]-x.bbox[0]) * (x.bbox[3]-x.bbox[1]), reverse=True)
                
            return faces[0].embedding, None

        emb1, err1 = get_embedding(file1)
        if err1:
            return jsonify({'success': False, 'message': f'图1错误: {err1}'}), 400
            
        emb2, err2 = get_embedding(file2)
        if err2:
            return jsonify({'success': False, 'message': f'图2错误: {err2}'}), 400

        # Compute cosine similarity
        from numpy.linalg import norm
        import numpy as np
        
        # Flatten and compute
        emb1 = np.array(emb1).flatten()
        emb2 = np.array(emb2).flatten()
        
        similarity = np.dot(emb1, emb2) / (norm(emb1) * norm(emb2))
        similarity_score = float(similarity)
        
        # Default threshold in arcface is usually around 0.5 - 0.6
        threshold = 0.6
        is_match = similarity_score >= threshold
        
        return jsonify({
            'success': True,
            'similarity': round(similarity_score, 4),
            'is_match': is_match,
            'threshold': threshold
        })

    except Exception as e:
        logger.error(f"Face compare API error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/face_search', methods=['POST'])
def api_face_search():
    """人脸搜索 (1:N)：在已知人脸库（所有人脸，不去重）中匹配最相似人脸"""
    try:
        if 'image' not in request.files:
            return jsonify({'success': False, 'message': '请上传一张人脸照片'}), 400

        file = request.files['image']
        if file.filename == '':
            return jsonify({'success': False, 'message': '请选择图片'}), 400

        if not hasattr(app, 'face_app') or app.face_app is None:
            load_face_model()
        if not hasattr(app, 'face_app') or app.face_app is None:
            return jsonify({'success': False, 'message': '人脸识别模型加载失败'}), 500

        file.seek(0)
        img_bytes = file.read()
        nparr = np.frombuffer(img_bytes, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if img is None:
            return jsonify({'success': False, 'message': '无效的图片文件'}), 400

        faces = app.face_app.get(img)
        if not faces:
            return jsonify({'success': False, 'message': '未检测到人脸，请更换照片'}), 400
        if len(faces) > 1:
            # 多张人脸时默认取面积最大的一张
            faces.sort(key=lambda x: (x.bbox[2] - x.bbox[0]) * (x.bbox[3] - x.bbox[1]), reverse=True)

        query_emb = np.array(faces[0].embedding).flatten()
        query_norm = float(np.linalg.norm(query_emb))
        if query_norm == 0:
            return jsonify({'success': False, 'message': '人脸特征提取失败'}), 400

        # 遍历所有人脸记录（不去重，同名不同设备分别比较），取相似度最高的一条
        database = getattr(db_manager, 'database', {}) or {}
        best_sim = -1.0
        best_name = None
        best_face = None

        for name, face_list in database.items():
            for face in face_list:
                emb = np.array(face.get('embedding')).flatten()
                emb_norm = float(np.linalg.norm(emb))
                if emb_norm == 0:
                    continue
                sim = float(np.dot(query_emb, emb) / (query_norm * emb_norm))
                if sim > best_sim:
                    best_sim = sim
                    best_name = name
                    best_face = face

        if best_face is None:
            return jsonify({'success': False, 'message': '人脸库为空，暂无可匹配的人脸'}), 404

        device_id = best_face.get('device_id', 'admin')
        metadata = best_face.get('metadata', {}) or {}
        image_url = url_for('face_image', name=best_name, device_id=device_id)

        return jsonify({
            'success': True,
            'name': best_name,
            'device_id': device_id,
            'similarity': round(best_sim, 4),
            'groups': best_face.get('groups', 'all'),
            'list_type': best_face.get('list_type', 'white'),
            'is_admin': bool(metadata.get('is_admin', False)),
            'metadata': metadata,
            'image_url': image_url,
            'total_faces': sum(len(v) for v in database.values())
        })

    except Exception as e:
        logger.error(f"Face search API error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/sync_now', methods=['POST'])
def sync_now():
    """Trigger manual sync"""
    try:
        success = bool(db_manager.sync_data_now())
        msg = str(getattr(db_manager, '_last_sync_message', '') or '').strip()
        if success:
            return jsonify({'success': True, 'message': msg or '同步成功'})
        return jsonify({'success': False, 'message': msg or '同步失败，请检查云端 MySQL 连接'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@app.route('/records')
def records():
    """Records Query Page"""
    record_type = request.args.get('type', 'attendance')
    page = int(request.args.get('page', 1))
    
    # Filter parameters
    time_range = request.args.get('time_range', 'today')
    search_query = request.args.get('search', '')
    status_filter = request.args.get('status', '')
    device_id_filter = request.args.get('device_id', '')
    
    per_page = 20
    offset = (page - 1) * per_page
    
    # Date Filtering
    start_date = None
    end_date = None
    from datetime import datetime, timedelta
    now = datetime.now()
    today = now.date()
    
    if time_range == 'today':
        start_date = datetime.combine(today, datetime.min.time())
        end_date = now
    elif time_range == 'yesterday':
        start_date = datetime.combine(today - timedelta(days=1), datetime.min.time())
        end_date = datetime.combine(today - timedelta(days=1), datetime.max.time())
    elif time_range == 'this_week':
        start_date = datetime.combine(today - timedelta(days=today.weekday()), datetime.min.time())
        end_date = now
    elif time_range == 'this_month':
        start_date = datetime.combine(today.replace(day=1), datetime.min.time())
        end_date = now
    elif time_range == 'custom':
        start_time_str = request.args.get('start_time')
        end_time_str = request.args.get('end_time')
        
        if start_time_str:
            try:
                # datetime-local sends format: YYYY-MM-DDTHH:MM
                # but we added step=1 so it might be YYYY-MM-DDTHH:MM:SS
                start_date = datetime.strptime(start_time_str, '%Y-%m-%dT%H:%M:%S')
            except ValueError:
                try:
                    start_date = datetime.strptime(start_time_str, '%Y-%m-%dT%H:%M')
                except:
                    pass
                    
        if end_time_str:
            try:
                end_date = datetime.strptime(end_time_str, '%Y-%m-%dT%H:%M:%S')
            except ValueError:
                try:
                    end_date = datetime.strptime(end_time_str, '%Y-%m-%dT%H:%M')
                except:
                    pass
    
    start_str = start_date.strftime('%Y-%m-%d %H:%M:%S') if start_date else None
    end_str = end_date.strftime('%Y-%m-%d %H:%M:%S') if end_date else None
    
    # Pass start/end time back to template for form value
    form_start_time = start_date.strftime('%Y-%m-%dT%H:%M:%S') if start_date else ''
    form_end_time = end_date.strftime('%Y-%m-%dT%H:%M:%S') if end_date else ''
    
    data = []
    if record_type == 'attendance':
        rows = db_manager.get_attendance_records(limit=per_page, offset=offset, 
                                                    start_date=start_str, end_date=end_str, 
                                                    search=search_query, device_id=device_id_filter)
        # Convert rows to dict
        for row in rows:
            # id, user_name, timestamp, status, remarks, device_id, sync_status, sync_timestamp
            # Note: The order depends on SELECT * from sqlite.
            # Schema: id, user_name, timestamp, status, remarks, device_id, sync_status, sync_timestamp
            # Indices: 0, 1, 2, 3, 4, 5, 6, 7
            entry = {'id': row[0], 'name': row[1], 'time': row[2], 'status': row[3], 'remark': row[4]}
            if len(row) > 5:
                entry['device_id'] = row[5]
            if len(row) > 6:
                entry['sync_status'] = row[6]
            data.append(entry)
    elif record_type == 'access':
        rows = db_manager.get_access_records(limit=per_page, offset=offset, 
                                                start_date=start_str, end_date=end_str, 
                                                search=search_query, status=status_filter, device_id=device_id_filter)
        for row in rows:
            # id, user_name, timestamp, direction, status, remarks, device_id, sync_status, sync_timestamp
            # Indices: 0, 1, 2, 3, 4, 5, 6, 7, 8
            entry = {'id': row[0], 'name': row[1], 'time': row[2], 'direction': row[3], 'status': row[4], 'remark': row[5]}
            if len(row) > 6:
                entry['device_id'] = row[6]
            if len(row) > 7:
                entry['sync_status'] = row[7]
            data.append(entry)
    elif record_type == 'admin':
        rows = db_manager.get_admin_logs(limit=per_page, offset=offset, 
                                            start_date=start_str, end_date=end_str, 
                                            search=search_query, device_id=device_id_filter)
        for row in rows:
            # id, admin_name, action, target, details, sensitivity, timestamp, device_id, sync_status, sync_timestamp
            entry = {
                'id': row[0], 'admin': row[1], 'action': row[2], 'target': row[3], 
                'details': row[4], 'sensitivity': row[5], 'time': row[6]
            }
            if len(row) > 7:
                entry['device_id'] = row[7]
            if len(row) > 8:
                entry['sync_status'] = row[8]
            data.append(entry)
    elif record_type == 'system':
        # Apply filtering to system logs too
        rows = db_manager.get_system_logs(limit=per_page, offset=offset, device_id=device_id_filter)
        for row in rows:
            # id, level, message, timestamp, module, device_id, sync_status, sync_timestamp
            entry = {
                'id': row[0], 'level': row[1], 'message': row[2], 
                'time': row[3], 'module': row[4]
            }
            if len(row) > 5:
                entry['device_id'] = row[5]
                entry['sync_status'] = row[6]
            data.append(entry)
            
    return render_template('records.html', records=data, record_type=record_type, page=page,
                           time_range=time_range, search_query=search_query, status_filter=status_filter,
                           device_id_filter=device_id_filter,
                           start_time=form_start_time, end_time=form_end_time)

def _web_debug_enabled() -> bool:
    """[WebAdmin] debug=1 表示以开发模式（Flask debug）运行。"""
    try:
        raw = str(config_manager.get_section('WebAdmin').get('debug', '0') or '')
    except Exception:
        raw = '0'
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


def _web_running_mode() -> str:
    """当前进程实际跑的服务器：development（Flask debug）/ production（Waitress）。"""
    return 'development' if os.environ.get('FLASK_ENV', '').strip().lower() == 'development' else 'production'


_RESTART_LOCK = None


def _schedule_web_restart(debug: bool, delay: float = 1.5) -> None:
    """原地重启 Web 进程，让开发/生产模式切换生效（PID 不变，仍由启动器托管）。

    连续切换时只认配置文件里的最终值：执行前重新读一次 ``[WebAdmin] debug``，
    避免先排队的那次按旧值把进程拉起来。
    """
    import threading

    global _RESTART_LOCK
    if _RESTART_LOCK is None:
        _RESTART_LOCK = threading.Lock()
    if not _RESTART_LOCK.acquire(blocking=False):
        logger.info('已有重启任务在排队，本次只更新配置，由排队任务按最新配置重启')
        return

    def _run() -> None:
        time.sleep(delay)
        try:
            desired = _web_debug_enabled()
            os.environ['FLASK_ENV'] = 'development' if desired else 'production'
            if os.environ.get('CAOS_SUPERVISED') == '1':
                # 交给启动器重启：直接退出最干净，execv 会把 dev server 的监听 fd 带进新进程，
                # 新进程自己占着端口又绑不上，表现为 Address already in use。
                try:
                    marker_dir = os.path.join(BASE_DIR, 'dd')
                    os.makedirs(marker_dir, exist_ok=True)
                    with open(os.path.join(marker_dir, '.web_restart_requested'), 'w', encoding='utf-8') as fh:
                        fh.write('1')
                except Exception as exc:
                    logger.warning('写重启标记失败（不影响退出重启）: %s', exc)
                logger.warning('运行模式切换，退出由启动器重启：%s', os.environ['FLASK_ENV'])
                os._exit(0)
            if __package__:
                args = [sys.executable, '-m', 'web_admin.app']
            else:
                args = [sys.executable] + sys.argv
            logger.warning('运行模式切换，正在重启 Web 服务：%s', os.environ['FLASK_ENV'])
            os.execv(sys.executable, args)
        except Exception as exc:  # pragma: no cover - 极端环境
            logger.error('重启 Web 服务失败: %s', exc)
        finally:
            try:
                _RESTART_LOCK.release()
            except Exception:
                pass

    threading.Thread(target=_run, daemon=True).start()


@app.route('/settings/general', methods=['GET', 'POST'])
def settings_general():
    """General Settings Page"""
    user = session.get('user', 'admin')
    if request.method == 'POST':
        sync_interval = request.form.get('sync_interval')

        if sync_interval is not None:
             try:
                 interval = int(sync_interval)
                 config_manager.set_sync_interval(interval)
             except ValueError:
                 pass

        # 推理负载：帧率热生效，线程数下次启动端侧程序生效
        if 'infer_fps' in request.form or 'ort_threads' in request.form or 'idle_fps' in request.form:
            saved, errors = _save_edge_tuning(request.form)
            if saved:
                db_manager.add_admin_log(user, 'settings_update', 'inference',
                                         f"fps={request.form.get('infer_fps')} "
                                         f"threads={request.form.get('ort_threads')}", 'medium')
                flash('推理负载已保存：帧率立即生效，线程数在端侧程序下次启动时生效', 'success')
            if errors:
                flash('；'.join(errors), 'error')

        # 运行模式（开发/生产）：改了才重启，重启期间页面短暂中断
        if request.form.get('mode_form'):
            desired = '1' if request.form.get('debug_mode') else '0'
            current = '1' if _web_debug_enabled() else '0'
            config_manager.set_section('WebAdmin', {'debug': desired})
            if desired != current:
                db_manager.add_admin_log(user, 'settings_update', 'web_mode',
                                         f"debug={desired}", 'high')
                flash('运行模式已切换为「%s」，Web 服务正在重启（约 3–8 秒），稍后刷新页面即可'
                      % ('开发模式' if desired == '1' else '生产模式'), 'warning')
                _schedule_web_restart(desired == '1')

        if sync_interval is not None:
            db_manager.add_admin_log(user, 'settings_update', 'general', f'Sync: {sync_interval}', 'medium')
            flash('General settings updated successfully', 'success')
        return redirect(url_for('settings_general'))
    
    sync_interval = config_manager.get_sync_interval()
    return render_template('settings/general.html', 
                           sync_interval=sync_interval,
                           web_debug=_web_debug_enabled(),
                           web_running_mode=_web_running_mode(),
                           **_edge_tuning_context())


def _edge_tuning_context() -> dict:
    """推理负载卡片的上下文：硬件规格 + 当前端侧配置。"""
    from inference_tuning import thread_limits, resolve_ort_threads
    cores, max_threads, recommended = thread_limits()
    ctx = {
        'cores': cores,
        'max_threads': max_threads,
        'recommended_threads': recommended,
        'effective_threads': resolve_ort_threads(),
        'infer_fps': 0,
        'idle_fps': 1,
        'ort_threads': 0,
        'edge_config': '',
        'has_edge': False,
    }
    try:
        from sideUI.kiosk.data import KioskConfig
        cfg = KioskConfig()
        ctx['has_edge'] = True
        ctx['edge_config'] = str(cfg.path)
        ctx['infer_fps'] = int(float(cfg.get('Kiosk', 'infer_fps', '0') or 0))
        ctx['idle_fps'] = int(float(cfg.get('Kiosk', 'idle_fps', '1') or 0))
        ctx['ort_threads'] = int(float(cfg.get('Kiosk', 'ort_threads', '0') or 0))
    except Exception as exc:
        logger.warning(f"读取端侧推理配置失败: {exc}")
    return ctx


def _save_edge_tuning(form) -> tuple[bool, list]:
    """把推理帧率/线程数写回端侧配置（edge.ini 的 [Kiosk]）。"""
    from inference_tuning import thread_limits
    _, max_threads, _ = thread_limits()
    errors, saved = [], False
    try:
        from sideUI.kiosk.data import KioskConfig
        cfg = KioskConfig()
    except Exception as exc:
        return False, [f'当前部署没有可写的端侧配置：{exc}']

    raw_fps = (form.get('infer_fps') or '').strip()
    if raw_fps != '':
        try:
            fps = int(float(raw_fps))
        except ValueError:
            errors.append(f'识别帧率不合法：{raw_fps}')
        else:
            if fps < 0 or (0 < fps < 1):
                errors.append('识别帧率需要是 0（每帧）或 ≥1')
            else:
                cfg.set('Kiosk', 'infer_fps', str(fps))
                saved = True

    raw_idle = (form.get('idle_fps') or '').strip()
    if raw_idle != '':
        try:
            idle = int(float(raw_idle))
        except ValueError:
            errors.append(f'无人时帧率不合法：{raw_idle}')
        else:
            if idle < 0 or (0 < idle < 1):
                errors.append('无人时帧率需要是 0（不降频）或 ≥1')
            else:
                cfg.set('Kiosk', 'idle_fps', str(idle))
                saved = True

    raw_threads = (form.get('ort_threads') or '').strip()
    if raw_threads != '':
        try:
            threads = int(float(raw_threads))
        except ValueError:
            errors.append(f'推理线程数不合法：{raw_threads}')
        else:
            if threads != 0 and not (1 <= threads <= max_threads):
                errors.append(f'推理线程数需在 1–{max_threads} 之间（0 表示自动）')
            else:
                cfg.set('Kiosk', 'ort_threads', str(threads))
                saved = True
    return saved, errors

@app.route('/api/onboarding/dismiss', methods=['POST'])
def api_onboarding_dismiss():
    """标记首次登录引导已确认（写 [General] OnboardingSeen），跨浏览器/跨访问地址都只弹一次。"""
    try:
        config_manager.set_onboarding_seen(True)
    except Exception as exc:
        logger.error(f"保存引导标记失败: {exc}")
        return jsonify({'ok': False, 'error': str(exc)}), 500
    return jsonify({'ok': True})


@app.route('/settings/enums', methods=['GET', 'POST'])
def settings_enums():
    """Enum Settings Page"""
    user = session.get('user', 'admin')
    if request.method == 'POST':
        key = request.form.get('key')
        values = request.form.get('values')
        
        if key and values:
            # Simple validation
            val_list = [v.strip() for v in values.split(',')]
            config_manager.update_enum(key, val_list)
            db_manager.add_admin_log(user, 'settings_update', 'enums', f'Updated {key}: {values}', 'medium')
            flash(f'Updated enum: {key}', 'success')
        return redirect(url_for('settings_enums'))

    enums = config_manager.get_enums()
    return render_template('settings/enums.html', enums=enums)

@app.route('/settings/business_templates', methods=['GET', 'POST'])
def settings_business_templates():
    """业务模板设置：内置模板只读，考勤/门禁各可保存一套自定义模板。"""
    from web_admin.features_api import (
        BUSINESS_GROUP_BASE, BUSINESS_OPTION_TYPES,
        business_template_defs, business_template_meta,
        delete_custom_business_template, load_custom_business_templates,
        save_custom_business_template,
    )

    user = session.get('user', 'admin')
    if request.method == 'POST':
        action = (request.form.get('action') or 'save').strip().lower()
        group = (request.form.get('group') or '').strip().lower()
        if group not in BUSINESS_GROUP_BASE:
            flash('业务分组不正确', 'error')
            return redirect(url_for('settings_business_templates'))
        try:
            if action == 'delete':
                delete_custom_business_template(group)
                db_manager.add_admin_log(user, 'settings_update', 'business_templates',
                                         f'Deleted custom template: {group}', 'medium')
                flash('自定义模板已删除，将使用默认模板', 'success')
            else:
                raw_fields = request.form.get('fields_json') or '[]'
                fields = json.loads(raw_fields)
                label = request.form.get('label') or ''
                saved = save_custom_business_template(group, label, fields)
                db_manager.add_admin_log(user, 'settings_update', 'business_templates',
                                         f'Saved custom template: {group} ({len(saved["fields"])} fields)',
                                         'medium')
                flash('自定义模板已保存；添加特征时可在该分组下选择使用', 'success')
        except Exception as exc:
            flash(f'保存失败：{exc}', 'error')
        return redirect(url_for('settings_business_templates'))

    metas = business_template_meta()
    templates = []
    for key, fields in business_template_defs().items():
        meta = metas.get(key, {})
        templates.append({
            'key': key,
            'label': meta.get('label') or key,
            'group': meta.get('group') or '',
            'group_label': meta.get('group_label') or '',
            'builtin': bool(meta.get('builtin')),
            'fields': fields,
        })
    return render_template('settings/business_templates.html',
                           templates=templates,
                           custom=load_custom_business_templates(),
                           option_types=sorted(BUSINESS_OPTION_TYPES))


@app.route('/settings/conflicts')
def settings_conflicts():
    """云边冲突工作台：并排对比本地/云端版本并逐条裁决。"""
    if 'user' not in session:
        return redirect(url_for('login'))
    return render_template('settings/conflicts.html')


@app.route('/settings/database', methods=['GET', 'POST'])
def settings_database():
    """云端数据库设置：默认 SQLite；选择 MySQL 时先测试连接，成功才保存。"""
    user = session.get('user', 'admin')
    if request.method == 'POST':
        backend = (request.form.get('db_backend') or 'sqlite').strip().lower()
        if backend not in ('sqlite', 'mysql'):
            flash('数据库后端只能是 SQLite 或 MySQL', 'error')
            return redirect(url_for('settings_database'))
        if backend == 'sqlite':
            config_manager.set_database_backend('sqlite')
            db_manager.add_admin_log(user, 'settings_update', 'database', 'Backend: sqlite', 'high')
            flash('已切换到 SQLite；后台重载后生效，不再尝试连接 MySQL', 'success')
            return redirect(url_for('settings_database'))

        host = (request.form.get('db_host') or '').strip()
        port = request.form.get('db_port') or '3306'
        user_db = (request.form.get('db_user') or '').strip()
        password = request.form.get('db_password') or ''
        database = (request.form.get('db_name') or '').strip()
        if not host or not user_db or not database:
            flash('MySQL 的主机、用户名、数据库名不能为空', 'error')
            return redirect(url_for('settings_database'))

        try:
            port = int(port)
        except (TypeError, ValueError):
            flash('MySQL 端口必须是整数', 'error')
            return redirect(url_for('settings_database'))

        action = (request.form.get('action') or 'save').strip().lower()
        ok, message = config_manager.test_mysql_connection(
            host, user_db, password, database, port)
        if not ok:
            flash(f'MySQL 连接失败，未保存：{message}', 'error')
            return redirect(url_for('settings_database'))
        if action == 'test':
            flash('MySQL 连接成功（尚未保存）', 'success')
            return redirect(url_for('settings_database'))

        config_manager.set_mysql_config(host, user_db, password, database, port)
        config_manager.set_database_backend('mysql')
        db_manager.add_admin_log(user, 'settings_update', 'database',
                                 f'Backend: mysql {host}:{port}/{database}', 'high')
        flash('MySQL 连接成功并已保存；后台重载后切换到 MySQL', 'success')
        return redirect(url_for('settings_database'))

    mysql_config = config_manager.get_mysql_config()
    backend = config_manager.get_database_backend()
    return render_template('settings/database.html', mysql_config=mysql_config,
                           database_backend=backend)

@app.route('/settings/storage', methods=['GET', 'POST'])
def settings_storage():
    """对象存储（Cloudflare R2）配置页"""
    user = session.get('user', 'admin')
    if request.method == 'POST':
        endpoint = request.form.get('s3_endpoint', '').strip()
        access_key = request.form.get('s3_access_key', '').strip()
        secret_key = request.form.get('s3_secret_key', '').strip()
        bucket = request.form.get('s3_bucket', '').strip()
        region = request.form.get('s3_region', '').strip() or 'auto'

        if not endpoint or not access_key or not secret_key or not bucket:
            flash('请完整填写 R2 的 Endpoint、Access Key、Secret Key 与 Bucket', 'error')
            return redirect(url_for('settings_storage'))

        config_manager.set_s3_config(endpoint, access_key, secret_key, bucket, region)
        db_manager.add_admin_log(user, 'settings_update', 'storage', f'Updated R2 config: {bucket}', 'high')
        flash('对象存储配置已保存，重启云端服务后生效', 'success')
        return redirect(url_for('settings_storage'))

    s3_config = config_manager.get_s3_config()
    return render_template('settings/storage.html', s3_config=s3_config)

@app.route('/settings/security', methods=['GET', 'POST'])
def settings_security():
    """Security Settings Page - Change Token / Session Timeout"""
    user = session.get('user', 'admin')
    if request.method == 'POST':
        action = request.form.get('action', 'change_password')

        if action == 'session_timeout':
            try:
                minutes = int(request.form.get('session_timeout', '10'))
                if minutes < 1:
                    raise ValueError
                config_manager.set_session_timeout(minutes)
                db_manager.add_admin_log(user, 'settings_update', 'security', f'Session timeout: {minutes}min', 'medium')
                flash('登录会话超时已更新', 'success')
            except (ValueError, TypeError):
                flash('超时时间必须为正整数（分钟）', 'error')
            return redirect(url_for('settings_security'))

        new_token = request.form.get('new_token')
        confirm_token = request.form.get('confirm_token')
        current_token = request.form.get('current_token')

        if not new_token or not confirm_token:
            flash('请输入新密码', 'error')
            return redirect(url_for('settings_security'))

        if new_token != confirm_token:
            flash('两次输入的密码不一致', 'error')
            return redirect(url_for('settings_security'))

        if len(new_token) < 8:
            flash('新密码至少 8 位，建议 16 位以上随机字符串', 'error')
            return redirect(url_for('settings_security'))

        # 必须校验当前密码：会话被劫持时不能凭一个已验证的 cookie 直接换掉口令，
        # 否则攻击者改密即可把真正的管理员踢出去，日志里还只是一条正常的设置变更。
        if not current_token or not verify_password(
                current_token, app.config.get('ADMIN_TOKEN'), app.config.get('ADMIN_SALT')):
            db_manager.add_admin_log(user, 'settings_update', 'security',
                                     'Password change rejected: wrong current password', 'high')
            flash('当前密码不正确，未做任何修改', 'error')
            return redirect(url_for('settings_security'))

        # Update config
        config = config_manager.get_web_admin_config()

        # 统一写 PBKDF2：旧版这里是 MD5(password+salt)，虽然校验仍兼容，但没有理由继续降级
        salt = config.get('salt') or secrets.token_hex(4)
        hashed_token = hash_password_pbkdf2(new_token)

        config_manager.set_web_admin_config(
            host=config['host'],
            port=config['port'],
            token=hashed_token,
            salt=salt
        )

        # 同步写入凭据库并清除显式清空标记、推进会话代次（与特征管理页的密码设置保持同一数据源，云端修改后同步到边缘）
        new_ep = None
        try:
            new_ep = admin_security.set_password_hash(BASE_DIR, 'admin', hashed_token, bump=True)
            from web_admin import feature_ops as _fops_ss
            _fctx_ss = _fops_ss.FeatureContext(BASE_DIR, config_manager, defer_store=True, ip=request.remote_addr or '')
            _fops_ss.record_items_safe(_fctx_ss, [_fops_ss.make_item('pass:admin', 'password', 'set', 'admin', {
                'hash': hashed_token, 'epoch': int(new_ep or 0)})])
        except Exception as _ss_exc:
            logger.warning('同步内置 admin 凭据库密码失败: %s', _ss_exc)

        # Update runtime config
        app.config['ADMIN_TOKEN'] = hashed_token
        app.config['ADMIN_SALT'] = salt
        if new_ep is not None:
            session['auth_epoch'] = int(new_ep)
        session['last_active'] = time.time()

        db_manager.add_admin_log(user, 'settings_update', 'security',
                                 'Password changed (pbkdf2, current password verified)', 'high')
        flash('管理员密码已修改', 'success')
        return redirect(url_for('settings_security'))
        
    edge_local = False
    try:
        edge_local = 'edge' in (config_manager.get_services() or [])
    except Exception:
        edge_local = False
    return render_template('settings/security.html',
                           session_timeout=config_manager.get_session_timeout(),
                           edge_local=edge_local)

@app.route('/settings/notify', methods=['GET', 'POST'])
def settings_notify():
    """通知设置页：渠道配置 + 订阅规则（通知注册中心）"""
    import json as _json
    user = session.get('user', 'admin')
    center = get_notify_center()
    if not center:
        flash('通知中心未初始化', 'error')
        return redirect(url_for('index'))

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add_channel':
            name = (request.form.get('channel') or '').strip()
            if name and name in center._items:
                center.enable(name)
                db_manager.add_admin_log(user, 'settings_update', 'notify', f'add channel {name}', 'normal')
                flash(f'已添加渠道 {name}，填好凭据后保存', 'success')
            else:
                flash('渠道不存在', 'error')
        elif action == 'remove_channel' or str(action or '').startswith('remove_channel:'):
            # 带冒号时直接从按钮值取渠道名，避免多个渠道共用一个隐藏字段串号
            name = str(action).split(':', 1)[1].strip() if ':' in str(action) else (request.form.get('channel') or '').strip()
            if name and name in center._items:
                center.disable(name)
                db_manager.add_admin_log(user, 'settings_update', 'notify', f'remove channel {name}', 'normal')
                flash(f'已移除渠道 {name}', 'success')
            else:
                flash('渠道不存在', 'error')
        elif action == 'save_channel':
            # 只处理已启用的渠道：没添加的渠道不渲染、不校验，也不覆盖它的配置
            errors = []
            for ch in center.list_channels():
                if not ch.get('enabled'):
                    continue
                values = {}
                for f in ch['config_fields']:
                    field_key = f"{ch['name']}_{f['name']}"
                    if f.get('type') == 'checkbox':
                        values[f['name']] = 'true' if request.form.get(field_key) else 'false'
                    else:
                        values[f['name']] = (request.form.get(field_key) or '').strip()
                channel_obj = center._items[ch['name']].entry
                missing = channel_obj.validate(values)
                if missing:
                    errors.append(f"{ch['display_name']}：缺少 {'、'.join(missing)}")
                    continue
                config_manager.set_section(ch['config_section'], values)
            db_manager.add_admin_log(user, 'settings_update', 'notify', 'Updated notify channels', 'high')
            if errors:
                flash('部分渠道未保存 —— ' + '；'.join(errors), 'error')
            else:
                flash('通知渠道配置已保存', 'success')
        elif action == 'save_rule':
            event_type = request.form.get('event_type', '').strip()
            channels = request.form.getlist('channels')
            enabled = request.form.get('enabled') == 'on'
            if not event_type:
                flash('请输入事件类型', 'error')
            elif db_manager.save_notify_rule(event_type, channels, enabled):
                db_manager.add_admin_log(user, 'settings_update', 'notify_rule', f'{event_type}: {channels}', 'normal')
                flash('订阅规则已保存', 'success')
            else:
                flash('订阅规则保存失败', 'error')
        elif action == 'delete_rule':
            rule_id = request.form.get('rule_id', type=int)
            if rule_id and db_manager.delete_notify_rule(rule_id):
                db_manager.add_admin_log(user, 'settings_update', 'notify_rule', f'deleted id={rule_id}', 'normal')
                flash('订阅规则已删除', 'success')
            else:
                flash('删除失败', 'error')
        return redirect(url_for('settings_notify'))

    channels = center.list_channels()
    rules = db_manager.get_notify_rules()
    for r in rules:
        try:
            r['channels_list'] = _json.loads(r.get('channels') or '[]')
        except Exception:
            r['channels_list'] = []
    event_types = ['agent_report', 'mind_alert']
    return render_template('settings/notify.html', channels=channels, rules=rules, event_types=event_types)

@app.route('/settings/registry')
@app.route('/settings/registry/<registry_name>')
def settings_registry(registry_name=None):
    """注册中心已下线：它只展示内部注册器，对现场没有可操作价值。"""
    flash('注册中心已下线，相关配置在「系统设置」和「设备管理」中维护', 'info')
    return redirect(url_for('settings_general'))


@app.route('/api/registry')
def api_registry_list():
    """兼容旧接口：不再暴露内部注册器清单。"""
    return jsonify({'status': 'gone', 'message': '注册中心已下线'}), 410


@app.route('/about-assets/<path:filename>')
def about_asset(filename):
    """只暴露 README 用到的截图/架构图，避免把整个仓库当静态目录。"""
    normalized = filename.replace('\\', '/')
    allowed = (normalized == 'docs/architecture-diagram.svg'
               or normalized.startswith('docs/screenshots/'))
    if not allowed or '..' in normalized.split('/'):
        return '', 404
    return send_from_directory(BASE_DIR, normalized)


_ABOUT_LOCAL_BADGES = {
    # 键: (左标, 右文, 右底色, 右字色)；CI 不伪造实时 passing 状态，统一用中性标识
    'ci': ('CI', 'GitHub Actions', '#2563eb', '#ffffff'),
    'python': ('Python', '3.10+', '#3776ab', '#ffffff'),
    'flask': ('Flask', '3.x', '#111827', '#ffffff'),
    'pyside6': ('PySide6', '6.6+', '#41cd52', '#0f172a'),
    'docker': ('Docker', 'Compose', '#2496ed', '#ffffff'),
    'license': ('License', 'Apache 2.0', '#2563eb', '#ffffff'),
}

_BADGE_URL_RULES = (
    ('badge.svg', 'ci'),
    ('actions/workflows', 'ci'),
    ('python-', 'python'),
    ('flask-', 'flask'),
    ('pyside6-', 'pyside6'),
    ('docker-', 'docker'),
    ('license-', 'license'),
)


def _local_about_badge_svg(badge_key: str) -> str:
    """生成扁平风格本地 SVG 徽章；只使用内置常量文本，无外部请求。"""
    import html as _html
    label, value, color, fg = _ABOUT_LOCAL_BADGES.get(
        badge_key, ('Docs', 'local', '#475569', '#ffffff')
    )
    label_w = max(34, int(len(label) * 7.2 + 14))
    value_w = max(40, int(len(value) * 6.8 + 16))
    total_w = label_w + value_w
    x1 = label_w + value_w / 2
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_w}" height="22" '
        f'viewBox="0 0 {total_w} 22" role="img" aria-label="{_html.escape(label)}: {_html.escape(value)}">'
        f'<title>{_html.escape(label)}: {_html.escape(value)}</title>'
        f'<rect width="{total_w}" height="22" rx="3" fill="#334155"/>'
        f'<path d="M{label_w} 0h{value_w - 3}a3 3 0 0 1 3 3v16a3 3 0 0 1-3 3H{label_w}z" fill="{color}"/>'
        f'<g font-family="Verdana,DejaVu Sans,sans-serif" font-size="11" fill="#ffffff">'
        f'<text x="{label_w / 2:.1f}" y="15" text-anchor="middle" textLength="{label_w - 12}">{_html.escape(label)}</text>'
        f'<text x="{x1:.1f}" y="15" text-anchor="middle" textLength="{value_w - 12}" fill="{fg}">{_html.escape(value)}</text>'
        f'</g></svg>'
    )


@app.route('/about-badges/<badge_key>.svg')
def about_badge_svg(badge_key: str):
    """关于页徽章的本地静态 SVG（替代外网 shields.io / GitHub badge，离线秒开不外泄）。"""
    import re as _re
    if not _re.fullmatch(r'[a-z0-9_-]{1,24}', badge_key or ''):
        return '', 404
    resp = Response(_local_about_badge_svg(badge_key), mimetype='image/svg+xml')
    resp.headers['Cache-Control'] = 'public, max-age=86400'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Content-Security-Policy'] = "default-src 'none'"
    return resp


def _rewrite_about_content_urls(content: str) -> str:
    """把 README 预览中的所有图片统一收敛到本地资源，外链改为新标签页打开。

    设计意图与页面原有的 logo/about-assets 本地化一致：内网/离线设备打开关于页时
    不去请求 github.com 或 img.shields.io（外网不可达会让 window.onload 永久挂起），
    同时避免向外部站点暴露内网访问者来源 IP。
    """
    import re as _re

    def _img_sub(m):
        pre, src, post = m.group(1), m.group(2), m.group(3)
        new_src = src
        low = (src or '').strip().lower()
        if low.startswith(('http://', 'https://')):
            s_low = src.lower()
            is_badge = ('badge.svg' in s_low) or ('img.shields.io' in s_low)
            mapped = None
            if is_badge:
                for marker, key in _BADGE_URL_RULES:
                    if marker in s_low:
                        mapped = key
                        break
            if mapped:
                new_src = f'/about-badges/{mapped}.svg'
            elif is_badge:
                new_src = '/about-badges/generic.svg'
            else:
                # 非徽章外部图片同样不访问外网，退化为透明像素避免挂起页面 onload
                new_src = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAkQBADs='
        elif low in ('logo.png', './logo.png'):
            new_src = '/static/logo.png'
        else:
            m_doc = _re.match(r"^(?:\.\./)?(docs/(?:screenshots|architecture-diagram)[^\"'<>]*)$", src or '')
            if m_doc:
                new_src = '/about-assets/' + m_doc.group(1)
        return f'<img{pre}src="{new_src}"{post}>'

    content = _re.sub(r'<img\b([^>]*?)src="([^"]+)"([^>]*?)>', _img_sub, content)

    def _a_sub(m):
        tag = m.group(0)
        if 'target=' in tag:
            return tag
        return tag[:-1] + ' target="_blank" rel="noopener noreferrer">'

    return _re.sub(r'<a\b[^>]*href="https?://[^"]+"[^>]*>', _a_sub, content)


@app.route('/settings/about')
def settings_about():
    """About Page - Renders README.md"""
    import markdown
    import re
    from markdown.extensions.md_in_html import MarkdownInHtmlExtension
    from markdown.extensions.attr_list import AttrListExtension

    readme_path = os.path.join(BASE_DIR, 'README.md')
    content = ""

    if os.path.exists(readme_path):
        with open(readme_path, 'r', encoding='utf-8') as f:
            text = f.read()
        # README 顶部是 <div align="center">，不声明 markdown="1" 时
        # Python-Markdown 会把里面的标题、徽章原样当文本输出，页面就会出现
        # “# Caos BioGuard **...**” 这类原始 Markdown。
        text = re.sub(r'<div\s+align="center"\s*>',
                      '<div align="center" markdown="1">', text, count=1)
        # 本地图片走 about-assets；logo 直接复用 web_admin 的静态资源。
        text = text.replace('src="logo.png"', 'src="/static/logo.png"')
        text = re.sub(r'src="(docs/(?:screenshots|architecture-diagram)[^"]*)"',
                      r'src="/about-assets/\1"', text)
        md = markdown.Markdown(extensions=[
            'fenced_code',
            'tables',
            'toc',
            MarkdownInHtmlExtension(),
            AttrListExtension()
        ])
        content = md.convert(text)
        content = _rewrite_about_content_urls(content)
    else:
        content = "<p class='text-danger'>README.md not found.</p>"

    return render_template('settings/about.html', content=content)

# Legacy route redirect
@app.route('/settings')
def settings():
    return redirect(url_for('settings_general'))

@app.route('/api/sync_config')
@require_bearer('sync')
def sync_config():
    """API to sync configuration to clients（按设备归属保护配置读写与 MySQL 凭据）"""
    from web_admin.device_guard import check_sync_operation
    try:
        device_id = request.args.get('device_id')
        client_mode = request.args.get('client_mode')
        client_start_mode = request.args.get('client_start_mode')
        client_updated_at = request.args.get('client_updated_at')
        dev_info: dict = {}

        # Global config
        mode = config_manager.get_mode()
        start_mode = config_manager.get_start_mode()
        mysql_config = {}

        if device_id:
            ok_dev, http_st, dev_msg, dev_info = check_sync_operation(
                request, purpose='config', device_id_param=device_id)
            if not ok_dev:
                return jsonify({'success': False, 'message': dev_msg, 'error': dev_msg}), http_st
            device_id = str(dev_info.get('effective_device_id') or device_id)
            if not dev_info.get('legacy'):
                mysql_config = config_manager.get_mysql_config()
            device_details = db_manager.get_device_details(device_id)
            if device_details:
                server_mode = device_details.get('business_mode')
                server_start_mode = device_details.get('startup_mode')
                server_updated_at = device_details.get('config_updated_at')
                
                # If both are valid, resolve conflict
                if client_updated_at and server_updated_at:
                    try:
                        client_time = float(client_updated_at)
                        server_time = float(server_updated_at)
                        
                        if client_time > server_time:
                            # Client is newer, update server
                            db_manager.update_device_config(device_id, client_mode, client_start_mode, client_time)
                            mode = client_mode
                            start_mode = client_start_mode
                        else:
                            # Server is newer, send server config
                            if server_mode and server_mode != 'None':
                                mode = server_mode
                            if server_start_mode and server_start_mode != 'None':
                                start_mode = server_start_mode
                    except ValueError:
                        pass
                else:
                    # If client doesn't have updated_at or server doesn't, we prefer server if set
                    if server_mode and server_mode != 'None':
                        mode = server_mode
                    if server_start_mode and server_start_mode != 'None':
                        start_mode = server_start_mode
        
        return jsonify({
            'success': True,
            'mode': mode,
            'start_mode': start_mode,
            'mysql': mysql_config
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/face/sync/push', methods=['POST'])
@require_bearer('sync')
def api_face_sync_push():
    """
    Proxy API to receive face data from client and update server DB.
    This mimics the FastAPI structure to keep clients happy without changing their URL logic.
    """
    try:
        # Extract data
        name = request.form.get('name')
        groups = request.form.get('groups', 'all')
        list_type = request.form.get('list_type', 'white')
        metadata_str = request.form.get('metadata', '{}')
        device_id = request.form.get('device_id')
        device_uid = (request.form.get('uid') or '').strip()
        
        if not name:
            logger.error('Missing name')
            return jsonify({'message': 'Missing name'}), 400
        from web_admin.device_guard import check_sync_operation
        ok_dev, http_st, dev_msg, dev_info = check_sync_operation(
            request, purpose='push_face', device_id_param=device_id)
        if not ok_dev:
            return jsonify({'message': dev_msg}), http_st
        if dev_info.get('effective_device_id'):
            device_id = str(dev_info['effective_device_id'])
            
        import json
        try:
            metadata = json.loads(metadata_str)
        except:
            metadata = {}
            
        file = request.files.get('file')
        full_image_file = request.files.get('full_image')
        
        embedding_b64 = request.form.get('embedding')
        embedding = None
        if embedding_b64:
            import base64
            try:
                raw = base64.b64decode(embedding_b64, validate=True)
                embedding = np.frombuffer(raw, dtype=np.float32)
                if embedding.size == 0 or embedding.ndim != 1 or not np.isfinite(embedding).all():
                    raise ValueError('invalid embedding')
            except Exception as e:
                logger.error(f"Failed to decode embedding: {e}")
                return jsonify({'message': 'embedding must be base64 encoded float32 vector'}), 400

        if file:
            # Read image for face detection
            import cv2
            
            # Reset pointer
            file.seek(0)
            img_bytes = file.read()
            nparr = np.frombuffer(img_bytes, np.uint8)
            img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
            
            if img is None:
                 logger.error('Invalid image')
                 return jsonify({'message': 'Invalid image'}), 400
            
            if embedding is None:
                # Use app.face_app
                if not hasattr(app, 'face_app') or app.face_app is None:
                     load_face_model()
                     
                # Detect face on crop
                faces = app.face_app.get(img)
                
                if not faces:
                    # Try detection on full image if provided
                    if full_image_file:
                        try:
                            full_image_file.seek(0)
                            full_bytes = full_image_file.read()
                            full_nparr = np.frombuffer(full_bytes, np.uint8)
                            full_img = cv2.imdecode(full_nparr, cv2.IMREAD_COLOR)
                            
                            if full_img is not None:
                                faces_full = app.face_app.get(full_img)
                                if faces_full:
                                    faces_full.sort(key=lambda x: (x.bbox[2]-x.bbox[0]) * (x.bbox[3]-x.bbox[1]), reverse=True)
                                    embedding = faces_full[0].embedding
                                    logger.info(f"Face detected in full image for {name}")
                                    
                                    # Save full image as requested
                                    full_dir = os.path.join(FACE_IMAGES_DIR, "full")
                                    if not os.path.exists(full_dir):
                                        os.makedirs(full_dir)
                                    safe_name = hashlib.md5(name.encode()).hexdigest()
                                    cv2.imwrite(os.path.join(full_dir, f"{safe_name}.jpg"), full_img)
                        except Exception as e:
                            logger.error(f"Failed to process full image: {e}")

                    if embedding is None:
                        logger.error('No face detected')
                        return jsonify({'message': 'No face detected'}), 400
                
                else:
                    # Sort by size
                    faces.sort(key=lambda x: (x.bbox[2]-x.bbox[0]) * (x.bbox[3]-x.bbox[1]), reverse=True)
                    embedding = faces[0].embedding
            
            # Add face to DB (SyncDatabaseManager)
            # db_manager is already initialized in app.py
            
            # Handle device_id merging logic
            existing_faces = db_manager.database.get(name, [])
            if not isinstance(existing_faces, list):
                existing_faces = [existing_faces]
                
            db_manager.add_face(name, embedding, face_image=img, groups=groups, list_type=list_type, metadata=metadata, device_id=device_id, proxy=False)
            
            return jsonify({'message': f'User {name} synced successfully'})
        else:
            if embedding is None:
                logger.error('Missing file')
                return jsonify({'message': 'Missing file'}), 400
            # 端侧只上报特征（人脸已在边缘端采集）时直接入库，不再要求图片
            db_manager.add_face(name, embedding, face_image=None, groups=groups,
                                list_type=list_type, metadata=metadata, device_id=device_id,
                                proxy=False)
            return jsonify({'message': f'User {name} synced successfully (embedding only)'})
            
    except Exception as e:
        logger.error(f"Sync Push Error: {e}")
        return jsonify({'message': str(e)}), 500

@app.route('/api/face/<name>', methods=['DELETE'])
@require_bearer('sync')
def api_face_delete(name):
    """
    接收边缘端人脸删除同步到服务端 DB。
    安全：要求设备私钥签名 + 绑定 device_id；proxy=False 本地落库，绝不向外部云端转发删除（防自代理死锁）。
    """
    from web_admin.device_guard import check_sync_operation
    try:
        device_id = request.args.get('device_id')
        ok_dev, http_st, dev_msg, dev_info = check_sync_operation(
            request, purpose='delete_face', device_id_param=device_id)
        if not ok_dev:
            return jsonify({'message': dev_msg}), http_st
        if dev_info.get('effective_device_id'):
            device_id = str(dev_info['effective_device_id'])
        if not device_id:
            return jsonify({'message': 'device_id 不能为空'}), 400

        # 同步删生物权威库 bio_templates 对应来源行 + faces 镜像，避免「删了 faces 现场照样识别」
        # 调用方为已验签的同步节点而非本人自删，故不套自删防锁保护；删除幂等可重试。
        from web_admin import feature_sync as _fsync

        store = _legacy_face_ops_ctx().store
        _fsync.ensure_sync_schema(store)
        outbox_items = []
        removed_templates = 0
        with store._lock:
            with store._conn() as conn:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    rows = conn.execute(
                        'SELECT id, device_id, backend FROM bio_templates WHERE subject=? AND modality=? AND device_id=?',
                        (name, 'face', device_id)).fetchall()
                    for r in rows:
                        r_dev, r_be = str(r['device_id']), str(r['backend'] or 'model')
                        conn.execute('DELETE FROM bio_templates WHERE id=?', (int(r['id']),))
                        outbox_items.append(_fsync.make_item(
                            f'tmpl:{name}|face|{r_dev}|{r_be}', 'template', 'delete', name, {
                                'subject': name, 'modality': 'face', 'device_id': r_dev, 'backend': r_be}))
                        removed_templates += 1
                    outbox_items.append(_fsync.make_item(
                        f'face:{name}|{device_id}', 'face', 'delete', name, {
                            'name': name, 'device_id': device_id}))
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

        try:
            deleted = db_manager.delete_face(name, device_id, proxy=False)
        except TypeError:
            deleted = db_manager.delete_face(name, device_id)
        if not deleted and getattr(db_manager, 'database', None) and name in db_manager.database:
            # 内存字典兜底清理（与 _apply_face_in_conn_mirror 一致）
            db_manager.database[name] = [f for f in db_manager.database[name]
                                         if str(f.get('device_id') or 'admin') != device_id]
            if not db_manager.database[name]:
                db_manager.database.pop(name, None)

        if outbox_items:
            try:
                _fsync.record_items(store, outbox_items)
            except Exception as _oe:
                logger.warning('记录删除同步 outbox 失败: %s', _oe)
        if deleted or removed_templates:
            db_manager.add_admin_log('sync', 'delete_face', name,
                                     f'Sync delete face on {device_id} (mirror={deleted}, templates={removed_templates})', 'high')
            return jsonify({'message': f'User {name} deleted successfully'})
        return jsonify({'message': 'User not found on this device'}), 404
    except Exception as e:
        logger.error(f"Sync Delete Error: {e}")
        return jsonify({'message': str(e)}), 500

@app.route('/api/face/sync/all', methods=['GET'])
@require_bearer('sync')
def api_face_sync_all():
    """
    API to provide faces to clients (Pull).
    支持 device_id 精准下发：传入 device_id 时，仅返回属于该设备的人脸（含 'admin' 全局人脸）。
    """
    from web_admin.device_guard import check_sync_operation
    try:
        request_device_id = request.args.get('device_id')
        ok_dev, http_st, dev_msg, dev_info = check_sync_operation(
            request, purpose='pull_all', device_id_param=request_device_id)
        if not ok_dev:
            return jsonify({'message': dev_msg}), http_st
        request_device_id = str(dev_info.get('effective_device_id') or '').strip()
        users = []

        def _face_for_device(face_device_id, metadata=None):
            """判断某条人脸是否属于请求设备（支持 device_scope global/devices、逗号分隔多设备与 'admin' 全局镜像）"""
            from managers import _face_row_belongs_to_device
            if not request_device_id:
                return False
            if isinstance(metadata, dict) and metadata.get('device_scope'):
                return _face_row_belongs_to_device(face_device_id, metadata, request_device_id)
            if face_device_id == 'admin':
                return True
            device_ids = [d.strip() for d in str(face_device_id).split(',')]
            return request_device_id in device_ids
        
        # db_manager.database is a dict mapping name to a list of face dicts
        for name, face_list in db_manager.database.items():
            if not isinstance(face_list, list):
                # Handle legacy data structure if any
                face_list = [face_list]
                
            for face_data in face_list:
                metadata = face_data.get('metadata', {})
                groups = face_data.get('groups', 'all')
                list_type = face_data.get('list_type', 'white')
                embedding = face_data.get('embedding')
                face_device_id = face_data.get('device_id', 'admin')
                
                if embedding is None:
                    continue

                # 云端多设备模式：按 device_id 精准下发，避免人脸库被统一
                if not _face_for_device(face_device_id, metadata):
                    continue
                    
                # Convert embedding to list for JSON serialization
                if isinstance(embedding, np.ndarray):
                    embedding_list = embedding.tolist()
                else:
                    embedding_list = list(embedding)
                    
                # Get face image if exists - pass the correct face_device_id
                face_image_b64 = None
                import base64
                if db_manager.check_face_image_exists(name, face_device_id):
                    img = db_manager.load_face_image(name, face_device_id)
                    if img is not None:
                        _, buffer = cv2.imencode('.jpg', img)
                        face_image_b64 = base64.b64encode(buffer).decode('utf-8')
                
                users.append({
                    "name": name,
                    "embedding": embedding_list,
                    "groups": groups,
                    "list_type": list_type,
                    "metadata": metadata,
                    "is_admin": metadata.get('is_admin', False),
                    "face_image": face_image_b64,
                    "device_id": face_device_id
                })
            
        return jsonify(users)
    except Exception as e:
        logger.error(f"Sync Pull Error: {e}")
        return jsonify({'message': str(e)}), 500

@app.route('/api/face/sync/meta', methods=['GET'])
@require_bearer('sync')
def api_face_sync_meta():
    """
    返回人脸元数据清单（不含 embedding / 图片），用于边缘端对账 diff。
    返回：[{name, device_id, updated_at}]
    """
    from web_admin.device_guard import check_sync_operation
    try:
        request_device_id = request.args.get('device_id')
        request_uid = (request.args.get('uid') or '').strip()
        ok_dev, http_st, dev_msg, dev_info = check_sync_operation(
            request, purpose='pull_meta', device_id_param=request_device_id)
        if not ok_dev:
            return jsonify({'message': dev_msg}), http_st
        status_tag = str(dev_info.get('meta_status') or 'pending')
        meta = []
        if dev_info.get('reveal_meta'):
            scope_dev = str(dev_info.get('effective_device_id') or request_device_id or '').strip()
            meta = db_manager.get_face_meta(scope_dev or None)
        resp = jsonify(meta)
        resp.headers['X-Device-Status'] = status_tag
        resp.headers['X-Device-Bound'] = '1' if status_tag == 'approved' else '0'
        if request_uid:
            resp.headers['X-Device-UID'] = request_uid
        return resp
    except Exception as e:
        logger.error(f"Sync Meta Error: {e}")
        return jsonify({'message': str(e)}), 500

@app.route('/api/face/sync/one', methods=['GET'])
@require_bearer('sync')
def api_face_sync_one():
    """
    按需拉取单条人脸（含 embedding 与图片 base64），供边缘端对账差异拉取。
    参数：name, device_id
    返回与 /api/face/sync/all 中单条一致的 JSON。
    """
    from web_admin.device_guard import check_sync_operation
    try:
        name = request.args.get('name')
        device_id = request.args.get('device_id')
        if not name:
            return jsonify({'message': 'Missing name'}), 400
        ok_dev, http_st, dev_msg, dev_info = check_sync_operation(
            request, purpose='pull_one', device_id_param=device_id)
        if not ok_dev:
            return jsonify({'message': dev_msg}), http_st
        scope_dev = str(dev_info.get('effective_device_id') or '').strip()
        if not scope_dev:
            return jsonify({'message': 'device_id 不能为空'}), 400

        face_list = db_manager.database.get(name)
        if not isinstance(face_list, list):
            face_list = [face_list] if face_list else []

        target = None
        for face_data in face_list:
            fd = face_data.get('device_id', 'admin')
            if fd == scope_dev or fd == 'admin':
                target = face_data
                break

        if target is None or target.get('embedding') is None:
            return jsonify({'message': 'Face not found'}), 404

        embedding = target.get('embedding')
        if isinstance(embedding, np.ndarray):
            embedding_list = embedding.tolist()
        else:
            embedding_list = list(embedding)

        import base64
        face_image_b64 = None
        target_device_id = target.get('device_id', 'admin')
        if db_manager.check_face_image_exists(name, target_device_id):
            img = db_manager.load_face_image(name, target_device_id)
            if img is not None:
                _, buffer = cv2.imencode('.jpg', img)
                face_image_b64 = base64.b64encode(buffer).decode('utf-8')

        return jsonify({
            "name": name,
            "embedding": embedding_list,
            "groups": target.get('groups', 'all'),
            "list_type": target.get('list_type', 'white'),
            "metadata": target.get('metadata', {}),
            "is_admin": target.get('metadata', {}).get('is_admin', False),
            "face_image": face_image_b64,
            "device_id": target_device_id
        })
    except Exception as e:
        logger.error(f"Sync One Error: {e}")
        return jsonify({'message': str(e)}), 500

@app.context_processor
def inject_registry_nav():
    """为侧边栏提供注册中心各注册器导航。"""
    center = get_registry_center()
    return {'registry_nav': center.names() if center else []}


@app.context_processor
def inject_onboarding_flag():
    """模板据此决定是否渲染首次登录引导弹窗；同时给样式表带版本号防缓存。"""
    try:
        seen = config_manager.get_onboarding_seen()
    except Exception:
        seen = False
    try:
        css_dir = os.path.join(app.static_folder, 'css')
        css_files = [os.path.join(css_dir, name) for name in os.listdir(css_dir)
                     if name.lower().endswith('.css')]
        theme_v = str(int(max(os.path.getmtime(path) for path in css_files)))
    except Exception:
        theme_v = ''
    try:
        from version import CURRENT_VERSION
        version_text = str(CURRENT_VERSION)
    except Exception:
        version_text = ''
    github_repo_url = 'https://github.com/mxwz/CaosBioGuard'
    default_mirror_url = 'https://gitee.com/hundunait/CaosBioGuard'
    mirror_url = os.environ.get('CAOS_GITHUB_MIRROR_URL')
    if mirror_url is None:
        mirror_url = default_mirror_url
    mirror_url = mirror_url.strip()
    if mirror_url.lower() in ('', 'off', 'none', '0'):
        mirror_url = ''
    mirror_label = ''
    if mirror_url:
        try:
            parsed = urlparse(mirror_url)
            mirror_label = (parsed.netloc + parsed.path).rstrip('/')
        except Exception:
            mirror_label = mirror_url
    return {
        'onboarding_seen': seen,
        'theme_v': theme_v,
        'app_version': version_text,
        'github_repo_url': github_repo_url,
        'github_mirror_url': mirror_url,
        'github_mirror_label': mirror_label,
    }


def _create_waitress_server(sock, threads: int, wsgi_app, *, start: bool = True):
    """创建生产用 Waitress 服务器实例（供 _run_waitress 与真实 socket 回归测试共用）。

    安全要点：保持 ``trusted_proxy=None`` 并设 ``clear_untrusted_proxy_headers=False``。
    Waitress 3.x 默认 ``clear_untrusted_proxy_headers=True``，在 ``trusted_proxy=None`` 时会在调用
    我们的 WSGI 中间件（``app.wsgi_app`` 上的 ``TrustedProxyMiddleware``）**之前**把
    ``X-Forwarded-For`` / ``X-Forwarded-Proto`` 删除，导致所有经 443/8443 的请求 ``REMOTE_ADDR``
    恒为回环 ``127.0.0.1``、``wsgi.url_scheme`` 恒为 ``http``（实机树莓派已复现）。
    这里只关闭 Waitress 的预清理、**不设置 ``trusted_proxy``**：Waitress 自身既不改写 ``REMOTE_ADDR``
    也不信任任何代理头，而是把原始请求头完整交给 ``TrustedProxyMiddleware``，由后者按
    「TCP 对端属于可信回环代理 + 共享令牌 hmac.compare_digest 匹配」双重校验后再采纳 XFF / Proto。
    """
    from waitress import create_server

    return create_server(
        wsgi_app,
        sockets=[sock],
        threads=threads,
        max_request_body_size=_max_upload_bytes(),
        _start=start,
        trusted_proxy=None,
        clear_untrusted_proxy_headers=False,
    )


def _run_waitress(port: int) -> None:
    """生产模式：自建监听 socket（带 SO_REUSEADDR），避免模式切换后端口释放延迟导致绑定失败。"""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('0.0.0.0', port))
    sock.listen(1024)
    try:
        threads = int((config_manager.get_section('WebAdmin') or {}).get('threads') or 16)
    except Exception:
        threads = 16
    threads = max(4, min(64, threads))
    server = _create_waitress_server(sock, threads, app)
    server.run()


def _serve_with_retry(runner, port: int, attempts: int = 5, wait: float = 2.0) -> None:
    """启动 HTTP 服务；端口刚被上一个进程释放时（模式切换/原地重启）等待重试。"""
    for i in range(1, attempts + 1):
        try:
            runner()
            return
        except OSError as exc:
            busy = getattr(exc, 'errno', None) in (48, 98, 10048)
            if not busy or i == attempts:
                logger.error('HTTP 服务启动失败（第 %s/%s 次）: %s', i, attempts, exc)
                raise
            logger.warning('端口 %s 仍被占用，%.0f 秒后重试（第 %s/%s 次）', port, wait, i, attempts)
            time.sleep(wait)


# ---------------------------------------------------------------------------
# 对外入口：两条路径都保留，按现场需要启用（排障时先看这里）
#
# [A] 明文 HTTP —— 当前默认，Waitress 直接监听 0.0.0.0:6100
#     http://<ip>:6100 可访问；除本机 localhost 外浏览器视为不安全上下文，
#     摄像头 / 麦克风不可用，登录页的人脸、声纹会标成「需 HTTPS」。
#     实现即下面的 dev / prod 两个分支，未经改动，任何时候都能单独跑。
#
# [B] HTTPS —— 局域网人脸 / 声纹登录必需，不写在这个文件里
#     deploy/https_proxy.py 在前面终止 TLS（8443 用户态 / 443 系统服务），
#     回源到 127.0.0.1:6100（HTTP 桥接：文本资源 gzip 压缩 + X-Forwarded-For/Proto
#     与共享令牌透传，由 TrustedProxyMiddleware 校验采信，SSE/MJPEG 原样直通）；
#     本文件继续跑明文，Flask 的 ssl_context 不要开
#     （开了会和代理抢同一个端口）。安装方式见 README「局域网 HTTPS」。
#
# 想只留 HTTPS：把 _run_waitress 的绑定地址从 0.0.0.0 改成 127.0.0.1，
# 6100 就只对回环开放，外部必须经代理进来。
# ---------------------------------------------------------------------------
def _start_feature_sync_bg() -> None:
    """边缘瘦客户端后台双向同步守护线程：周期性拉取云端特征/黑名单/范围变更到本地库。

    云端（非边缘代理角色）或 pytest / 显式关闭环境变量下不启动；空 outbox 不推网络，断网自动退避重试。
    """
    import threading as _th
    if os.environ.get('CAOS_FEATURE_SYNC_DISABLE_BG', '').strip() == '1':
        return
    if 'pytest' in sys.modules or os.environ.get('PYTEST_CURRENT_TEST'):
        return
    if getattr(_start_feature_sync_bg, '_started', False):
        return

    def _loop():
        import time as _t
        from web_admin import feature_sync as _fsync
        _store = None
        _caps = None
        _t.sleep(5.0)
        # 启动即懒建同步表（bio_sync_* 与 bio_subject_meta），不再等第一次录入/同步请求才建
        try:
            from biometrics.store import BioTemplateStore as _BTS
            _dd_dir = os.path.join(BASE_DIR, 'dd')
            os.makedirs(_dd_dir, exist_ok=True)
            _store = _BTS(os.path.join(_dd_dir, 'biometrics.db'), config_manager=config_manager)
            _fsync.ensure_sync_schema(_store)
        except Exception as _init_exc:
            logger.debug('同步表初始化延迟重试: %s', _init_exc)
        fail_backoff = 3.0
        while True:
            try:
                is_edge_client = _fsync.should_proxy_write(db_manager, config_manager)
                if is_edge_client:
                    if _store is None:
                        from biometrics.store import BioTemplateStore as _BTS
                        from biometrics.capture_store import CaptureRepository as _CR
                        _dd_dir = os.path.join(BASE_DIR, 'dd')
                        os.makedirs(_dd_dir, exist_ok=True)
                        _store = _BTS(os.path.join(_dd_dir, 'biometrics.db'), config_manager=config_manager)
                        _caps = _CR(os.path.join(_dd_dir, 'capture_versions.db'), config_manager=config_manager)
                    _res = _fsync.pull_bio_changes_once(
                        _store, BASE_DIR, config_manager,
                        capture_repo=_caps, db_manager_obj=db_manager, max_pages=3)
                    if isinstance(_res, dict) and _res.get('ok'):
                        fail_backoff = 3.0
                        _t.sleep(3.0)
                    else:
                        fail_backoff = min(60.0, fail_backoff * 2.0 if fail_backoff > 3.0 else 5.0)
                        _t.sleep(fail_backoff)
                else:
                    # 云边同机/权威云角色无需拉取，低功耗低频检查角色切换（10s 一次，避免空转轮询）
                    fail_backoff = 3.0
                    _t.sleep(10.0)
            except Exception as _exc:
                logger.debug('后台生物同步本轮跳过: %s', _exc)
                fail_backoff = min(60.0, fail_backoff * 2.0 if fail_backoff > 3.0 else 5.0)
                _t.sleep(fail_backoff)

    _start_feature_sync_bg._started = True
    _th.Thread(target=_loop, name='caos-bio-sync-pull', daemon=True).start()


_start_feature_sync_bg()

if __name__ == '__main__':
    load_dotenv(find_dotenv())
    try:
        _agency_service.start_scheduler()
    except Exception:
        app.logger.exception('Agent 定时调度启动失败')
    try:
        _mind_service.start()
    except Exception:
        app.logger.exception('认知运行时启动失败')
    try:
        db_manager.start_log_maintenance_service(run_immediately=True, initial_delay=5.0)
    except Exception:
        app.logger.exception('定期日志清理服务启动失败')
    # context = (r'C:\Users\yang\localhost.pem', r'C:\Users\yang\localhost-key.pem')
    flask_port = int(os.environ.get('FLASK_PORT', 6100))
    
    # 运行模式以配置为准（[WebAdmin] debug），没配过时才看 FLASK_ENV
    raw_debug = ''
    try:
        raw_debug = str(config_manager.get_section('WebAdmin').get('debug', '') or '').strip()
    except Exception:
        raw_debug = ''
    if raw_debug:
        flask_env = 'development' if raw_debug.lower() in ('1', 'true', 'yes', 'on') else 'production'
    else:
        flask_env = os.environ.get('FLASK_ENV', 'production')

    if flask_env == 'development':
        print(f"Starting DEVELOPMENT server on http://0.0.0.0:{flask_port}")
        # use_reloader=False：避免 reloader 起子进程，热重启交给 launch.py / 自身 execv
        _serve_with_retry(
            lambda: app.run(host='0.0.0.0', port=flask_port, debug=True,
                            threaded=True, use_reloader=False),
            flask_port,
        )
    else:   # production
        import logging
        logging.getLogger('waitress').setLevel(logging.INFO)
        print(f"Starting PRODUCTION server on http://0.0.0.0:{flask_port} using Waitress")
        _serve_with_retry(lambda: _run_waitress(flask_port), flask_port)

