"""Web 特征管理的统一领域服务（权限、事务、防自锁、审计与云边同步唯一入口）。

页面接口（``features_api.py`` / ``biometric_api.py``）与边缘代理重放（``feature_sync.py``）
都调用这里的同一组函数，保证：
- 统一权限矩阵：本人可删本人单项模态/签名通道/NFC 卡；整人删除禁止删自己；
  普通管理员仅可维护本人与普通员工；内置超管 ``admin`` 不可被删/撤/拉黑；
- 管理员（含内置 ``admin``）删除模态/通道后必须仍保留至少一种可登录凭证
  （剩余已录入的登录生物钥匙 ``login_modalities``，或已设置的登录密码），否则 409 拒绝；
- 删除模态同步收敛角色 ``login_modalities``，已登录会话下一请求由会话守卫清理；
- 撤管理员 / 拉黑：立即物理删除密码哈希、递增 ``auth_epoch``、写撤权标记、移除角色、
  清理人脸管理员标记，所有登录方式即刻失效；重新授管理员绝不恢复旧密码；
- 业务写入与 ``bio_sync_outbox`` 在同一 SQLite 事务内提交（精确行墓碑 + 单调 ``origin_seq``）。

表结构口径（与 ``biometrics/store.py`` 完全一致）：
``bio_templates(id, subject, modality, device_id, backend, template, quality, digest, version, meta, created_at, updated_at)``
——密文列名是 ``template``，该表无 ``is_active`` 列。
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import sqlite3
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from biometrics import nfc as nfc_mod
from biometrics.capture_store import CaptureRepository
from biometrics.device_scope import (
    DEVICES_SCOPE, GLOBAL_SCOPE, WEB_DEVICE_ID,
    apply_scope_to_meta, is_blacklisted_subject, normalize_scope,
    normalize_bound_devices, scope_from_meta,
)
from biometrics.engines.signature import INPUT_CHANNELS
from biometrics.engines.voiceprint import is_v2_voice_template
from biometrics.store import BioTemplateStore
from biometrics.types import BioTemplate
from web_admin import admin_roles, admin_security, identity
from web_admin.admin_roles import DEFAULT_ADMIN_MODALITIES, normalize_login_modalities
from web_admin.feature_sync import ensure_sync_schema, make_item, write_items_in_conn

logger = logging.getLogger(__name__)

CHANNEL_LABELS_CN = {'mouse': '鼠标', 'touchpad': '触控板', 'touch': '手指触控', 'pen': '手写笔', 'default': '默认通道'}
MOD_LABELS_CN = {
    'face': '人脸', 'voice_challenge': '声纹口令', 'voiceprint': '声纹口令',
    'signature': '签名', 'nfc': 'NFC卡', 'fingerprint': '指纹', 'palmprint': '掌纹',
    'iris': '虹膜', 'vein': '指静脉', 'gait': '步态',
}


class OpError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = str(message)
        self.status = int(status)


class FeatureContext:
    def __init__(self, base_dir: str, config_manager: Any,
                 store: Optional[BioTemplateStore] = None,
                 captures: Optional[CaptureRepository] = None,
                 canonical_fn: Optional[Callable[[str], str]] = None,
                 ip: str = '', defer_store: bool = False):
        self.base_dir = str(base_dir)
        self.config_manager = config_manager
        self.dd_dir = Path(self.base_dir) / 'dd'
        self.dd_dir.mkdir(parents=True, exist_ok=True)
        self._canonical_fn = canonical_fn
        self.ip = str(ip or '')
        # defer_store=True 用于纯密码/角色鉴权上下文：密码登录绝不因生物模板 Fernet 未配置而失败
        if defer_store and store is None:
            self.store = None
            self.captures = captures
            return
        self.store = store or BioTemplateStore(str(self.dd_dir / 'biometrics.db'),
                                               config_manager=config_manager)
        self.captures = captures or CaptureRepository(str(self.dd_dir / 'capture_versions.db'),
                                                      config_manager=config_manager)
        ensure_sync_schema(self.store)

    def canonical_device(self, dev: str) -> str:
        d = str(dev or '').strip() or 'admin'
        if d.upper() == WEB_DEVICE_ID:
            return WEB_DEVICE_ID
        if self._canonical_fn is not None:
            try:
                return str(self._canonical_fn(d) or d)
            except Exception:
                pass
        return d

    def db(self) -> Any:
        try:
            return getattr(_active_web_app_module(), 'db_manager', None)
        except Exception:
            return None

    def audit(self, operator: str, action: str, target: str, detail: str) -> None:
        db = self.db()
        try:
            if db is not None and hasattr(db, 'add_admin_log'):
                db.add_admin_log(str(operator or ''), str(action), str(target or ''),
                                 str(detail or ''), 'normal')
        except Exception as exc:
            logger.warning('写入管理审计日志失败: %s', exc)


def _active_web_app_module():
    """返回处理当前 Flask 请求的那个 app 模块对象（兼容测试 `import app` 与 `from web_admin import app`）。"""
    import sys
    from flask import current_app, has_app_context
    if has_app_context():
        fl_app = current_app._get_current_object()
        for mod in list(sys.modules.values()):
            if mod is not None and getattr(mod, 'app', None) is fl_app and hasattr(mod, 'verify_password'):
                return mod
    from web_admin import app as app_module
    return app_module

# ---------------------------------------------------------------------------
# 事务与解密助手
# ---------------------------------------------------------------------------
@contextmanager
def _bio_tx(ctx: FeatureContext):
    ensure_sync_schema(ctx.store)
    with ctx.store._lock:
        conn = sqlite3.connect(ctx.store.db_path, timeout=20.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _dec_row_template(ctx: FeatureContext, row: Any) -> BioTemplate:
    blob = row['template'] if isinstance(row, sqlite3.Row) else row[0]
    return BioTemplate.decode(ctx.store.cipher.decrypt(blob))


def _norm_key_mod(modality: Any) -> str:
    """把存储模态 / 用户输入映射到角色钥匙键（``voiceprint`` -> ``voice_challenge``）。"""
    s = str(modality or '').strip().lower()
    if s in ('voice', 'voiceprint', 'voice_challenge', '声纹', '声纹口令'):
        return 'voice_challenge'
    if s in ('face', '人脸'):
        return 'face'
    if s in ('signature', '签名'):
        return 'signature'
    if s == 'nfc':
        return 'nfc'
    return s


def _store_mod(key_mod: str) -> str:
    return 'voiceprint' if key_mod == 'voice_challenge' else str(key_mod or '').strip().lower()


def _role_extra(role: Optional[dict]) -> Dict[str, Any]:
    if not role:
        return {}
    reserved = {'is_admin', 'is_super', 'login_modalities', 'updated_at'}
    return {k: v for k, v in role.items() if k not in reserved}


# ---------------------------------------------------------------------------
# 身份 / 黑名单 / 权限矩阵
# ---------------------------------------------------------------------------
def _face_meta_admin(ctx: FeatureContext, subject: str) -> bool:
    try:
        db = ctx.db()
        if db is None:
            return False
        for f in (getattr(db, 'database', None) or {}).get(subject, []) or []:
            if isinstance(f, dict) and isinstance(f.get('metadata'), dict) and f['metadata'].get('is_admin'):
                return True
        sp = getattr(db, 'sqlite_path', None)
        if sp and os.path.exists(str(sp)):
            c = sqlite3.connect(str(sp), timeout=3.0)
            try:
                for (mstr,) in c.execute('SELECT metadata FROM faces WHERE user_name=?', (subject,)).fetchall():
                    try:
                        if json.loads(mstr or '{}').get('is_admin'):
                            return True
                    except Exception:
                        continue
            finally:
                c.close()
    except Exception:
        pass
    return False


def is_admin_subject(ctx: FeatureContext, subject: str) -> bool:
    s = str(subject or '').strip()
    if not s:
        return False
    if s == 'admin':
        return True
    try:
        if admin_roles.get_role(ctx.base_dir, s) is not None:
            return True
    except Exception:
        pass
    try:
        e = ctx.store.get_entry(s, 'face')
        if e is not None and (e.template.meta or {}).get('is_admin'):
            return True
    except Exception:
        pass
    return _face_meta_admin(ctx, s)


def is_blacklisted(ctx: FeatureContext, subject: str) -> bool:
    subj = str(subject or '').strip()
    if not subj:
        return False
    try:
        st = getattr(ctx, 'store', None)
        if st is not None:
            with st._lock, st._conn() as conn:
                r = conn.execute('SELECT list_type FROM bio_subject_meta WHERE subject=?', (subj,)).fetchone()
                if r and str(r[0]).lower() == 'black':
                    return True
        else:
            db_file = Path(ctx.dd_dir) / 'biometrics.db'
            if db_file.exists():
                c_ro = sqlite3.connect(f'file:{db_file}?mode=ro', uri=True, timeout=2.0)
                try:
                    r = c_ro.execute('SELECT list_type FROM bio_subject_meta WHERE subject=?', (subj,)).fetchone()
                    if r and str(r[0]).lower() == 'black':
                        return True
                finally:
                    c_ro.close()
    except Exception:
        pass
    if is_blacklisted_subject(subj, ctx.base_dir, ctx.config_manager):
        return True
    try:
        db = ctx.db()
        for f in (getattr(db, 'database', None) or {}).get(subj, []) or []:
            if str((f or {}).get('list_type') or '').lower() == 'black':
                return True
    except Exception:
        pass
    return False


def can_manage_target(ctx: FeatureContext, actor: str, target: str, *,
                      allow_self: bool, action_label: str = '操作') -> None:
    actor = str(actor or '').strip()
    target = str(target or '').strip()
    if not actor or not target:
        raise OpError('请先登录后再操作', 401)
    if actor == 'admin':
        if not allow_self and target == 'admin':
            raise OpError('禁止删除或撤销内置超级管理员 admin', 403)
        return
    if target == actor:
        if allow_self:
            return
        raise OpError(f'权限不足：不可通过该操作{action_label}本人（防误删自锁）', 403)
    if not is_admin_subject(ctx, actor):
        raise OpError(f'权限不足：非管理员不可{action_label}他人', 403)
    if is_admin_subject(ctx, target):
        raise OpError(f'权限不足：普通管理员可维护本人，不可{action_label}其他管理员', 403)


# ---------------------------------------------------------------------------
# 登录凭证判定与角色钥匙收敛
# ---------------------------------------------------------------------------
def _has_usable_password(ctx: FeatureContext, subject: str) -> bool:
    try:
        if admin_security.has_password(ctx.base_dir, subject, ctx.config_manager):
            return True
    except Exception:
        pass
    return False


def _current_login_keys(ctx: FeatureContext, subject: str) -> List[str]:
    role = admin_roles.get_role_or_legacy(ctx.base_dir, subject)
    if role is None:
        return list(DEFAULT_ADMIN_MODALITIES) if subject == 'admin' else []
    lm = role.get('login_modalities')
    if lm is None and subject != 'admin':
        lm = ['face']
    norm = normalize_login_modalities(lm)
    return [m for m in norm if m in DEFAULT_ADMIN_MODALITIES]


def _sim_key_survives(ctx: FeatureContext, conn: sqlite3.Connection, subject: str,
                      key: str, removing: Dict[str, Any]) -> bool:
    """模拟 ``removing`` 操作落库后，登录钥匙 ``key`` 是否仍有可用生物模板。

    ``removing`` 约定（必须与 delete_items 的实际 SQL 删除分支严格一致）：
    - ``{}``：仅校验当前是否存在该模态有效模板（用于保存 login_modalities 时校验候选钥匙）；
    - ``{'modality': sm, 'device_id': ''}``：整模态删除该模态全部来源行；
    - ``{'modality': sm, 'device_id': dev}``（dev 非空）：只删该来源设备的行，其他设备来源行保留；
    - ``{'modality': 'signature', 'signature_channels': [...], 'signature_row_id': id}``：
      通道级精确删除：仅修改主键 ``id == signature_row_id`` 的那一行模板（移除其中指定通道），
      其他来源/后端的签名行不受影响；该行只要还剩任一通道即认为签名钥匙仍有效。
    """
    if removing.get('purge_all'):
        return False
    sm = _store_mod(key)
    target_mod = removing.get('modality')
    target_dev = str(removing.get('device_id') or '').strip()

    if sm == 'face':
        if target_mod == 'face':
            if target_dev:
                r = conn.execute(
                    'SELECT 1 FROM bio_templates WHERE subject=? AND modality=? AND device_id!=? LIMIT 1',
                    (subject, 'face', target_dev)).fetchone()
                return r is not None
            return False
        r = conn.execute('SELECT 1 FROM bio_templates WHERE subject=? AND modality=? LIMIT 1',
                         (subject, 'face')).fetchone()
        return r is not None

    if sm == 'voiceprint':
        if target_mod == 'voiceprint' and not target_dev:
            return False
        sql = 'SELECT template FROM bio_templates WHERE subject=? AND modality=?'
        args: List[Any] = [subject, 'voiceprint']
        if target_mod == 'voiceprint' and target_dev:
            sql += ' AND device_id!=?'
            args.append(target_dev)
        sql += ' ORDER BY quality DESC'
        rows = conn.execute(sql, tuple(args)).fetchall()
        for r in rows:
            try:
                if is_v2_voice_template(_dec_row_template(ctx, r)):
                    return True
            except Exception:
                continue
        return False

    if sm == 'signature':
        if target_mod == 'signature' and not ch_list_nonempty(removing.get('signature_channels')) and not removing.get('signature_row_id'):
            # 整模态删除或未指定通道的按来源行删除（与 delete_items 整行 DELETE 对应）
            if target_dev:
                r = conn.execute(
                    'SELECT 1 FROM bio_templates WHERE subject=? AND modality=? AND device_id!=? LIMIT 1',
                    (subject, 'signature', target_dev)).fetchone()
            else:
                r = None
            return r is not None if target_dev else False

        chans_del = set(removing.get('signature_channels') or [])
        row_id_del = removing.get('signature_row_id')
        rows = conn.execute('SELECT id, template FROM bio_templates WHERE subject=? AND modality=?',
                            (subject, 'signature')).fetchall()
        for r in rows:
            try:
                t = _dec_row_template(ctx, r)
                ch_map = dict((t.meta or {}).get('channels') or {})
                if not ch_map:
                    ch_map = {k.split('__', 1)[0]: {'count': 1} for k in t.arrays if '__' in k}
                is_target_row = (row_id_del is not None and int(r['id']) == int(row_id_del))
                if chans_del and not is_target_row:
                    remain = list(ch_map.keys())
                elif chans_del:
                    remain = [c for c in ch_map if c not in chans_del]
                else:
                    remain = list(ch_map.keys())
                if remain:
                    return True
            except Exception:
                continue
        return False
    return False


def ch_list_nonempty(v: Any) -> bool:
    return bool(list(v)) if v is not None and not isinstance(v, (str, bytes)) else bool(str(v or '').strip())


def _check_keep_login_and_collect_role_update(
    ctx: FeatureContext, conn: sqlite3.Connection, subject: str,
    removing: Dict[str, Any], role_sync_items: List[Dict[str, Any]],
) -> None:
    if not is_admin_subject(ctx, subject):
        return
    cur_keys = _current_login_keys(ctx, subject)
    remaining_keys = [k for k in cur_keys if _sim_key_survives(ctx, conn, subject, k, removing)]
    has_pwd = _has_usable_password(ctx, subject)
    if not remaining_keys and not has_pwd:
        raise OpError(
            '至少保留一种能核验登录的方式（已录入的人脸 / 声纹口令 / 签名，或已设置的管理员密码）；'
            '如需删除全部生物特征，请先为管理员设置登录密码', 409)
    if subject != 'admin' and set(remaining_keys) != set(cur_keys):
        role = admin_roles.get_role_or_legacy(ctx.base_dir, subject)
        if role is not None:
            admin_security.sync_revoke_or_set_role(
                ctx.base_dir, subject, revoked=False,
                login_modalities=remaining_keys, extra=_role_extra(role))
            # 注意：上面 sync_revoke_or_set_role 是独立文件写入，不影响 SQLite 事务回滚；
            # 若后续业务 SQL 失败抛异常，调用方捕获后会重同步角色状态（见外层回滚保护）。
            role_sync_items.append(make_item(f'role:{subject}', 'role', 'set', subject, {
                'login_modalities': remaining_keys, 'extra': _role_extra(role),
                'epoch': admin_security.get_auth_epoch(ctx.base_dir, subject),
            }))


# ---------------------------------------------------------------------------
# 人脸镜像（faces 表 + db_manager.database）读写工具
# ---------------------------------------------------------------------------
def _face_rows_for(ctx: FeatureContext, subject: str) -> List[dict]:
    out: List[dict] = []
    seen = set()
    db = ctx.db()
    try:
        sp = getattr(db, 'sqlite_path', None)
        if sp and os.path.exists(str(sp)):
            c = sqlite3.connect(str(sp), timeout=5.0)
            c.row_factory = sqlite3.Row
            try:
                for r in c.execute('SELECT user_name, device_id, groups, list_type, metadata, updated_at FROM faces WHERE user_name=?', (subject,)).fetchall():
                    d = dict(r)
                    try:
                        d['metadata'] = json.loads(d.get('metadata') or '{}')
                    except Exception:
                        d['metadata'] = {}
                    out.append(d)
                    seen.add(str(d.get('device_id') or 'admin'))
            finally:
                c.close()
    except Exception:
        pass
    try:
        for f in (getattr(db, 'database', None) or {}).get(subject, []) or []:
            dev = str((f or {}).get('device_id') or 'admin')
            if dev not in seen and isinstance(f, dict):
                out.append(dict(f))
                seen.add(dev)
    except Exception:
        pass
    return out


def _delete_face_device_mirror(ctx: FeatureContext, subject: str, device_id: str) -> None:
    db = ctx.db()
    if db is not None:
        try:
            try:
                db.delete_face(subject, device_id, proxy=False)
            except TypeError:
                db.delete_face(subject, device_id)
        except Exception as exc:
            logger.warning('删除人脸镜像失败 %s/%s: %s', subject, device_id, exc)
        try:
            if getattr(db, 'database', None) and subject in db.database:
                keep = [f for f in db.database[subject] if str(f.get('device_id') or 'admin') != str(device_id)]
                if keep:
                    db.database[subject] = keep
                else:
                    db.database.pop(subject, None)
        except Exception:
            pass
    try:
        sp = getattr(db, 'sqlite_path', None)
        if sp and os.path.exists(str(sp)):
            c = sqlite3.connect(str(sp), timeout=8.0)
            try:
                c.execute('DELETE FROM faces WHERE user_name=? AND device_id=?', (subject, device_id))
                c.commit()
            finally:
                c.close()
    except Exception:
        pass


def _update_face_meta_mirror(ctx: FeatureContext, subject: str, *,
                             groups: Optional[str] = None,
                             list_type: Optional[str] = None) -> None:
    db = ctx.db()
    try:
        for f in (getattr(db, 'database', None) or {}).get(subject, []) or []:
            if groups is not None:
                f['groups'] = groups
            if list_type is not None:
                f['list_type'] = list_type
    except Exception:
        pass
    try:
        sp = getattr(db, 'sqlite_path', None)
        if sp and os.path.exists(str(sp)):
            c = sqlite3.connect(str(sp), timeout=8.0)
            try:
                if groups is not None and list_type is not None:
                    c.execute('UPDATE faces SET groups=?, list_type=? WHERE user_name=?',
                              (groups, list_type, subject))
                elif groups is not None:
                    c.execute('UPDATE faces SET groups=? WHERE user_name=?', (groups, subject))
                elif list_type is not None:
                    c.execute('UPDATE faces SET list_type=? WHERE user_name=?', (list_type, subject))
                c.commit()
            finally:
                c.close()
    except Exception:
        pass


def _mirror_face_from_template(ctx: FeatureContext, subject: str, tmpl: BioTemplate, dev: str,
                               groups: str, list_type: str, metadata: dict) -> None:
    import numpy as np
    arr = (tmpl.arrays or {}).get('embedding')
    if arr is None:
        return
    emb = np.asarray(arr, dtype=np.float32).reshape(-1)
    if emb.size == 0:
        return
    db = ctx.db()
    if db is not None and hasattr(db, 'add_face'):
        try:
            try:
                db.add_face(subject, emb, face_image=None, groups=groups, list_type=list_type,
                            metadata=metadata, device_id=dev, proxy=False)
            except TypeError:
                db.add_face(subject, emb, device_id=dev)
        except Exception as exc:
            logger.warning('写入人脸镜像失败 %s/%s: %s', subject, dev, exc)
    try:
        sp = getattr(db, 'sqlite_path', None)
        if sp and os.path.exists(str(sp)):
            c = sqlite3.connect(str(sp), timeout=8.0)
            try:
                c.execute(
                    "UPDATE faces SET sync_status='synced', groups=?, list_type=?, metadata=?, updated_at=CURRENT_TIMESTAMP "
                    'WHERE user_name=? AND device_id=?',
                    (groups, list_type, json.dumps(metadata, ensure_ascii=False), subject, dev))
                c.commit()
            finally:
                c.close()
    except Exception:
        pass


def _desired_face_mirror_devices(ctx: FeatureContext, scope: str,
                                 bound: Optional[Sequence[str]]) -> set:
    """计算 ``faces`` 镜像行应存在的 ``device_id`` 集合（本地与 outbox 共用，保证完全对称）。

    - 全局：``{'admin'}``；
    - 指定设备：按绑定列表规范化（含 ``WEB``）。仅绑定 ``WEB`` 时也必须写入 ``device_id='WEB'``
      的镜像行，否则 Web 人脸登录候选库（读 ``faces``）找不到候选人；
      现场终端读取镜像时会用 ``meta_allows_device`` 按 ``device_scope='devices'`` +
      ``bound_devices`` 过滤，因此 ``WEB`` 镜像行不会让终端越权识别。
    """
    if scope != DEVICES_SCOPE:
        return {'admin'}
    out = set()
    for b in (bound or []):
        s = str(b or '').strip()
        if not s:
            continue
        out.add(WEB_DEVICE_ID if s.upper() == WEB_DEVICE_ID else ctx.canonical_device(s))
    out.discard('')
    return out


def _face_sync_items_for_scope(ctx: FeatureContext, subject: str, scope: str,
                               bound: Sequence[str], groups: str, list_type: str,
                               tmpl: Optional[BioTemplate], is_admin_flag: bool) -> List[Dict[str, Any]]:
    """按设备范围生成 faces 镜像行的删除/新增同步项（与本地镜像增删完全对称）。"""
    out: List[Dict[str, Any]] = []
    desired = _desired_face_mirror_devices(ctx, scope, bound)
    old_devs = {str(f.get('device_id') or 'admin') for f in _face_rows_for(ctx, subject)}
    for d in sorted(old_devs - desired):
        out.append(make_item(f'face:{subject}|{d}', 'face', 'delete', subject, {
            'name': subject, 'device_id': d}))
    emb_list: Optional[List[float]] = None
    if tmpl is not None and (tmpl.arrays or {}).get('embedding') is not None:
        try:
            emb_list = [float(x) for x in tmpl.arrays['embedding'].reshape(-1)]
        except Exception:
            emb_list = None
    meta = {'is_admin': bool(is_admin_flag and list_type != 'black'), 'device_scope': scope}
    if scope == DEVICES_SCOPE:
        meta['bound_devices'] = list(bound or [])
    if tmpl is not None:
        for k in ('info_template',):
            if k in (tmpl.meta or {}):
                meta[k] = tmpl.meta[k]
    for d in sorted(desired):
        if emb_list is None and d not in old_devs:
            continue
        out.append(make_item(f'face:{subject}|{d}', 'face', 'upsert', subject, {
            'name': subject, 'device_id': d,
            'embedding_json': json.dumps(emb_list or []),
            'groups': groups, 'list_type': list_type, 'metadata': meta,
        }))
    return out


# ---------------------------------------------------------------------------
# 删除单项模态 / 签名通道 / NFC 卡槽
# ---------------------------------------------------------------------------
def delete_items(ctx: FeatureContext, actor: str, *,
                 subject: str, modality: Optional[str] = None,
                 device_id: Optional[str] = None,
                 channels: Optional[Sequence[str]] = None,
                 card_slot: Optional[str] = None) -> Dict[str, Any]:
    subj = str(subject or '').strip()
    if not subj:
        raise OpError('缺少操作对象姓名', 400)
    mod_in = str(modality or '').strip()
    card = str(card_slot or '').strip()
    chans_in = []
    ch_list = list(channels) if channels is not None else []
    for c in ch_list:
        cs = str(c or '').strip().lower()
        if (cs in INPUT_CHANNELS or cs == 'default') and cs not in chans_in:
            chans_in.append(cs)
    if ch_list and not chans_in:
        raise OpError(
            '未识别到有效的签名输入通道（仅支持 mouse/touchpad/touch/pen/default），已拒绝操作以防误删整个签名', 400)
    if not mod_in and not card and not chans_in:
        raise OpError('请指定要删除的模态、签名通道或 NFC 卡（整人删除请使用整人删除）', 400)

    mod_key = _norm_key_mod(mod_in) if mod_in else ('nfc' if card else 'signature')
    sm = _store_mod(mod_key) if mod_key != 'nfc' else 'nfc'
    dev = str(device_id or '').strip()  # face/其他模态：非空精确删该来源，空删该模态所有来源；NFC 用 card_slot

    can_manage_target(ctx, actor, subj, allow_self=True, action_label='删除特征')

    # NFC 解绑统一走 nfc 原子删除 + 补记 outbox
    if mod_key == 'nfc':
        slot = card or dev
        if not slot:
            raise OpError('解绑 NFC 卡必须指定卡槽 device_id（card_slot）', 400)
        if not slot.startswith('nfc_'):
            try:
                slot = nfc_mod.card_slot_device_id(nfc_mod.normalize_uid(slot))
            except Exception:
                pass
        return _unbind_nfc_slots(ctx, actor, subj, [slot])

    new_sig_t: Optional[Tuple[BioTemplate, str, str]] = None  # (tmpl, store_dev, backend)
    sig_only_dev: str = ''
    sig_only_row_id: Optional[int] = None
    sig_target_row_id: Optional[int] = None
    effective_channels: List[str] = []
    if mod_key == 'signature' and chans_in:
        rows_pre = []
        with ctx.store._lock, ctx.store._conn() as conn:
            rows_pre = conn.execute(
                'SELECT id, device_id, backend, template FROM bio_templates WHERE subject=? AND modality=?',
                (subj, 'signature')).fetchall()
        if not rows_pre:
            raise OpError('该人员尚未录入签名特征', 404)
        # 选包含待删通道最多的签名行做删减（通常只有 1 行）
        best = None
        for r in rows_pre:
            t = _dec_row_template(ctx, r)
            ch_map = dict((t.meta or {}).get('channels') or {})
            if not ch_map:
                ch_map = {k.split('__', 1)[0]: {'count': 1} for k in t.arrays if '__' in k}
            hit = [c for c in chans_in if c in ch_map]
            if best is None or len(hit) > len(best[0]):
                best = (hit, r, t, ch_map)
        hit_ch, row_s, t_old, ch_map = best
        if not hit_ch:
            raise OpError('所选签名输入通道不存在（可能已被删除）', 404)
        effective_channels = hit_ch
        sig_target_row_id = int(row_s['id'])
        remain_ch_map = {k: v for k, v in ch_map.items() if k not in hit_ch}
        if remain_ch_map:
            new_arrays = {}
            for k, v in t_old.arrays.items():
                ck = k.split('__', 1)[0] if '__' in k else ''
                if ck not in hit_ch:
                    new_arrays[k] = v
            new_meta = dict(t_old.meta or {})
            new_meta['channels'] = remain_ch_map
            its = [c for c in INPUT_CHANNELS if c in remain_ch_map] + [c for c in remain_ch_map if c not in INPUT_CHANNELS]
            new_meta['input_types'] = [i for i in its if i in INPUT_CHANNELS]
            new_meta['input_type'] = new_meta['input_types'][0] if len(new_meta['input_types']) == 1 else ''
            new_meta['exemplars'] = int(sum(int(v.get('count') or 0) for v in remain_ch_map.values()))
            t_new = BioTemplate(modality='signature', version=t_old.version, arrays=new_arrays,
                                meta=new_meta, quality=t_old.quality)
            new_sig_t = (t_new, str(row_s['device_id']), str(row_s['backend'] or 'model'))
        else:
            new_sig_t = None  # 该行所有通道删光 -> 只删除该行（按主键 id 精确删，不影响其他来源/backend 行）
            sig_only_dev = str(row_s['device_id'])
            sig_only_row_id = int(row_s['id'])

    # 事务前快照角色钥匙，以便 SQLite 失败回滚时还原角色文件
    old_role = admin_roles.get_role(ctx.base_dir, subj) if subj != 'admin' else None
    outbox_items: List[Dict[str, Any]] = []
    role_sync_items: List[Dict[str, Any]] = []
    face_deletes: List[Tuple[str, str]] = []
    face_upsert_t: Optional[Tuple[BioTemplate, str, dict]] = None
    templates_deleted = 0
    cap_ops: List[Dict[str, Any]] = []

    try:
        with _bio_tx(ctx) as conn:
            removing: Dict[str, Any] = {'modality': sm}
            if sm == 'signature' and chans_in:
                # 通道级删除：明确把待删通道与目标行主键传给模拟器，剩余通道与其他来源行仍保留
                removing['signature_channels'] = list(effective_channels)
                removing['signature_row_id'] = sig_target_row_id
            elif dev:
                # 按来源设备精确删除：非空 device_id 只删该来源，其他来源行保留
                removing['device_id'] = dev
            _check_keep_login_and_collect_role_update(ctx, conn, subj, removing, role_sync_items)
            # 把已写好的角色钥匙同步项放入本批 outbox
            outbox_items.extend(role_sync_items)

            if new_sig_t is not None:
                t_new, s_dev, be = new_sig_t
                ctx.store.save(subj, t_new, device_id=s_dev, replace_lower_quality=False,
                               backend=be, conn=conn)
                outbox_items.append(_template_upsert_item(subj, t_new, s_dev, be))
                templates_deleted = len(effective_channels)
                cap_ops.append({'op': 'note_only'})
            elif sig_only_row_id is not None:
                # 签名通道删光该行所有通道：按主键 id 精确删除该行，绝不波及同 device_id 的其他 backend 行
                rows = conn.execute(
                    'SELECT id, device_id, backend FROM bio_templates WHERE id=? AND subject=? AND modality=?',
                    (sig_only_row_id, subj, sm)).fetchall()
                for r in rows:
                    rid, r_dev, r_be = r['id'], str(r['device_id']), str(r['backend'])
                    conn.execute('DELETE FROM bio_templates WHERE id=?', (rid,))
                    outbox_items.append(make_item(f'tmpl:{subj}|{sm}|{r_dev}|{r_be}', 'template', 'delete', subj, {
                        'subject': subj, 'modality': sm, 'device_id': r_dev, 'backend': r_be}))
                    templates_deleted += 1
                cap_ops.append({'op': 'delete_slot', 'modality': sm, 'device_id': sig_only_dev})
            elif dev:
                # 精确删指定来源设备（device_id）匹配的模板行（人脸/声纹/签名等全部模态通用，绝不误删其他设备）
                target_dev = dev
                rows = conn.execute(
                    'SELECT id, device_id, backend FROM bio_templates WHERE subject=? AND modality=? AND device_id=?',
                    (subj, sm, target_dev)).fetchall()
                for r in rows:
                    rid, r_dev, r_be = r['id'], str(r['device_id']), str(r['backend'])
                    conn.execute('DELETE FROM bio_templates WHERE id=?', (rid,))
                    outbox_items.append(make_item(f'tmpl:{subj}|{sm}|{r_dev}|{r_be}', 'template', 'delete', subj, {
                        'subject': subj, 'modality': sm, 'device_id': r_dev, 'backend': r_be}))
                    templates_deleted += 1
                if mod_key == 'face':
                    # 同时精确删对应 device_id 的 faces 镜像行（绝不按 name 全删）
                    face_deletes.append((subj, target_dev))
                    outbox_items.append(make_item(f'face:{subj}|{target_dev}', 'face', 'delete', subj, {
                        'name': subj, 'device_id': target_dev}))
                cap_ops.append({'op': 'delete_slot', 'modality': sm, 'device_id': target_dev})
            else:
                rows = conn.execute(
                    'SELECT id, device_id, backend FROM bio_templates WHERE subject=? AND modality=?',
                    (subj, sm)).fetchall()
                for r in rows:
                    rid, r_dev, r_be = r['id'], str(r['device_id']), str(r['backend'])
                    conn.execute('DELETE FROM bio_templates WHERE id=?', (rid,))
                    outbox_items.append(make_item(f'tmpl:{subj}|{sm}|{r_dev}|{r_be}', 'template', 'delete', subj, {
                        'subject': subj, 'modality': sm, 'device_id': r_dev, 'backend': r_be}))
                    templates_deleted += 1
                if mod_key == 'face':
                    devs = sorted({str(f.get('device_id') or 'admin') for f in _face_rows_for(ctx, subj)} | {'admin'})
                    for d in devs:
                        face_deletes.append((subj, d))
                        outbox_items.append(make_item(f'face:{subj}|{d}', 'face', 'delete', subj, {
                            'name': subj, 'device_id': d}))
                cap_ops.append({'op': 'clear_modality', 'modality': sm})
            if cap_ops:
                for co in cap_ops:
                    if co.get('op') == 'note_only':
                        continue
                    outbox_items.append(make_item(
                        f'capop:{subj}:{time.time_ns()}:{len(outbox_items)}', 'capture', 'apply', subj, {
                            'op': co['op'], 'subject': subj,
                            'modality': co.get('modality') or sm, 'device_id': co.get('device_id') or ''}))
            if outbox_items:
                write_items_in_conn(conn, outbox_items)
    except Exception:
        # 若角色文件已在 _check_keep_login 中修改但事务回滚，回滚角色钥匙
        if old_role is not None:
            try:
                admin_security.sync_revoke_or_set_role(
                    ctx.base_dir, subj, revoked=False,
                    login_modalities=list(old_role.get('login_modalities') or []),
                    extra=_role_extra(old_role))
            except Exception:
                pass
        raise

    # 提交后外部镜像与样本存档清理
    for s_d, d_d in face_deletes:
        _delete_face_device_mirror(ctx, s_d, d_d)
    _apply_capture_ops_local(ctx, subj, cap_ops)
    # 生物特征删除不递增全局 auth_epoch（避免把密码会话与其他仍有效的生物会话一起连坐踢下线）：
    # - 非内置角色：整体删光某模态时 _check_keep_login 已从 login_modalities 移除该钥匙，
    #   由 session_matches_subject 以 login_modality_revoked 精确清退该模态旧会话；
    # - 内置超管 admin：由 session_matches_subject 实时检查名下是否仍有 Web 可用模板精确清退；
    # - 只删签名部分通道或人脸单一来源（模态仍在）时，原有效会话与密码会话均保持不变。

    label = MOD_LABELS_CN.get(mod_key, mod_key)
    if mod_key == 'signature' and chans_in:
        ch_txt = '、'.join(CHANNEL_LABELS_CN.get(c, c) for c in effective_channels)
        detail = f'删除签名的「{ch_txt}」输入通道' + ('（已保留其他通道）' if new_sig_t is not None else '（全部通道已清空，签名模态已删除）')
        msg = f'已删除 {subj} 签名的「{ch_txt}」通道'
    else:
        src_txt = f'（来源 {dev}）' if (mod_key == 'face' and dev) else ''
        detail = f'删除{label}特征{src_txt}'
        msg = f'已删除 {subj} 的{label}{src_txt}'
    ctx.audit(actor, 'feature_delete', subj, detail)
    return {
        'ok': True, 'subject': subj,
        'modality': ('voice_challenge' if mod_key == 'voiceprint' else mod_key),
        'templates_deleted': int(templates_deleted),
        'channels_deleted': list(effective_channels),
        'signature_kept': bool(new_sig_t is not None),
        'message': msg,
    }


def _template_upsert_item(subject: str, tmpl: BioTemplate, device_id: str, backend: str) -> Dict[str, Any]:
    scope, bound = scope_from_meta(tmpl.meta)
    # meta_patch 仅覆盖范围字段，其余 meta 已通过 template_b64 完整编码携带
    meta_patch = {'device_scope': scope}
    if scope == DEVICES_SCOPE:
        meta_patch['bound_devices'] = list(bound)
    else:
        meta_patch['bound_devices'] = None
    payload = {
        'subject': subject, 'modality': tmpl.modality,
        'device_id': device_id, 'backend': backend or 'model',
        'template_b64': base64.b64encode(tmpl.encode()).decode('ascii'),
        'meta_patch': meta_patch,
    }
    return make_item(f'tmpl:{subject}|{tmpl.modality}|{device_id}|{backend or "model"}',
                     'template', 'upsert', subject, payload)


def _apply_capture_ops_local(ctx: FeatureContext, subject: str, ops: Sequence[Dict[str, Any]]) -> None:
    for co in ops or []:
        op = str(co.get('op') or '')
        if op in ('note_only', ''):
            continue
        try:
            if op == 'clear_modality':
                m = str(co.get('modality') or '')
                ctx.captures.delete_all(subject, m or None)
            elif op == 'delete_slot':
                m = str(co.get('modality') or '')
                d = str(co.get('device_id') or '')
                ctx.captures.delete_all(subject, m or None, d or None)
        except Exception as exc:
            logger.warning('清理原始样本存档忽略（不影响生效模板）：%s', exc)


# ---------------------------------------------------------------------------
# 整人彻底清理
# ---------------------------------------------------------------------------
def _cleanup_role_and_password_files(ctx: FeatureContext, subject: str, reason: str) -> None:
    """文件/独立库清理（密码物理删除 + 撤权标记 + epoch 推进 + 角色删除 + 人脸管理员标记清除）。"""
    admin_security.clear_password(ctx.base_dir, subject, bump=False)
    admin_security.mark_revoked(ctx.base_dir, subject, reason=reason)
    admin_roles.remove_role(ctx.base_dir, subject)
    _safe_clear_face_admin_flag(ctx, subject)


def _safe_clear_face_admin_flag(ctx: FeatureContext, subject: str) -> None:
    db = ctx.db()
    try:
        users = getattr(db, 'admin_users', None)
        if isinstance(users, list) and subject in users:
            users.remove(subject)
    except Exception:
        pass
    try:
        for f in (getattr(db, 'database', None) or {}).get(subject, []) or []:
            if isinstance(f, dict) and isinstance(f.get('metadata'), dict):
                f['metadata']['is_admin'] = False
                f['metadata']['admin_modalities'] = []
    except Exception:
        pass
    try:
        sp = getattr(db, 'sqlite_path', None)
        if sp and os.path.exists(str(sp)):
            c = sqlite3.connect(str(sp), timeout=8.0)
            try:
                try:
                    c.execute('DELETE FROM admins WHERE user_name=?', (subject,))
                except Exception:
                    pass
                for r in c.execute('SELECT id, metadata FROM faces WHERE user_name=?', (subject,)).fetchall():
                    try:
                        m = json.loads(r[1] or '{}')
                    except Exception:
                        m = {}
                    if m.get('is_admin') or m.get('admin_modalities'):
                        m['is_admin'] = False
                        m['admin_modalities'] = []
                        c.execute('UPDATE faces SET metadata=? WHERE id=?',
                                  (json.dumps(m, ensure_ascii=False), r[0]))
                c.commit()
            finally:
                c.close()
    except Exception:
        pass


def purge_subjects(ctx: FeatureContext, actor: str, subjects: Sequence[str]) -> Dict[str, Any]:
    """整人彻底删除：bio_templates + capture_versions + 人脸库/底图 + 角色 + 密码哈希与 epoch +
    撤权标记 + MFA 策略 + bio_subject_meta，全部清理，不留半删。禁止删自己与内置 admin。"""
    uniq = list(dict.fromkeys(str(s or '').strip() for s in (subjects or []) if str(s or '').strip()))
    if not uniq:
        raise OpError('未指定要删除的人员', 400)
    for s in uniq:
        if s == 'admin':
            raise OpError('禁止删除内置超级管理员 admin', 403)
        can_manage_target(ctx, actor, s, allow_self=False, action_label='删除')

    all_outbox: List[Dict[str, Any]] = []
    face_deletes: List[Tuple[str, str]] = []
    templates_del_cnt = 0

    with _bio_tx(ctx) as conn:
        for s in uniq:
            rows = conn.execute('SELECT device_id, modality, backend FROM bio_templates WHERE subject=?', (s,)).fetchall()
            templates_del_cnt += len(rows)
            for r in rows:
                rm, rd, rb = str(r['modality']), str(r['device_id']), str(r['backend'])
                all_outbox.append(make_item(f'tmpl:{s}|{rm}|{rd}|{rb}', 'template', 'delete', s, {
                    'subject': s, 'modality': rm, 'device_id': rd, 'backend': rb}))
            conn.execute('DELETE FROM bio_templates WHERE subject=?', (s,))
            conn.execute(
                'CREATE TABLE IF NOT EXISTS bio_auth_policies (subject TEXT PRIMARY KEY, rule TEXT NOT NULL DEFAULT \'all\', factors_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL, updated_by TEXT NOT NULL DEFAULT \'\')'
            )
            conn.execute('DELETE FROM bio_auth_policies WHERE subject=?', (s,))
            conn.execute('DELETE FROM bio_subject_meta WHERE subject=?', (s,))
            all_outbox.append(make_item(f'policy:{s}', 'policy', 'delete', s, {'subject': s}))
            all_outbox.append(make_item(f'subj_meta:{s}', 'subject_meta', 'delete', s, {'subject': s}))

            cur_ep = admin_security.get_auth_epoch(ctx.base_dir, s) + 2
            all_outbox.append(make_item(f'role:{s}', 'role', 'revoke', s, {'epoch': cur_ep}))
            all_outbox.append(make_item(f'pass:{s}', 'password', 'clear', s, {'epoch': cur_ep}))

            devs = sorted({str(f.get('device_id') or 'admin') for f in _face_rows_for(ctx, s)} | {'admin'})
            for d in devs:
                face_deletes.append((s, d))
                all_outbox.append(make_item(f'face:{s}|{d}', 'face', 'delete', s, {
                    'name': s, 'device_id': d}))

        # 在 outbox 同事务内先记录墓碑与实体删除（外部文件清理在 commit 后立刻完成）
        write_items_in_conn(conn, all_outbox)

    errors: List[str] = []
    for s in uniq:
        try:
            _cleanup_role_and_password_files(ctx, s, 'subject_purged')
        except Exception as exc:
            errors.append(f'{s} 角色/密码清理异常: {exc}')
        try:
            ctx.captures.delete_all(s)
        except Exception as exc:
            errors.append(f'{s} 样本库清理异常: {exc}')
        try:
            # 清理人脸导入缓存等目录中该主体的信息文件/底图由 delete_face 处理
            for s_d, d_d in face_deletes:
                if s_d == s:
                    _delete_face_device_mirror(ctx, s_d, d_d)
        except Exception as exc:
            errors.append(f'{s} 人脸库清理异常: {exc}')
        db = ctx.db()
        try:
            if getattr(db, 'database', None) and s in db.database:
                db.database.pop(s, None)
        except Exception:
            pass

    ctx.audit(actor, 'subject_purge', ', '.join(uniq[:20]),
              f'彻底删除 {len(uniq)} 人全部特征/卡/样本/角色/密码/策略' + (f'；告警 {errors[:2]}' if errors else ''))
    return {
        'ok': True, 'count': len(uniq), 'templates_deleted': templates_del_cnt, 'deleted_subjects': uniq,
        'warnings': errors,
        'message': f'已彻底删除 {len(uniq)} 人及其全部特征、NFC 绑定、角色与登录密码',
    }


# ---------------------------------------------------------------------------
# 范围 / 分组 / 名单类型 / 角色授予 修改
# ---------------------------------------------------------------------------
def _norm_groups_input(groups: Any) -> str:
    if isinstance(groups, str):
        gl = [g.strip() for g in groups.replace('|', ',').split(',') if g.strip()]
    else:
        gl = [str(g).strip() for g in (groups or []) if str(g).strip()]
    gl = [g for g in gl if g in ('attendance', 'access')]
    return ','.join(dict.fromkeys(gl)) if gl else 'all'


def _cur_subject_groups(ctx: FeatureContext, subject: str) -> str:
    for f in _face_rows_for(ctx, subject):
        g = str(f.get('groups') or '').strip()
        if g and g != 'all':
            return g
    try:
        with ctx.store._lock, ctx.store._conn() as conn:
            r = conn.execute('SELECT groups FROM bio_subject_meta WHERE subject=?', (subject,)).fetchone()
            if r and r[0] and str(r[0]) != 'all':
                return str(r[0])
    except Exception:
        pass
    return 'all'


def _cur_subject_list_type(ctx: FeatureContext, subject: str) -> str:
    try:
        with ctx.store._lock, ctx.store._conn() as conn:
            r = conn.execute('SELECT list_type FROM bio_subject_meta WHERE subject=?', (subject,)).fetchone()
            if r and str(r[0] or '').lower() == 'black':
                return 'black'
    except Exception:
        pass
    for f in _face_rows_for(ctx, subject):
        return str(f.get('list_type') or 'white').lower()
    role = admin_roles.get_role(ctx.base_dir, subject)
    if role and str(role.get('list_type') or '').lower() == 'black':
        return 'black'
    return 'white'


def update_scope(ctx: FeatureContext, actor: str, subject: str, *,
                 device_scope: Optional[str] = None,
                 bound_devices: Optional[Sequence[str]] = None,
                 groups: Optional[Any] = None,
                 list_type: Optional[str] = None,
                 modality: Optional[str] = None,
                 card_slot: Optional[str] = None,
                 new_device_id: Optional[str] = None,
                 make_admin: Optional[bool] = None,
                 login_modalities: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    subj = str(subject or '').strip()
    actor = str(actor or '').strip()
    if not subj:
        raise OpError('缺少姓名', 400)

    # 权限细分
    only_dev_scope_for_self = (
        actor == subj and groups is None and list_type is None and make_admin is None
        and login_modalities is None and new_device_id is None
    )
    if only_dev_scope_for_self:
        can_manage_target(ctx, actor, subj, allow_self=True, action_label='修改设备范围')
    else:
        if make_admin is not None or login_modalities is not None:
            if actor != 'admin':
                raise OpError('只有内置超级管理员 admin 可以授予/撤销管理员角色或调整登录钥匙', 403)
            can_manage_target(ctx, actor, subj, allow_self=False, action_label='调整管理员角色')
        elif actor == subj:
            # 本人只能改自己设备范围（上面已覆盖），其他自改组/名单/新来源全部拒绝
            raise OpError('不能自行修改本人的分组、名单类型或角色，请由其他管理员操作', 403)
        else:
            can_manage_target(ctx, actor, subj, allow_self=False, action_label='修改归属/名单')

    if subj == 'admin' and list_type is not None and str(list_type).lower() == 'black':
        raise OpError('内置超级管理员 admin 不可加入黑名单', 400)
    if subj == 'admin' and (make_admin is not None or login_modalities is not None):
        raise OpError('内置超级管理员 admin 的角色与登录钥匙固定为默认三种，不支持裁剪或授予变更', 400)

    lt_norm: Optional[str] = None
    if list_type is not None:
        lt = str(list_type).strip().lower()
        if lt in ('white', '白名单'):
            lt_norm = 'white'
        elif lt in ('black', '黑名单'):
            lt_norm = 'black'
        else:
            raise OpError('名单类型只能是 white（白名单）或 black（黑名单）', 400)

    new_scope = normalize_scope(device_scope) if device_scope is not None else None
    if new_scope == DEVICES_SCOPE and bound_devices is None:
        # 未传 bound_devices 时沿用当前已有范围（如果已有）；否则报错
        raise OpError('选择「指定设备使用」时必须勾选至少一个目标设备（或 Web 后台 WEB）', 400)
    norm_bound: Optional[List[str]] = None
    if bound_devices is not None:
        raw_b = [b for b in normalize_bound_devices(bound_devices)]
        norm_bound = [WEB_DEVICE_ID if b.upper() == WEB_DEVICE_ID else ctx.canonical_device(b) for b in raw_b]
        if new_scope == DEVICES_SCOPE and not norm_bound:
            raise OpError('指定设备列表不能为空', 400)

    groups_norm = _norm_groups_input(groups) if groups is not None else None
    mod_key = _norm_key_mod(modality) if modality else None
    sm = _store_mod(mod_key) if mod_key else None

    # NFC 卡改范围专用路径（走 nfc.update_nfc_card_scope，自带加密写回，再补 outbox）
    if mod_key == 'nfc' or (card_slot and not modality):
        return _update_nfc_scope_op(ctx, actor, subj, card_slot or '', device_scope, bound_devices)

    outbox_items: List[Dict[str, Any]] = []
    face_after: List[Tuple[str, dict]] = []  # (dev, face_item_payload)
    face_to_delete: List[str] = []
    need_face_mirror_align = False
    was_admin = is_admin_subject(ctx, subj)
    cur_ep = admin_security.get_auth_epoch(ctx.base_dir, subj)

    with _bio_tx(ctx) as conn:
        if sm:
            sql = 'SELECT id, device_id, backend, template FROM bio_templates WHERE subject=? AND modality=?'
            args: List[Any] = [subj, sm]
            rows = conn.execute(sql, tuple(args)).fetchall()
            if not rows:
                raise OpError(f'未找到该人员的{MOD_LABELS_CN.get(sm, sm)}特征模板', 404)
        else:
            rows = conn.execute(
                'SELECT id, device_id, backend, template FROM bio_templates WHERE subject=? AND modality=?',
                (subj, 'face')).fetchall()

        cur_groups = groups_norm if groups_norm is not None else _cur_subject_groups(ctx, subj)
        cur_lt = lt_norm if lt_norm is not None else _cur_subject_list_type(ctx, subj)
        changed_meta_keys = (groups_norm is not None or lt_norm is not None)
        if subj == 'admin':
            final_is_admin = True
        elif (lt_norm == 'black' and (was_admin or make_admin is True)) or make_admin is False:
            final_is_admin = False
        elif make_admin is True:
            final_is_admin = True
        else:
            final_is_admin = was_admin
        target_is_admin_flag = bool(final_is_admin and cur_lt != 'black')

        # 纯 NFC/声纹人员无 face 行但允许改 groups/list_type（落到 bio_subject_meta）；
        # 若 mod 未指定且仅改 groups/list_type，不强制要求 face 模板存在！
        if sm and not rows:
            raise OpError(f'未找到该人员的{MOD_LABELS_CN.get(sm, sm)}特征模板', 404)

        updated_any = False
        first_face_t: Optional[BioTemplate] = None
        first_face_scope = (GLOBAL_SCOPE, [])
        for r in rows:
            rd, rbe = str(r['device_id']), str(r['backend'])
            target_dev = rd
            t = _dec_row_template(ctx, r)
            m = dict(t.meta or {})
            if new_scope is not None:
                sc = new_scope
                bd = (norm_bound if norm_bound is not None else m.get('bound_devices') or []) if sc == DEVICES_SCOPE else []
            elif bound_devices is not None:
                sc, old_bd = scope_from_meta(m)
                sc_use = DEVICES_SCOPE if norm_bound else GLOBAL_SCOPE
                sc = sc_use
                bd = norm_bound or []
            else:
                sc, bd = scope_from_meta(m)
            m = apply_scope_to_meta(m, sc, bd)
            if t.modality == 'face':
                m['is_admin'] = target_is_admin_flag
            t.meta = m
            if new_device_id and not sm == 'face':
                cand = str(new_device_id).strip()
                if cand and cand != rd:
                    target_dev = cand
            if target_dev != rd:
                # 先检查目标来源设备是否已有同模态模板，拒绝静默覆盖他人/其他来源行
                dup = conn.execute(
                    'SELECT id FROM bio_templates WHERE subject=? AND modality=? AND device_id=? AND backend=? LIMIT 1',
                    (subj, sm or t.modality, target_dev, rbe)).fetchone()
                if dup is not None and int(dup['id']) != int(r['id']):
                    raise OpError('目标来源设备已存在同模态模板，拒绝静默覆盖；请先删除目标来源旧模板或改用其他来源标识', 409)
            ctx.store.save(subj, t, device_id=target_dev, replace_lower_quality=False,
                           backend=rbe, conn=conn)
            if target_dev != rd:
                # 本地同步删除旧来源行（原实现只 INSERT 新行不 DELETE 旧行，而 outbox 发了 delete+upsert，
                # 会导致云端只剩新行、边缘残留新旧两行，云边库永久分叉）
                conn.execute('DELETE FROM bio_templates WHERE id=? AND device_id=?', (int(r['id']), rd))
                outbox_items.append(make_item(f'tmpl:{subj}|{sm or t.modality}|{rd}|{rbe}', 'template', 'delete', subj, {
                    'subject': subj, 'modality': sm or t.modality, 'device_id': rd, 'backend': rbe}))
            outbox_items.append(_template_upsert_item(subj, t, target_dev, rbe))
            updated_any = True
            if t.modality == 'face':
                first_face_t = first_face_t or t
                first_face_scope = scope_from_meta(t.meta)
                need_face_mirror_align = True

        if changed_meta_keys:
            conn.execute(
                'INSERT INTO bio_subject_meta (subject, groups, list_type, updated_at) VALUES (?,?,?,?) '
                'ON CONFLICT(subject) DO UPDATE SET groups=excluded.groups, list_type=excluded.list_type, updated_at=excluded.updated_at',
                (subj, cur_groups, cur_lt, time.time()),
            )
            id_fields = {}
            try:
                id_fields = identity.subject_meta_fields_conn(conn, subj)
            except Exception:
                id_fields = {}
            outbox_items.append(make_item(f'subj_meta:{subj}', 'subject_meta', 'set', subj, {
                'subject': subj, 'groups': cur_groups, 'list_type': cur_lt, **id_fields}))
            # faces 表 groups/list_type 立即对齐
            for f in _face_rows_for(ctx, subj):
                d = str(f.get('device_id') or 'admin')
                outbox_items.append(make_item(f'face:{subj}|{d}', 'face', 'upsert', subj, {
                    'name': subj, 'device_id': d,
                    'embedding_json': json.dumps([float(x) for x in _face_emb_from_db(ctx, subj, d)]),
                    'groups': cur_groups, 'list_type': cur_lt, 'metadata': _safe_meta_dict(f.get('metadata')),
                }))

        if need_face_mirror_align and first_face_t is not None:
            is_adm_flag = target_is_admin_flag
            sync_face_items = _face_sync_items_for_scope(
                ctx, subj, first_face_scope[0], first_face_scope[1],
                cur_groups, cur_lt, first_face_t, is_adm_flag)
            outbox_items.extend(sync_face_items)
            # 收集本地镜像对齐清单（与 _face_sync_items_for_scope 完全同源）
            desired_devs = _desired_face_mirror_devices(ctx, first_face_scope[0], first_face_scope[1])
            old_devs = {str(f.get('device_id') or 'admin') for f in _face_rows_for(ctx, subj)}
            face_to_delete = sorted(old_devs - desired_devs)
            for d in sorted(desired_devs):
                md = {'is_admin': bool(is_adm_flag and cur_lt != 'black'), 'device_scope': first_face_scope[0]}
                if first_face_scope[0] == DEVICES_SCOPE:
                    md['bound_devices'] = list(first_face_scope[1])
                face_after.append((d, {'groups': cur_groups, 'list_type': cur_lt, 'metadata': md}))

        # 角色与登录钥匙处理：
        # - 撤职（make_admin=False）或加入黑名单：销毁密码、epoch 精确推进到 cur_ep+1（本地与 outbox 完全一致）；
        # - 新授予管理员（此前非在职角色管理员）：清空残留旧密码、epoch 精确推进到 cur_ep+1（旧密码绝不复活）；
        # - 在职管理员保存登录钥匙 / 重复保存角色授权 / 改分组名单：绝不销毁密码、绝不递增 epoch，
        #   被移除的登录钥匙由 session_matches_subject 的 login_modality_revoked 精确清退对应会话。
        role_action: Optional[Tuple[str, Any]] = None
        target_ep: Optional[int] = None
        to_black = (lt_norm == 'black')
        want_revoke = (
            (lt_norm == 'black' and was_admin and subj != 'admin') or
            (make_admin is False and subj != 'admin')
        )
        want_role_set = (
            (make_admin is True and subj != 'admin' and lt_norm != 'black') or
            (login_modalities is not None and make_admin is not True and subj != 'admin' and lt_norm != 'black')
        )
        if want_revoke:
            target_ep = int(cur_ep) + 1
            role_action = ('revoke', (to_black, target_ep))
            outbox_items.append(make_item(f'role:{subj}', 'role', 'revoke', subj, {'epoch': target_ep}))
            outbox_items.append(make_item(f'pass:{subj}', 'password', 'clear', subj, {'epoch': target_ep}))
        elif want_role_set:
            is_save_keys_only = (login_modalities is not None and make_admin is not True)
            if is_save_keys_only and not was_admin:
                raise OpError('目标当前不是管理员，请先授予管理员角色', 400)
            if is_save_keys_only and lt_norm == 'black':
                raise OpError('黑名单人员不能配置管理员登录钥匙', 400)
            if login_modalities is None:
                # 未显式传钥匙列表（如纯 make_admin=True 授权按钮）：按库里已录入且可用的模板自动挑选
                lm = []
                for cand_k in ('face', 'voice_challenge', 'signature'):
                    if _sim_key_survives(ctx, conn, subj, cand_k, {}):
                        lm.append(cand_k)
            else:
                raw_in = [str(x or '').strip() for x in login_modalities]
                raw_non_empty = [x for x in raw_in if x]
                lm = normalize_login_modalities(login_modalities)
                if raw_non_empty and not lm:
                    raise OpError('所选登录钥匙不受支持（仅支持人脸、声纹口令、签名；NFC 不可作 Web 登录钥匙）', 400)
            for k in lm:
                if not _sim_key_survives(ctx, conn, subj, k, {}):
                    raise OpError(
                        f'所选登录钥匙「{MOD_LABELS_CN.get(k, k)}」尚未录入对应特征或已不可用，请勾选已录入的钥匙', 409)
            if not lm and not _has_usable_password(ctx, subj):
                raise OpError('管理员至少需要保留一种登录方式（人脸 / 声纹口令 / 签名，或已设置的管理员密码）；当前无可用密码，不能清空全部生物钥匙', 409)
            new_grant = not was_admin
            target_ep = (int(cur_ep) + 1) if new_grant else int(cur_ep)
            role_action = ('set', (lm, cur_groups, cur_lt, new_grant, target_ep))
            extra_set = _role_extra(admin_roles.get_role(ctx.base_dir, subj))
            extra_set.update({'groups': cur_groups, 'list_type': cur_lt})
            outbox_items.append(make_item(f'role:{subj}', 'role', 'set', subj, {
                'login_modalities': lm, 'extra': extra_set,
                'epoch': target_ep}))
            if new_grant:
                # 新授职必须物理清除旧密码（本地与云端 post-action epoch 都是 target_ep，精确一致）
                outbox_items.append(make_item(f'pass:{subj}', 'password', 'clear', subj, {
                    'epoch': target_ep}))
        elif admin_roles.get_role(ctx.base_dir, subj) is not None and (changed_meta_keys or new_scope is not None):
            role_now = admin_roles.get_role(ctx.base_dir, subj)
            extra_now = _role_extra(role_now)
            extra_now.update({'groups': cur_groups, 'list_type': cur_lt})
            outbox_items.append(make_item(f'role:{subj}', 'role', 'set', subj, {
                'login_modalities': list(role_now.get('login_modalities') or []),
                'extra': extra_now, 'epoch': cur_ep}))

        write_items_in_conn(conn, outbox_items)

    # 提交后执行外部文件与人脸镜像变更
    if role_action is not None and role_action[0] == 'revoke':
        to_black, ep = role_action[1]
        admin_security.clear_password(ctx.base_dir, subj, bump=True, min_epoch=ep, exact=True)
        admin_roles.remove_role(ctx.base_dir, subj)
        admin_security.mark_revoked(ctx.base_dir, subj,
                                    reason='blacklist' if to_black else 'demote_admin',
                                    min_epoch=ep, exact=True)
        _safe_clear_face_admin_flag(ctx, subj)
        ctx.audit(actor, 'admin_revoke', subj, '撤销管理员并立即销毁密码与全部旧会话' + ('，加入黑名单' if to_black else ''))
    elif role_action is not None and role_action[0] == 'set':
        lm, g_s, lt_s, new_grant, ep = role_action[1]
        extra_local = _role_extra(admin_roles.get_role(ctx.base_dir, subj))
        extra_local.update({'groups': g_s, 'list_type': lt_s})
        admin_roles.set_role(ctx.base_dir, subj, lm,
                             extra=extra_local, allow_empty=True)
        admin_security.clear_revoked(ctx.base_dir, subj)
        if new_grant:
            # 新授管理员绝不恢复旧密码：epoch 已在事务内通过 outbox 精确设为 ep，本地同步精确对齐
            admin_security.clear_password(ctx.base_dir, subj, bump=True, min_epoch=ep, exact=True)
            ctx.audit(actor, 'admin_grant', subj, f'授予管理员角色（登录钥匙 {lm}），历史密码已销毁需重新设置')
        else:
            # 在职保存登录钥匙：密码原样保留，不递增 epoch；被移除钥匙的会话由 login_modality_revoked 精确清退
            ctx.audit(actor, 'admin_keys_update', subj, f'更新管理员登录钥匙为 {lm}（密码保持不变）')

    for d in face_to_delete:
        _delete_face_device_mirror(ctx, subj, d)
    for d, meta_pack in face_after:
        if first_face_t is not None:
            _mirror_face_from_template(ctx, subj, first_face_t, d, meta_pack['groups'],
                                       meta_pack['list_type'], meta_pack['metadata'])
    if changed_meta_keys:
        _update_face_meta_mirror(ctx, subj, groups=cur_groups, list_type=cur_lt)

    parts = []
    if new_scope is not None or bound_devices is not None:
        parts.append(f'设备范围已设为「{"全局可用" if (new_scope or GLOBAL_SCOPE) != DEVICES_SCOPE else "指定设备"}」')
    if groups_norm is not None:
        parts.append(f'分组改为 {cur_groups}')
    if lt_norm is not None:
        parts.append('已加入黑名单' if lt_norm == 'black' else '已改为白名单')
    if new_device_id and sm and sm != 'face':
        parts.append(f'来源设备改为 {new_device_id}')
    if role_action is not None and role_action[0] == 'set':
        parts.append('已授予管理员角色' if role_action[1][3] else '登录钥匙已更新（密码不变）')
    elif role_action is not None and role_action[0] == 'revoke':
        parts.append('已撤销管理员角色与密码')
    ctx.audit(actor, 'feature_scope_update', subj, '；'.join(parts) or '修改归属范围')
    return {'ok': True, 'subject': subj,
            'device_scope': (new_scope if new_scope is not None else None),
            'groups': (cur_groups if groups_norm is not None else None),
            'list_type': lt_norm, 'message': f'{subj}：' + ('、'.join(parts) if parts else '已更新')}


def _face_emb_from_db(ctx: FeatureContext, subject: str, device_id: str) -> List[float]:
    try:
        db = ctx.db()
        sp = getattr(db, 'sqlite_path', None)
        if sp and os.path.exists(str(sp)):
            c = sqlite3.connect(str(sp), timeout=5.0)
            try:
                r = c.execute('SELECT embedding FROM faces WHERE user_name=? AND device_id=?',
                              (subject, device_id)).fetchone()
                if r and r[0]:
                    import numpy as np
                    return [float(x) for x in np.frombuffer(r[0], dtype=np.float32)]
            finally:
                c.close()
        for f in (getattr(db, 'database', None) or {}).get(subject, []) or []:
            if str(f.get('device_id') or 'admin') == device_id and f.get('embedding') is not None:
                import numpy as np
                return [float(x) for x in np.asarray(f['embedding'], dtype=np.float32).reshape(-1)]
    except Exception:
        pass
    return []


def _update_nfc_scope_op(ctx: FeatureContext, actor: str, subj: str, card_slot: str,
                         device_scope: Optional[str], bound_devices: Optional[Sequence[str]]) -> Dict[str, Any]:
    can_manage_target(ctx, actor, subj, allow_self=True, action_label='修改 NFC 使用范围')
    cards = nfc_mod.list_nfc_cards(ctx.store, subj)
    slot = str(card_slot or '').strip()
    if not slot and len(cards) == 1:
        slot = cards[0]['device_id']
    if not slot.startswith('nfc_') and slot:
        try:
            slot = nfc_mod.card_slot_device_id(nfc_mod.normalize_uid(slot))
        except Exception:
            pass
    cur = next((c for c in cards if c['device_id'] == slot), None)
    if cur is None:
        raise OpError('未找到该人员的对应 NFC 卡绑定', 404)
    sc_use = normalize_scope(device_scope) if device_scope is not None else cur['device_scope']
    bd_use = ([WEB_DEVICE_ID if str(b).upper() == WEB_DEVICE_ID else ctx.canonical_device(b)
               for b in normalize_bound_devices(bound_devices or cur['bound_devices'])]
              if bound_devices is not None else cur['bound_devices'])
    try:
        res = nfc_mod.update_nfc_card_scope(ctx.store, subj, slot, sc_use, bd_use)
    except (ValueError, LookupError) as exc:
        raise OpError(str(exc), 404 if isinstance(exc, LookupError) else 400) from exc
    t = res['template']
    be = str(res.get('backend') or 'model')
    record_items_safe(ctx, [_template_upsert_item(subj, t, slot, be)])
    ctx.audit(actor, 'nfc_scope_update', subj, f'修改 NFC 卡范围 {slot} -> {sc_use} {bd_use}')
    return {'ok': True, 'subject': subj, 'device_scope': sc_use,
            'message': f'{subj} 的 NFC 卡使用范围已更新为「{"全局可用" if sc_use != DEVICES_SCOPE else "指定设备"}」'}


def record_items_safe(ctx: FeatureContext, items: List[Dict[str, Any]]) -> None:
    if not items:
        return
    st = getattr(ctx, 'store', None)
    if st is None:
        try:
            st = BioTemplateStore(str(Path(ctx.dd_dir) / 'biometrics.db'), config_manager=ctx.config_manager)
            ctx.store = st
            ensure_sync_schema(st)
        except Exception:
            return
    from web_admin.feature_sync import record_items
    record_items(st, items)


# ---------------------------------------------------------------------------
# NFC 解绑与绑定
# ---------------------------------------------------------------------------
def _unbind_nfc_slots(ctx: FeatureContext, actor: str, subj: str, slots: Sequence[str],
                      reason: str = '手动解绑') -> Dict[str, Any]:
    slots_norm = [s for s in slots if s and s.startswith('nfc_')]
    if not slots_norm:
        raise OpError('无效的 NFC 卡槽标识', 400)
    removed_total = 0
    outbox_items: List[Dict[str, Any]] = []
    for slot in slots_norm:
        # 先读 backend 以便生成精确三元组墓碑
        bes = []
        with ctx.store._lock, ctx.store._conn() as conn:
            for r in conn.execute('SELECT backend FROM bio_templates WHERE subject=? AND modality=? AND device_id=?',
                                  (subj, 'nfc', slot)).fetchall():
                bes.append(str(r['backend'] or 'model'))
        n = nfc_mod.delete_nfc_card(ctx.store, ctx.captures, subj, slot)
        if n:
            removed_total += int(n)
            for be in (bes or ['model']):
                outbox_items.append(make_item(f'tmpl:{subj}|nfc|{slot}|{be}', 'template', 'delete', subj, {
                    'subject': subj, 'modality': 'nfc', 'device_id': slot, 'backend': be}))
    if removed_total <= 0:
        raise OpError('未找到该人员的对应 NFC 卡绑定（或卡槽标识无效）', 404)
    record_items_safe(ctx, outbox_items)
    ctx.audit(actor, 'nfc_unbind', subj, f'解绑 NFC 卡 {", ".join(slots_norm)}（{reason}）')
    return {'ok': True, 'removed': removed_total,
            'message': f'已解绑 {removed_total} 张 NFC 卡（一人一卡关系已解除）'}


def unbind_nfc_card(ctx: FeatureContext, actor: str, subject: str, card_device_id: str,
                    *, reason: str = '手动解绑') -> Dict[str, Any]:
    subj = str(subject or '').strip()
    slot = str(card_device_id or '').strip()
    can_manage_target(ctx, actor, subj, allow_self=True, action_label='解绑 NFC 卡')
    if slot and not slot.startswith('nfc_'):
        try:
            slot = nfc_mod.card_slot_device_id(nfc_mod.normalize_uid(slot))
        except Exception:
            pass
    if not slot:
        cards = nfc_mod.list_nfc_cards(ctx.store, subj)
        if not cards:
            raise OpError('该人员当前没有绑定的 NFC 卡', 404)
        slot = cards[0]['device_id']
    return _unbind_nfc_slots(ctx, actor, subj, [slot], reason)


def bind_nfc_card(ctx: FeatureContext, actor: str, subject: str, uid: str,
                  *, card_label: str = '', device_scope: str = GLOBAL_SCOPE,
                  bound_devices: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """通过纯卡号绑定 NFC 卡（仅 uid 模式；加密卡仍必须走读卡器接口）。严格执行一人一卡。"""
    subj = str(subject or '').strip()
    uid_s = str(uid or '').strip()
    if not subj or not uid_s:
        raise OpError('姓名与卡号均不能为空', 400)
    can_manage_target(ctx, actor, subj, allow_self=True, action_label='绑定 NFC 卡')

    from biometrics.mfa import sample_from_payload_for_factor
    sample = sample_from_payload_for_factor('nfc', {'uid': uid_s, 'label': card_label})
    if sample is None:
        raise OpError('缺少有效 NFC 卡号（需为非全零的 4~10 字节十六进制）', 400)
    uid_hex = str(sample.data.get('uid') or '').strip()
    slot = nfc_mod.card_slot_device_id(uid_hex)
    # 绑定前记录本人旧卡槽位（用于生成旧卡精确删除墓碑）
    before_slots = [c['device_id'] for c in nfc_mod.list_nfc_cards(ctx.store, subj)]
    norm_bd = [WEB_DEVICE_ID if str(b).upper() == WEB_DEVICE_ID else ctx.canonical_device(b)
               for b in normalize_bound_devices(bound_devices or [])]
    out = nfc_mod.enroll_nfc_card(
        ctx.store, ctx.captures, subj, [sample],
        json.dumps({'uid': uid_hex, 'source': 'feature_ops'}, ensure_ascii=False).encode('utf-8'),
        card_label=str(card_label or '').strip()[:40],
        capture_meta={'source': 'feature_ops', 'operator': str(actor)},
        require_capture=True, security_mode='uid',
        device_scope=normalize_scope(device_scope), bound_devices=norm_bd,
    )
    if not out.get('ok'):
        raise OpError(str(out.get('error') or 'NFC 绑定失败'), int(out.get('code') or 400))

    # 收集同步项：新卡 upsert + 本次被替换注销的旧卡精确墓碑
    entry = ctx.store.get_entry(subj, 'nfc', device_id=slot)
    items: List[Dict[str, Any]] = []
    if entry is not None:
        items.append(_template_upsert_item(subj, entry.template, slot, entry.backend or 'model'))
    for old_s in before_slots:
        if old_s != slot:
            items.append(make_item(f'tmpl:{subj}|nfc|{old_s}|model', 'template', 'delete', subj, {
                'subject': subj, 'modality': 'nfc', 'device_id': old_s, 'backend': 'model'}))
    record_items_safe(ctx, items)
    replaced_count = int((out.get('detail') or {}).get('replaced_count') or 0)
    ctx.audit(actor, 'nfc_bind', subj, f'绑定 NFC 卡（一人一卡，替换注销旧卡 {replaced_count} 张）')
    payload = dict(out.get('payload') or {'status': 'ok', 'data': out['result'].to_dict()})
    payload['replaced_count'] = replaced_count
    return payload


def bind_nfc_card_direct(ctx: FeatureContext, actor: str, subject: str, samples: list,
                         raw_source: bytes, **kwargs: Any) -> Dict[str, Any]:
    """供读卡器现场读卡（含扇区加密卡）直接调用底层 ``nfc_mod.enroll_nfc_card``，并在成功后统一同步与审计。"""
    before_rows: List[Tuple[str, str]] = []
    with ctx.store._lock, ctx.store._conn() as conn_pre:
        for r_pre in conn_pre.execute(
                "SELECT device_id, backend FROM bio_templates WHERE subject=? AND modality='nfc'",
                (subject,)).fetchall():
            before_rows.append((str(r_pre['device_id']), str(r_pre['backend'] or 'model')))
    out = nfc_mod.enroll_nfc_card(ctx.store, ctx.captures, subject, samples, raw_source, **kwargs)
    if out.get('ok'):
        slot = str((out.get('detail') or {}).get('card_slot') or '')
        items: List[Dict[str, Any]] = []
        if slot:
            e = ctx.store.get_entry(subject, 'nfc', device_id=slot)
            if e is not None:
                items.append(_template_upsert_item(subject, e.template, slot, e.backend or 'model'))
            for old_s, old_be in before_rows:
                if old_s and old_s != slot:
                    items.append(make_item(f'tmpl:{subject}|nfc|{old_s}|{old_be}', 'template', 'delete', subject, {
                        'subject': subject, 'modality': 'nfc', 'device_id': old_s, 'backend': old_be}))
        record_items_safe(ctx, items)
    return out


# ---------------------------------------------------------------------------
# 样本回滚（真正写回 bio_templates）与版本删除、详情
# ---------------------------------------------------------------------------
def rollback_capture(ctx: FeatureContext, actor: str, subject: str, modality: str,
                     device_id: str, version: Optional[int] = None) -> Dict[str, Any]:
    subj = str(subject or '').strip()
    key_m = _norm_key_mod(modality)
    sm = _store_mod(key_m)
    dev = str(device_id or '').strip()
    if not subj or not sm or not dev:
        raise OpError('缺少姓名、模态或来源设备 device_id', 400)
    can_manage_target(ctx, actor, subj, allow_self=True, action_label='回滚样本')
    _prev_cap = ctx.captures.active_version(subj, sm, dev)
    try:
        if version is not None and str(version) != '':
            cap = ctx.captures.activate_version(subj, sm, dev, int(version))
        else:
            cap = ctx.captures.rollback(subj, sm, dev)
    except ValueError as exc:
        raise OpError(str(exc), 404) from exc

    cur_entry = ctx.store.get_entry(subj, sm, device_id=dev)
    backend = (cur_entry.backend if cur_entry else '') or str((cap.template.meta or {}).get('backend') or 'model')
    cur_meta = (cur_entry.template.meta if cur_entry else {}) or {}
    scope_m, bound_m = scope_from_meta(cur_meta or (cap.template.meta or {}))
    new_t = cap.template
    # 保留原有角色标志与范围元数据
    merged_meta = dict(new_t.meta or {})
    for k in ('is_admin', 'info_template'):
        if k in cur_meta and k not in merged_meta:
            merged_meta[k] = cur_meta[k]
    new_t.meta = apply_scope_to_meta(merged_meta, scope_m, bound_m)

    try:
        face_mirror: Optional[Tuple[str, str, str, dict]] = None
        with _bio_tx(ctx) as conn:
            ctx.store.save(subj, new_t, device_id=dev, replace_lower_quality=False,
                           backend=backend, conn=conn)
            items = [_template_upsert_item(subj, new_t, dev, backend)]
            if sm == 'face':
                cur_groups = _cur_subject_groups(ctx, subj)
                cur_lt = _cur_subject_list_type(ctx, subj)
                if scope_m != DEVICES_SCOPE:
                    md = 'admin'
                else:
                    non_web = [b for b in bound_m if str(b).upper() != WEB_DEVICE_ID]
                    md = ctx.canonical_device(non_web[0]) if non_web else dev
                if md.upper() != WEB_DEVICE_ID:
                    md_meta = {'is_admin': bool(is_admin_subject(ctx, subj) and cur_lt != 'black'),
                               'device_scope': scope_m}
                    if scope_m == DEVICES_SCOPE:
                        md_meta['bound_devices'] = list(bound_m)
                    face_mirror = (md, cur_groups, cur_lt, md_meta)
                    items.append(make_item(f'face:{subj}|{md}', 'face', 'upsert', subj, {
                        'name': subj, 'device_id': md,
                        'embedding_json': json.dumps([float(x) for x in (new_t.arrays.get('embedding') if new_t.arrays.get('embedding') is not None else [])]),
                        'groups': cur_groups, 'list_type': cur_lt, 'metadata': md_meta}))
            items.append(make_item(f'capact:{subj}:{sm}:{dev}:{time.time_ns()}', 'capture', 'apply', subj, {
                'op': 'set_active', 'subject': subj, 'modality': sm, 'device_id': dev,
                'version': int(cap.version)}))
            write_items_in_conn(conn, items)

    except Exception:
        if _prev_cap is not None:
            try:
                ctx.captures.activate_version(subj, sm, dev, int(_prev_cap.version))
            except Exception:
                pass
        raise

    if face_mirror is not None:
        _mirror_face_from_template(ctx, subj, new_t, face_mirror[0], face_mirror[1],
                                   face_mirror[2], face_mirror[3])
    ctx.audit(actor, 'capture_rollback', subj,
              f'回滚{MOD_LABELS_CN.get(key_m, key_m)}样本到历史版本（来源 {dev}）并写回生效模板库')
    return {'ok': True, 'version': int(cap.version), 'active': True,
            'data': cap.to_dict(),
            'message': f'已切换生效版本到 v{int(cap.version)} 并立即写回比对模板库'}


def delete_capture_version(ctx: FeatureContext, actor: str, subject: str, modality: str,
                           device_id: str, version: int) -> Dict[str, Any]:
    subj = str(subject or '').strip()
    key_m = _norm_key_mod(modality)
    sm = _store_mod(key_m)
    dev = str(device_id or '').strip()
    ver = int(version)
    if not subj or not sm or not dev:
        raise OpError('缺少姓名、模态或来源设备 device_id', 400)
    can_manage_target(ctx, actor, subj, allow_self=True, action_label='删除样本版本')
    try:
        info = ctx.captures.delete_version(subj, sm, dev, ver)
    except ValueError as exc:
        raise OpError(str(exc), 409) from exc

    cap = ctx.captures.active_version(subj, sm, dev)
    with _bio_tx(ctx) as conn:
        items: List[Dict[str, Any]] = []
        if cap is not None and cap.template is not None:
            cur_entry = ctx.store.get_entry(subj, sm, device_id=dev)
            backend = (cur_entry.backend if cur_entry else '') or str((cap.template.meta or {}).get('backend') or 'model')
            t = cap.template
            if cur_entry is not None:
                sm_sc, bd_sc = scope_from_meta(cur_entry.template.meta)
                t.meta = apply_scope_to_meta(dict(t.meta or {}), sm_sc, bd_sc)
            ctx.store.save(subj, t, device_id=dev, replace_lower_quality=False, backend=backend, conn=conn)
            items.append(_template_upsert_item(subj, t, dev, backend))
        else:
            rows_be = [str(r['backend']) for r in conn.execute(
                'SELECT backend FROM bio_templates WHERE subject=? AND modality=? AND device_id=?',
                (subj, sm, dev)).fetchall()]
            ctx.store.delete(subj, modality=sm, device_id=dev, conn=conn)
            for be in (rows_be or ['model']):
                items.append(make_item(f'tmpl:{subj}|{sm}|{dev}|{be}', 'template', 'delete', subj, {
                    'subject': subj, 'modality': sm, 'device_id': dev, 'backend': be}))
        items.append(make_item(f'capdel:{subj}:{sm}:{dev}:{time.time_ns()}', 'capture', 'apply', subj, {
            'op': 'delete_version', 'subject': subj, 'modality': sm, 'device_id': dev, 'version': ver,
        }))
        write_items_in_conn(conn, items)

    ctx.audit(actor, 'capture_version_delete', subj,
              f'删除{MOD_LABELS_CN.get(key_m, key_m)}样本版本 v{ver}（来源 {dev}）' +
              (f'，切回版本 v{info["active_capture"].version} 并生效' if info.get('reverted_to_previous') else '（非激活历史版本）'))
    msg = (f'已删除激活版本 v{ver}，自动回退到上一版本 v{info["active_capture"].version} 并生效'
           if info.get('reverted_to_previous') else f'已删除历史版本 v{ver}，当前生效版本不变')
    if sm == 'face' and cap is not None and cap.template is not None:
        cur_groups = _cur_subject_groups(ctx, subj)
        cur_lt = _cur_subject_list_type(ctx, subj)
        sc_f, bd_f = scope_from_meta(cap.template.meta or {})
        if sc_f != DEVICES_SCOPE:
            md_f = 'admin'
        else:
            non_web_f = [b for b in bd_f if str(b).upper() != WEB_DEVICE_ID]
            md_f = ctx.canonical_device(non_web_f[0]) if non_web_f else dev
        if md_f.upper() != WEB_DEVICE_ID:
            md_meta_f = {'is_admin': bool(is_admin_subject(ctx, subj) and cur_lt != 'black'),
                         'device_scope': sc_f}
            if sc_f == DEVICES_SCOPE:
                md_meta_f['bound_devices'] = list(bd_f)
            _mirror_face_from_template(ctx, subj, cap.template, md_f, cur_groups, cur_lt, md_meta_f)
    return {'ok': True, 'deleted_version': ver,
            'active_version': int(cap.version) if cap else None,
            'reverted_to_previous': bool(info.get('reverted_to_previous')),
            'message': msg}


def _get_policy_safe(store: Any, subject: str) -> Optional[dict]:
    try:
        from biometrics.mfa import PolicyStore
        return PolicyStore(store).get(subject)
    except Exception:
        return None


def _available_device_options(ctx: FeatureContext) -> List[Dict[str, Any]]:
    out = [{'device_id': WEB_DEVICE_ID, 'label': 'Web 后台浏览器登录（WEB）'}]
    seen = {WEB_DEVICE_ID}
    db = ctx.db()
    try:
        if db is not None and hasattr(db, 'get_all_devices'):
            for d in (db.get_all_devices() or []):
                did = str((d or {}).get('device_id') or '').strip()
                if did and did not in seen and did != 'admin':
                    seen.add(did)
                    out.append({'device_id': did, 'label': f"{did}（{d.get('location') or d.get('ip_address') or '已登记设备'}）"})
    except Exception:
        pass
    try:
        with ctx.store._lock, ctx.store._conn() as conn:
            for r in conn.execute("SELECT DISTINCT device_id FROM bio_templates WHERE device_id NOT IN ('admin', 'WEB')").fetchall():
                d = str(r[0] or '').strip()
                if d and d not in seen:
                    seen.add(d)
                    out.append({'device_id': d, 'label': f'{d}（特征来源设备）'})
    except Exception:
        pass
    for sec_name in ('Kiosk', 'Sync'):
        try:
            sec = ctx.config_manager.get_section(sec_name) or {}
            d = str(sec.get('device_id') or '').strip()
            if d and d not in seen and d != 'admin':
                seen.add(d)
                out.append({'device_id': d, 'label': f'{d}（本机终端 {sec_name}）'})
        except Exception:
            pass
    return out


def subject_detail(ctx: FeatureContext, actor: str, subject: str) -> Dict[str, Any]:
    subj = str(subject or '').strip()
    if not subj:
        raise OpError('缺少姓名', 400)
    if actor != subj:
        can_manage_target(ctx, actor, subj, allow_self=False, action_label='查看他人详情')

    groups = _cur_subject_groups(ctx, subj)
    lt = _cur_subject_list_type(ctx, subj)
    nfc_cards = nfc_mod.list_nfc_cards(ctx.store, subj)
    has_pwd = _has_usable_password(ctx, subj)
    face_rows = _face_rows_for(ctx, subj)
    face_devs = sorted({str(f.get('device_id') or 'admin') for f in face_rows})

    with ctx.store._lock, ctx.store._conn() as conn:
        rows = conn.execute(
            'SELECT device_id, modality, quality, meta, backend, updated_at FROM bio_templates WHERE subject=? ORDER BY modality, device_id',
            (subj,)).fetchall()
    feats: List[dict] = []
    for r in rows:
        m = str(r['modality'])
        rdev = str(r['device_id'])
        try:
            meta_j = json.loads(r['meta'] or '{}')
        except Exception:
            meta_j = {}
        scope, bound = scope_from_meta(meta_j)
        cap_rows = ctx.captures.list_meta_rows(subj, m, rdev)
        label = MOD_LABELS_CN.get(m, m)
        item = {
            'modality': ('voice_challenge' if m == 'voiceprint' else m),
            'store_modality': m,
            'label': label,
            'device_id': rdev,
            'backend': r['backend'],
            'quality': round(float(r['quality'] or 0), 4),
            'updated_at': float(r['updated_at'] or 0),
            'device_scope': scope,
            'bound_devices': bound,
            'scope_label': '全局（所有设备与 Web 可用）' if scope != DEVICES_SCOPE else (
                '指定设备：' + '、'.join(WEB_DEVICE_ID if b.upper() == WEB_DEVICE_ID else b for b in bound)
                if bound else '指定设备（尚未选择任何设备，暂不可用）'),
            'captures': cap_rows,
            'version_summary': f'{len(cap_rows)} 个样本版本（{sum(1 for c in cap_rows if c["active"])} 个生效）' if cap_rows else '模板已入库（无独立样本存档）',
        }
        if m == 'signature':
            chs = list((meta_j.get('channels') or {}).keys()) or list(meta_j.get('input_types') or [])
            item['signature_channels'] = chs
            item['channel_labels'] = [{'key': c, 'label': CHANNEL_LABELS_CN.get(c, c)} for c in chs]
        elif m == 'face':
            item['face_mirror_devices'] = face_devs
        elif m == 'voiceprint':
            item['is_v2_voice'] = bool(meta_j.get('backend') == 'voice_v2' or meta_j.get('format') or meta_j.get('schema_version'))
            try:
                e = ctx.store.get_entry(subj, 'voiceprint', device_id=rdev, backend=r['backend'])
                item['is_v2_voice'] = bool(e is not None and is_v2_voice_template(e.template))
            except Exception:
                pass
        elif m == 'nfc':
            nc = next((c for c in nfc_cards if c['device_id'] == rdev), None)
            item['nfc_card'] = nc
            if nc:
                item['scope_label'] = ('全局（所有设备可用）' if nc['device_scope'] != DEVICES_SCOPE else
                                      '指定设备：' + '、'.join(nc['bound_devices']))
        feats.append(item)

    # 有样本存档但无模板行的槽位也展示（例如样本刚清理或历史原因）
    all_cap_meta = ctx.captures.list_meta_rows(subj)
    covered_slots = {(i['store_modality'], i['device_id']) for i in feats}
    orphan_caps: List[dict] = []
    seen_cap: set = set()
    for cm in all_cap_meta:
        k = (cm['modality'], cm['device_id'])
        if k in covered_slots or k in seen_cap:
            continue
        seen_cap.add(k)
        same = [x for x in all_cap_meta if (x['modality'], x['device_id']) == k]
        orphan_caps.append({
            'modality': cm['modality'], 'device_id': cm['device_id'],
            'label': MOD_LABELS_CN.get(cm['modality'], cm['modality']) + '（仅样本存档）',
            'captures': same, 'orphan': True,
        })

    can_set_pwd = (subj in ('admin',) or is_admin_subject(ctx, subj)) and (actor == subj or actor == 'admin')
    can_whole_del = (actor != subj and subj != 'admin' and (
        actor == 'admin' or (is_admin_subject(ctx, actor) and not is_admin_subject(ctx, subj))))
    return {
        'ok': True, 'subject': subj,
        'name': identity.get_person(ctx.store, subj)['display_name'] if subj != 'admin' else 'admin',
        'display_name': identity.get_person(ctx.store, subj)['display_name'] if subj != 'admin' else 'admin',
        'reg_no': identity.get_person(ctx.store, subj)['reg_no'] if subj != 'admin' else '',
        'login_account': identity.get_person(ctx.store, subj)['login_account'] if subj != 'admin' else '',
        'is_admin': is_admin_subject(ctx, subj),
        'is_builtin_admin': subj == 'admin',
        'is_blacklisted': lt == 'black' or is_blacklisted(ctx, subj),
        'is_revoked': bool(admin_security.is_revoked(ctx.base_dir, subj)),
        'auth_epoch': admin_security.get_auth_epoch(ctx.base_dir, subj),
        'login_modalities': _current_login_keys(ctx, subj),
        'has_password': has_pwd,
        'groups': [] if groups in ('all', '') else groups.split(','),
        'list_type': lt,
        'face_mirror_devices': face_devs,
        'nfc_cards': nfc_cards,
        'features': feats + orphan_caps,
        'policy': _get_policy_safe(ctx.store, subj),
        'available_devices': _available_device_options(ctx),
        'permissions': {
            'can_whole_delete': can_whole_del,
            'can_set_password': can_set_pwd,
            'can_manage_role': (actor == 'admin' and subj != 'admin'),
        },
    }


# ---------------------------------------------------------------------------
# 管理员密码生命周期
# ---------------------------------------------------------------------------
def _safe_meta_dict(val: Any) -> dict:
    if isinstance(val, dict):
        return dict(val)
    if isinstance(val, str) and val.strip():
        try:
            j = json.loads(val)
            return dict(j) if isinstance(j, dict) else {}
        except Exception:
            return {}
    return {}


def set_admin_password(ctx: FeatureContext, actor: str, subject: str, password: str) -> Dict[str, Any]:
    subj = str(subject or '').strip()
    actor = str(actor or '').strip()
    if not subj:
        raise OpError('请指定管理员账号', 400)
    if not is_admin_subject(ctx, subj):
        raise OpError('只有管理员账号才能设置后台登录密码', 400)
    if not (actor == subj or actor == 'admin'):
        raise OpError('权限不足：仅本人或超级管理员 admin 可设置该管理员密码', 403)
    try:
        new_epoch = admin_security.set_password(ctx.base_dir, subj, str(password or ''))
    except ValueError as exc:
        raise OpError(str(exc), 400) from exc

    # 内置 admin 同步 config.ini token 哈希与内存配置（其他管理员密码仅存 admin_security 凭据库，不改系统 Bearer）
    if subj == 'admin':
        stored_h = admin_security.get_stored_password_hash(ctx.base_dir, 'admin', ctx.config_manager)
        try:
            admin_security.save_admin_web_token(ctx.config_manager, stored_h)
        except Exception as exc:
            logger.warning('同步 WebAdmin token 配置失败（凭据库已生效）：%s', exc)
        try:
            admin_security.sync_admin_token_runtime(stored_h)
        except Exception:
            pass

    stored_h = admin_security.get_stored_password_hash(ctx.base_dir, subj, ctx.config_manager)
    record_items_safe(ctx, [make_item(f'pass:{subj}', 'password', 'set', subj, {
        'hash': stored_h, 'epoch': new_epoch})])
    ctx.audit(actor, 'password_set', subj, '设置/修改管理员登录密码（旧密码与其他会话已失效）')
    return {'ok': True, 'epoch': int(new_epoch),
            'message': '登录密码已设置/更新；该账号其他已登录会话已被强制下线'}


def clear_admin_password(ctx: FeatureContext, actor: str, subject: str) -> Dict[str, Any]:
    subj = str(subject or '').strip()
    if not is_admin_subject(ctx, subj):
        raise OpError('目标不是管理员', 400)
    if actor != subj and actor != 'admin':
        raise OpError('权限不足：仅本人或超级管理员 admin 可清空该管理员密码', 403)
    new_epoch = admin_security.clear_password(ctx.base_dir, subj, bump=True)
    if subj == 'admin':
        try:
            admin_security.save_admin_web_token(ctx.config_manager, '')
        except Exception:
            pass
        try:
            admin_security.sync_admin_token_runtime('')
        except Exception:
            pass
    record_items_safe(ctx, [make_item(f'pass:{subj}', 'password', 'clear', subj, {'epoch': new_epoch})])
    ctx.audit(actor, 'password_clear', subj, '清空管理员登录密码')
    return {'ok': True, 'epoch': int(new_epoch), 'message': '已清空登录密码（重新设置后密码登录才会恢复）'}


def _credentials_hash_only(ctx: FeatureContext, subject: str) -> str:
    try:
        conn = sqlite3.connect(str(admin_security._db_path(ctx.base_dir)), timeout=3.0)
        try:
            r = conn.execute('SELECT password_hash FROM credentials WHERE subject=?', (subject,)).fetchone()
            return str(r[0] or '') if r else ''
        finally:
            conn.close()
    except Exception:
        return ''


def _verify_hash(password: str, stored_hash: str, ctx: FeatureContext) -> Tuple[bool, Optional[str]]:
    try:
        app_module = _active_web_app_module()
        salt = app_module.app.config.get('ADMIN_SALT') or ''
        try:
            res = app_module.verify_password(password, stored_hash, salt)
        except TypeError:
            res = app_module.verify_password(password, stored_hash)
        if isinstance(res, tuple):
            return bool(res[0]), res[1]
        return bool(res), None
    except Exception:
        ok = admin_security.verify_password(password, stored_hash)
        return bool(ok), (admin_security.hash_password(password) if ok else None)


def authenticate_password(ctx: FeatureContext, username: str, password: str) -> Tuple[Optional[str], Optional[str]]:
    """供 ``/login`` 密码分支调用。返回 ``(登录主体名或 None, 透明升级后的新哈希或 None)``。"""
    name = str(username or '').strip() or 'admin'
    pwd = str(password or '')
    if not pwd:
        return None, None
    try:
        extra = set()
        try:
            extra |= set((ctx.db().database or {}).keys())
        except Exception:
            pass
        try:
            extra |= set((admin_roles.load_roles(ctx.base_dir) or {}).keys())
        except Exception:
            pass
        try:
            id_store = ctx.store
        except Exception:
            id_store = None
        if id_store is None:
            id_store = identity.SqliteIdentityStore(os.path.join(ctx.base_dir, 'dd', 'biometrics.db'))
        identity.migrate_identity(id_store, extra_subjects=extra)
    except Exception as exc:
        logger.warning('身份注册表迁移检查失败: %s', exc)
    if name != 'admin':
        resolved = ''
        try:
            id_store2 = ctx.store
        except Exception:
            id_store2 = None
        if id_store2 is None:
            id_store2 = identity.SqliteIdentityStore(os.path.join(ctx.base_dir, 'dd', 'biometrics.db'))
        try:
            resolved = identity.resolve_login_identifier(id_store2, name)
        except Exception:
            resolved = ''
        if not resolved:
            return None, None
        name = resolved
    if not is_admin_subject(ctx, name) or is_blacklisted(ctx, name):
        return None, None
    if name != 'admin' and admin_security.is_revoked(ctx.base_dir, name):
        return None, None

    if name == 'admin':
        stored_cred = _credentials_hash_only(ctx, 'admin')
        cfg_tok = str((ctx.config_manager.get_web_admin_config() or {}).get('token') or '').strip()
        app_module = _active_web_app_module()
        raw_app_tok = str(app_module.app.config.get('ADMIN_TOKEN') or '').strip()
        # 已显式清空 admin 密码时，禁止回退 config.ini 的旧 token
        marker_cleared = (not stored_cred) and admin_security.is_password_explicitly_cleared(ctx.base_dir, 'admin')
        candidates = []
        if not marker_cleared:
            for h in (raw_app_tok, cfg_tok):
                if h and h not in candidates:
                    candidates.append(h)
        if stored_cred and stored_cred not in candidates:
            candidates.append(stored_cred)
        for target_h in candidates:
            ok, _ = _verify_hash(pwd, target_h, ctx)
            if not ok:
                continue
            new_h = None
            # 旧 MD5 哈希透明升级为 PBKDF2，并同步 config.ini 与内存配置
            if len(target_h) == 32 and not target_h.startswith('pbkdf2_sha256$'):
                try:
                    new_h = admin_security.hash_password(pwd)
                    admin_security.set_password_hash(ctx.base_dir, 'admin', new_h, bump=False)
                    record_items_safe(ctx, [make_item('pass:admin', 'password', 'set', 'admin', {
                        'hash': new_h, 'epoch': admin_security.get_auth_epoch(ctx.base_dir, 'admin')})])
                except Exception:
                    new_h = None
            if new_h:
                try:
                    admin_security.save_admin_web_token(ctx.config_manager, new_h)
                except Exception:
                    pass
                try:
                    admin_security.sync_admin_token_runtime(new_h)
                except Exception:
                    pass
            return 'admin', new_h
        return None, None

    # 其他角色管理员：必须已设置凭据库密码，且角色/撤权/黑名单已检查
    stored = _credentials_hash_only(ctx, name)
    if not stored:
        return None, None
    ok, _ = _verify_hash(pwd, stored, ctx)
    return (name, None) if ok else (None, None)


# ---------------------------------------------------------------------------
# 录入后同步登记（供 enroll 接口完成后统一推入 outbox）
# ---------------------------------------------------------------------------
def sync_after_policy(ctx: FeatureContext, subject: str,
                      record: Optional[Dict[str, Any]] = None) -> None:
    """认证策略保存/删除后写入同步队列，让云端与其它边缘节点拿到同一份嵌套组合。

    ``record`` 为 None 表示删除策略；否则为 PolicyStore.save 返回的完整记录（含 ``expr``）。
    """
    subj = str(subject or '').strip()
    if not subj:
        return
    if record is None:
        items = [make_item(f'policy:{subj}', 'policy', 'delete', subj, {'subject': subj})]
    else:
        payload = {
            'subject': subj,
            'expr': record.get('expr'),
            'factors': list(record.get('factors') or []),
            'rule': str(record.get('rule') or 'all'),
            'enabled': bool(record.get('enabled', True)),
            'updated_by': str(record.get('updated_by') or ''),
        }
        items = [make_item(f'policy:{subj}', 'policy', 'set', subj, payload)]
    record_items_safe(ctx, items)


def sync_after_totp(ctx: FeatureContext, subject: str, deleted: bool = False) -> bool:
    """动态码 2FA 绑定/解绑后写入 outbox，让云端与边缘节点拿到同一份已确认密钥。

    仅同步已确认凭据（未确认的待绑定材料只存在本机）；删除走 delete 墓碑项。
    """
    subj = str(subject or '').strip()
    if not subj:
        return False
    if deleted:
        record_items_safe(ctx, [make_item(f'totp:{subj}', 'totp', 'delete', subj, {'subject': subj})])
        return True
    from biometrics import totp as totp_mod
    payload = totp_mod.export_sync_payload(ctx.store, subj)
    if not payload:
        return False
    record_items_safe(ctx, [make_item(f'totp:{subj}', 'totp', 'set', subj, payload)])
    return True


def sync_after_enroll(ctx: FeatureContext, subject: str,
                      modalities: Sequence[str]) -> None:
    """录入完成后把最新模板/人脸镜像行/角色信息写入同步队列（幂等压缩 outbox）。"""
    subj = str(subject or '').strip()
    if not subj:
        return
    mods_sm = set()
    for m in modalities:
        mk = _norm_key_mod(m)
        if mk in ('face', 'signature', 'voice_challenge'):
            mods_sm.add(_store_mod(mk))
        elif str(m).strip() in ('nfc', 'fingerprint', 'palmprint', 'iris', 'vein'):
            mods_sm.add(str(m).strip())
    items: List[Dict[str, Any]] = []
    try:
        with ctx.store._lock, ctx.store._conn() as conn:
            for sm in sorted(mods_sm):
                rows = conn.execute(
                    'SELECT device_id, backend, template FROM bio_templates WHERE subject=? AND modality=?',
                    (subj, sm)).fetchall()
                for r in rows:
                    t = _dec_row_template(ctx, r)
                    items.append(_template_upsert_item(subj, t, str(r['device_id']), str(r['backend'] or 'model')))
    except Exception as exc:
        logger.warning('生成录入同步模板项失败: %s', exc)

    cur_groups = _cur_subject_groups(ctx, subj)
    cur_lt = _cur_subject_list_type(ctx, subj)
    if 'face' in mods_sm:
        face_rows = _face_rows_for(ctx, subj)
        for f in face_rows:
            d = str(f.get('device_id') or 'admin')
            items.append(make_item(f'face:{subj}|{d}', 'face', 'upsert', subj, {
                'name': subj, 'device_id': d,
                'embedding_json': json.dumps(_face_emb_from_db(ctx, subj, d)),
                'groups': str(f.get('groups') or cur_groups), 'list_type': str(f.get('list_type') or cur_lt),
                'metadata': _safe_meta_dict(f.get('metadata')),
            }))
        # 若人脸走 bio_templates 但没有 faces 行，补一个对应范围的 faces 同步项
        if not face_rows:
            e = ctx.store.get_entry(subj, 'face')
            if e is not None:
                sc, bd = scope_from_meta(e.template.meta)
                for it in _face_sync_items_for_scope(ctx, subj, sc, bd, cur_groups, cur_lt, e.template,
                                                     bool((e.template.meta or {}).get('is_admin'))):
                    items.append(it)

    id_fields = {}
    try:
        id_fields = identity.subject_meta_fields(ctx.store, subj)
    except Exception:
        id_fields = {}
    items.append(make_item(f'subj_meta:{subj}', 'subject_meta', 'set', subj, {
        'subject': subj, 'groups': cur_groups, 'list_type': cur_lt, **id_fields}))
    role = admin_roles.get_role(ctx.base_dir, subj)
    if role is not None and subj != 'admin':
        items.append(make_item(f'role:{subj}', 'role', 'set', subj, {
            'login_modalities': list(role.get('login_modalities') or []),
            'extra': _role_extra(role),
            'epoch': admin_security.get_auth_epoch(ctx.base_dir, subj)}))
    record_items_safe(ctx, items)


# ---------------------------------------------------------------------------
# Web 人脸添加统一原子动作（bio_templates 权威库 + faces 镜像 + outbox 一致写入）
# ---------------------------------------------------------------------------
def add_face_template(ctx: FeatureContext, actor: str, *,
                      subject: str, embedding: Any,
                      image_b64: Optional[str] = None,
                      image_mime: str = 'image/jpeg',
                      groups: Optional[Any] = None,
                      list_type: Optional[str] = None,
                      device_scope: Optional[str] = None,
                      bound_devices: Optional[Sequence[str]] = None,
                      device_ids: Optional[Sequence[str]] = None,
                      source_device_id: str = 'admin',
                      extra_meta: Optional[dict] = None) -> Dict[str, Any]:
    """录入/重录 Web 人脸并同步现场终端认脸库与云端 outbox。

    现场终端只认 ``bio_templates``，旧 ``/faces/add`` 只写 ``faces`` 镜像导致加了不认。
    本动作统一写 ``bio_templates``（加密）、对齐全部既有来源行的范围/分组/名单、
    对齐 ``faces`` 镜像、写入 ``bio_sync_outbox``；纯边缘代理走 ``run_action`` 云不可达 503 零写入。
    """
    import numpy as np
    subj = str(subject or '').strip()
    if not subj or len(subj) > 64:
        raise OpError('姓名不能为空且不能超过 64 字符', 400)
    can_manage_target(ctx, actor, subj, allow_self=True, action_label='添加/重录人脸')
    if actor == subj and actor != 'admin' and (groups is not None or list_type is not None):
        raise OpError('不能自行修改本人的分组或名单类型，请由其他管理员操作', 403)
    if subj == 'admin' and list_type is not None and str(list_type).lower() == 'black':
        raise OpError('内置超级管理员 admin 不可加入黑名单', 400)

    emb = np.asarray(embedding, dtype=np.float32).reshape(-1)
    if emb.size < 64 or emb.size > 65536 or not np.isfinite(emb).all():
        raise OpError('人脸特征向量无效', 400)

    lt_norm: Optional[str] = None
    if list_type is not None:
        lt_s = str(list_type).strip().lower()
        if lt_s in ('white', '白名单'):
            lt_norm = 'white'
        elif lt_s in ('black', '黑名单'):
            lt_norm = 'black'
        else:
            raise OpError('名单类型只能是 white 或 black', 400)

    if device_scope is not None:
        sc = normalize_scope(device_scope)
        raw_bd = bound_devices or []
    elif device_ids is not None:
        ids = [str(d or '').strip() for d in device_ids if str(d or '').strip()]
        if not ids or 'admin' in ids:
            sc, raw_bd = GLOBAL_SCOPE, []
        else:
            sc, raw_bd = DEVICES_SCOPE, ids
    else:
        sc, raw_bd = GLOBAL_SCOPE, []
    bd = [WEB_DEVICE_ID if str(b).strip().upper() == WEB_DEVICE_ID else ctx.canonical_device(str(b).strip())
          for b in normalize_bound_devices(raw_bd)] if sc == DEVICES_SCOPE else []
    if sc == DEVICES_SCOPE and not bd:
        raise OpError('指定设备使用范围不能为空（至少勾选一个设备或 WEB）', 400)

    src_dev = str(source_device_id or '').strip() or 'admin'
    src_dev = WEB_DEVICE_ID if src_dev.upper() == WEB_DEVICE_ID else ctx.canonical_device(src_dev)

    cur_groups = _norm_groups_input(groups) if groups is not None else _cur_subject_groups(ctx, subj)
    cur_lt = lt_norm if lt_norm is not None else _cur_subject_list_type(ctx, subj)
    is_adm_flag = bool(is_admin_subject(ctx, subj) and cur_lt != 'black')

    img_bytes = b''
    if image_b64:
        try:
            img_bytes = base64.b64decode(str(image_b64), validate=False)
        except Exception:
            img_bytes = b''

    outbox_items: List[Dict[str, Any]] = []
    with _bio_tx(ctx) as conn:
        rows = conn.execute(
            'SELECT device_id, backend, template FROM bio_templates WHERE subject=? AND modality=?',
            (subj, 'face')).fetchall()
        preserved_info = {}
        for r in rows:
            rd, rbe = str(r['device_id']), str(r['backend'] or 'model')
            t_old = _dec_row_template(ctx, r)
            if not preserved_info and isinstance((t_old.meta or {}).get('info_template'), dict):
                preserved_info = dict(t_old.meta['info_template'])
            m_old = dict(t_old.meta or {})
            m_old = apply_scope_to_meta(m_old, sc, bd)
            m_old['groups'] = cur_groups
            m_old['list_type'] = cur_lt
            m_old['is_admin'] = is_adm_flag
            t_old.meta = m_old
            ctx.store.save(subj, t_old, device_id=rd, replace_lower_quality=False,
                           backend=rbe, conn=conn)
            outbox_items.append(_template_upsert_item(subj, t_old, rd, rbe))

        # 新模板写入 src_dev 行（若同名同来源行已存在，上面已更新其范围，这里用新特征覆盖嵌入向量）
        m = {'info_template': preserved_info} if preserved_info else {}
        if extra_meta and isinstance(extra_meta.get('info_template'), dict):
            m['info_template'] = extra_meta['info_template']
        if extra_meta:
            for k, v in extra_meta.items():
                if k != 'info_template' and k not in ('device_scope', 'bound_devices', 'is_admin'):
                    m[k] = v
        m.update({'groups': cur_groups, 'list_type': cur_lt, 'is_admin': is_adm_flag})
        m = apply_scope_to_meta(m, sc, bd)
        t_new = BioTemplate(modality='face',
                            arrays={'embedding': np.asarray(emb, dtype=np.float32)},
                            quality=0.85, meta=m)
        ctx.store.save(subj, t_new, device_id=src_dev, replace_lower_quality=False,
                       backend='model', conn=conn)
        outbox_items.append(_template_upsert_item(subj, t_new, src_dev, 'model'))

        if lt_norm is not None or groups is not None:
            conn.execute(
                'INSERT INTO bio_subject_meta (subject, groups, list_type, updated_at) VALUES (?,?,?,?) '
                'ON CONFLICT(subject) DO UPDATE SET groups=excluded.groups, list_type=excluded.list_type, updated_at=excluded.updated_at',
                (subj, cur_groups, cur_lt, time.time()),
            )
            id_fields = {}
            try:
                id_fields = identity.subject_meta_fields_conn(conn, subj)
            except Exception:
                id_fields = {}
            outbox_items.append(make_item(f'subj_meta:{subj}', 'subject_meta', 'set', subj, {
                'subject': subj, 'groups': cur_groups, 'list_type': cur_lt, **id_fields}))

        outbox_items.extend(_face_sync_items_for_scope(
            ctx, subj, sc, bd, cur_groups, cur_lt, t_new, is_adm_flag))
        write_items_in_conn(conn, outbox_items)

    # 本地镜像对齐（云端收到代理写时也是在云端执行本地分支，确保云端 faces 同步更新）
    desired_devs = _desired_face_mirror_devices(ctx, sc, bd)
    old_devs = {str(f.get('device_id') or 'admin') for f in _face_rows_for(ctx, subj)}
    for d in sorted(old_devs - desired_devs):
        _delete_face_device_mirror(ctx, subj, d)
    md_mirror = {'is_admin': is_adm_flag, 'device_scope': sc}
    if extra_meta:
        for k, v in extra_meta.items():
            if k not in ('device_scope', 'bound_devices', 'is_admin'):
                md_mirror[k] = v
    if sc == DEVICES_SCOPE:
        md_mirror['bound_devices'] = list(bd)
    for d in sorted(desired_devs):
        _mirror_face_from_template(ctx, subj, t_new, d, cur_groups, cur_lt, md_mirror)

    if img_bytes:
        try:
            ctx.captures.save_capture(subj, 'face', img_bytes, t_new, device_id=src_dev,
                                      image_mime=str(image_mime or 'image/jpeg'),
                                      meta={'source': 'web_face_add'})
        except Exception as exc:
            logger.warning('保存人脸原图版本失败 %s: %s', subj, exc)

    ctx.audit(actor, 'add_face', subj,
              f'添加/更新人脸模板（范围={"全局" if sc != DEVICES_SCOPE else "指定设备:" + ",".join(bd)}，分组 {cur_groups}，名单 {cur_lt}）')
    return {'ok': True, 'subject': subj, 'device_scope': sc,
            'bound_devices': bd, 'message': f'已成功写入 {subj} 的人脸特征并同步到认脸库与同步队列'}


# ---------------------------------------------------------------------------
# 批量操作
# ---------------------------------------------------------------------------
def batch_operation(ctx: FeatureContext, actor: str, action: str, *,
                    subjects: Sequence[str], **kwargs: Any) -> Dict[str, Any]:
    """批量操作入口：逐项独立事务执行并返回逐项结果（单项失败不拖死其他项，明确汇报原因）。"""
    names = list(dict.fromkeys(str(s or '').strip() for s in (subjects or []) if str(s or '').strip()))
    if not names:
        raise OpError('请先勾选要操作的人员', 400)
    if len(names) > 500:
        raise OpError('单次批量操作最多 500 人', 400)

    act = str(action or '').strip()
    results: List[Dict[str, Any]] = []
    ok_count = 0
    for s in names:
        try:
            if act == 'delete_modality':
                r = delete_items(ctx, actor, subject=s,
                                 modality=kwargs.get('modality'),
                                 device_id=kwargs.get('device_id') or '',
                                 channels=kwargs.get('channels'))
            elif act == 'delete_subjects':
                # 先做单人的权限/自删预检，再做单人彻底清理
                r = purge_subjects(ctx, actor, [s])
            elif act == 'set_groups':
                r = update_scope(ctx, actor, s, groups=kwargs.get('groups'))
            elif act == 'set_list_type':
                r = update_scope(ctx, actor, s, list_type=kwargs.get('list_type'))
            elif act == 'set_scope':
                r = update_scope(ctx, actor, s,
                                 modality=kwargs.get('modality'),
                                 device_scope=kwargs.get('device_scope') or GLOBAL_SCOPE,
                                 bound_devices=kwargs.get('bound_devices'))
            else:
                raise OpError(f'不支持的批量操作类型：{act}', 400)
            ok_count += 1
            results.append({'subject': s, 'ok': True, 'message': r.get('message') or '成功'})
        except OpError as exc:
            results.append({'subject': s, 'ok': False, 'status': exc.status, 'message': exc.message})
        except Exception as exc:
            logger.exception('批量操作单项异常 %s/%s', act, s)
            results.append({'subject': s, 'ok': False, 'message': f'执行异常：{exc}'})

    fail_count = len(names) - ok_count
    ctx.audit(actor, 'feature_batch', f'batch:{act}',
              f'批量 {act} 共 {len(names)} 人，成功 {ok_count}，失败 {fail_count}')
    return {
        'ok': fail_count == 0,
        'partial': ok_count > 0 and fail_count > 0,
        'success_count': ok_count, 'fail_count': fail_count,
        'results': results,
        'message': (f'批量操作完成：成功 {ok_count} 人' + (f'，失败 {fail_count} 人（查看明细）' if fail_count else '')),
    }


# ---------------------------------------------------------------------------
# 统一动作分发（供 Web 路由与边缘代理写云端重放共用同一入口）
# ---------------------------------------------------------------------------
def run_action_local(ctx: FeatureContext, action: str, payload: Dict[str, Any],
                     actor: str) -> Dict[str, Any]:
    """在本地权威库执行动作，成功返回 ``{'ok': True, ...}``，失败抛 ``OpError``。"""
    p = dict(payload or {})
    if action == 'delete_feature':
        if (p.get('whole_person') or (not p.get('modality') and not p.get('channels') and not p.get('card_slot'))):
            # 未指定模态/通道/卡槽视为整人删除，走严格整人删除权限（防误删自己与超管）
            return purge_subjects(ctx, actor, [str(p.get('subject') or '')])
        return delete_items(
            ctx, actor, subject=str(p.get('subject') or ''),
            modality=p.get('modality'), device_id=p.get('device_id'),
            channels=p.get('channels'), card_slot=p.get('card_slot'))
    if action == 'purge_subjects':
        return purge_subjects(ctx, actor, p.get('subjects') or [])
    if action == 'scope':
        allowed_keys = ('device_scope', 'bound_devices', 'groups', 'list_type', 'modality',
                        'card_slot', 'new_device_id', 'make_admin', 'login_modalities')
        kw = {k: p[k] for k in allowed_keys if k in p}
        # 禁止客户端篡改内部私有参数
        return update_scope(ctx, actor, str(p.get('subject') or ''), **kw)
    if action == 'set_password':
        return set_admin_password(ctx, actor, str(p.get('subject') or ''), str(p.get('password') or ''))
    if action == 'clear_password':
        return clear_admin_password(ctx, actor, str(p.get('subject') or ''))
    if action == 'rollback_capture':
        return rollback_capture(ctx, actor, str(p.get('subject') or ''),
                                str(p.get('modality') or ''), str(p.get('device_id') or ''),
                                version=p.get('version'))
    if action == 'delete_capture_version':
        if 'version' not in p:
            raise OpError('缺少版本号 version', 400)
        return delete_capture_version(ctx, actor, str(p.get('subject') or ''),
                                      str(p.get('modality') or ''), str(p.get('device_id') or ''),
                                      int(p['version']))
    if action == 'nfc_unbind':
        return unbind_nfc_card(ctx, actor, str(p.get('subject') or ''),
                              str(p.get('device_id') or p.get('card_slot') or ''))
    if action == 'nfc_bind':
        return bind_nfc_card(ctx, actor, str(p.get('subject') or ''), str(p.get('uid') or ''),
                            card_label=str(p.get('card_label') or p.get('label') or ''),
                            device_scope=str(p.get('device_scope') or GLOBAL_SCOPE),
                            bound_devices=p.get('bound_devices'))
    if action == 'face_add':
        return add_face_template(
            ctx, actor, subject=str(p.get('subject') or ''),
            embedding=p.get('embedding') if p.get('embedding') is not None else [],
            image_b64=p.get('image_b64'), image_mime=str(p.get('image_mime') or 'image/jpeg'),
            groups=p.get('groups'), list_type=p.get('list_type'),
            device_scope=p.get('device_scope'), bound_devices=p.get('bound_devices'),
            device_ids=p.get('device_ids'),
            source_device_id=str(p.get('source_device_id') or 'admin'),
            extra_meta=p.get('extra_meta') if isinstance(p.get('extra_meta'), dict) else None)
    if action == 'batch':
        return batch_operation(ctx, actor, str(p.get('action') or p.get('op') or ''),
                               subjects=p.get('subjects') or [],
                               modality=p.get('modality'), device_id=p.get('device_id') or '',
                               channels=p.get('channels'), groups=p.get('groups'),
                               list_type=p.get('list_type'), device_scope=p.get('device_scope'),
                               bound_devices=p.get('bound_devices'))
    raise OpError(f'未知的特征管理动作：{action}', 400)


def run_action(ctx: FeatureContext, action: str, payload: Dict[str, Any], actor: str,
               *, proxy_if_edge: bool = True) -> Tuple[int, Dict[str, Any]]:
    """统一入口：处理 OpError 状态码与边缘代理写（离线拒绝写，本地零写入）。"""
    from web_admin import feature_sync as fsync

    write_actions = {
        'delete_feature', 'purge_subjects', 'scope', 'set_password', 'clear_password',
        'rollback_capture', 'delete_capture_version', 'nfc_unbind', 'nfc_bind', 'batch',
        'face_add',
    }
    if proxy_if_edge and action in write_actions and fsync.should_proxy_write(ctx.db(), ctx.config_manager):
        ok_p, st_p, data_p = fsync.proxy_action_to_cloud(ctx.config_manager, action, payload, actor)
        if not ok_p:
            return int(st_p or 503), {
                'ok': False,
                'message': str(data_p.get('message') or data_p.get('error') or '云端拒绝执行或不可达，本地未做任何修改'),
                'proxied': True,
            }
        # 云端执行成功 -> 立即从云端拉回最新状态，让边缘本地立刻与云端一致
        pull_res = fsync.pull_bio_changes_once(
            ctx.store, ctx.base_dir, ctx.config_manager,
            capture_repo=ctx.captures, db_manager_obj=ctx.db())
        data_p = dict(data_p)
        data_p['proxied'] = True
        data_p['pulled_back'] = bool(pull_res.get('ok'))
        if not pull_res.get('ok'):
            data_p['message'] = str(data_p.get('message') or '云端已执行') + '（已提交云端；自动拉回本地暂时未完成，可点「立即同步」重试）'
        return 200, data_p

    try:
        res = run_action_local(ctx, action, payload, actor)
        res.setdefault('ok', True)
        return 200, res
    except OpError as exc:
        return exc.status, {'ok': False, 'message': exc.message}
    except ValueError as exc:
        return 400, {'ok': False, 'message': str(exc)}


# ---------------------------------------------------------------------------
# 安全导出（兼容现有 /api/features/import，并附带无损模板副本）
# ---------------------------------------------------------------------------
MOD_IMPORT_MEDIA = {
    'face': 'face.jpg', 'voiceprint': 'voiceprint.wav',
    'fingerprint': 'fingerprint.png', 'palmprint': 'palmprint.png',
    'vein': 'vein.png', 'iris': 'iris.png', 'retina': 'retina.png',
    'gait': 'gait.mp4', 'signature': 'signature.png',
}


def _decode_template_bundle_image(bundle_bytes: bytes):
    """把签名 bundle JSON 渲染为白底黑字 PNG 图（用于兼容标准图片导入兜底）。"""
    import numpy as np
    try:
        obj = json.loads(bundle_bytes.decode('utf-8'))
    except Exception:
        return None
    strokes = []
    chans = obj.get('channels') if isinstance(obj, dict) else None
    if isinstance(chans, dict):
        for c_list in chans.values():
            for item in (c_list or [])[:1]:
                s_list = item.get('strokes') if isinstance(item, dict) else None
                if isinstance(s_list, list):
                    strokes.extend(s_list)
    elif isinstance(obj, dict) and isinstance(obj.get('strokes'), list):
        strokes = obj['strokes']
    if not strokes:
        return None
    xs, ys = [], []
    for st in strokes:
        pts = st.get('points') if isinstance(st, dict) else st
        if isinstance(pts, list):
            for p in pts:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    xs.append(float(p[0])); ys.append(float(p[1]))
    if not xs:
        return None
    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    span = max(maxx - minx, maxy - miny, 1e-4)
    import cv2
    W, H = 800, 400
    scale = min((W - 80) / max(maxx - minx, 1.0), (H - 80) / max(maxy - miny, 1.0))
    if not np.isfinite(scale) or scale <= 0:
        scale = 100.0
    canvas = np.full((H, W, 3), 255, dtype=np.uint8)
    for st in strokes:
        pts = st.get('points') if isinstance(st, dict) else st
        if not isinstance(pts, list) or len(pts) < 2:
            continue
        arr_pts = []
        for p in pts:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                px = int(40 + (float(p[0]) - minx) * scale)
                py = int(40 + (float(p[1]) - miny) * scale)
                arr_pts.append([min(max(px, 0), W - 1), min(max(py, 0), H - 1)])
        if len(arr_pts) >= 2:
            cv2.polylines(canvas, [np.array(arr_pts, dtype=np.int32)], False, (0, 0, 0), 3, cv2.LINE_AA)
    ok, buf = cv2.imencode('.png', canvas)
    return buf.tobytes() if ok else None


def export_subjects_zip(ctx: FeatureContext, subjects: Sequence[str]) -> bytes:
    """导出所选人员的标准导入 ZIP（可直接通过 ``POST /api/features/import`` 再导入）。

    - 每人一个目录：``信息.json``（不含密码哈希）、``templates/<modality>.b64``（无损编码模板，导入接口优先无损恢复）、
      以及在样本库有原始采集媒体时写入标准媒体文件（``face.jpg`` / ``voiceprint.wav`` / ``signature.png`` 等，兼容未改动的旧导入器）；
    - NFC 卡完整卡号、卡内扇区密钥、管理员登录密码**绝不导出**（只写入脱敏说明，导入后需现场重新绑卡/设密码）。
    """
    names = list(dict.fromkeys(str(s or '').strip() for s in (subjects or []) if str(s or '').strip()))
    if not names:
        raise OpError('请先勾选要导出的成员', 400)
    if len(names) > 500:
        raise OpError('单次导出最多 500 人', 400)

    buf = io.BytesIO()
    manifest: List[Dict[str, Any]] = []
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for subj in names:
            folder = subj.replace('/', '_').replace('\\', '_').replace('..', '_')
            lt = _cur_subject_list_type(ctx, subj)
            groups_s = _cur_subject_groups(ctx, subj)
            groups_list = [] if groups_s in ('all', '') else [g for g in groups_s.split(',') if g]
            face_devs = []
            for f in _face_rows_for(ctx, subj):
                d = str(f.get('device_id') or '').strip()
                if d and d not in face_devs:
                    face_devs.append(d)
            if not face_devs:
                # 非人脸人员的来源设备（取模板的 device_id 中非 WEB/admin 的，或回退 admin）
                face_devs = ['admin']
            info_meta = {}
            exp_scope, exp_bd = GLOBAL_SCOPE, []
            try:
                fe = ctx.store.get_entry(subj, 'face')
                if fe is not None:
                    info_meta = dict((fe.template.meta or {}).get('info_template') or {})
                    from biometrics.device_scope import scope_from_meta as _sfm
                    exp_scope, exp_bd = _sfm(fe.template.meta)
            except Exception:
                info_meta = {}
            # 现有导入器对 info_template 必填项做校验：若系统定义了必填字段而原记录为空，导入端会提示缺必填项（合理）
            info_payload = {
                'name': subj,
                'device_ids': face_devs,
                'device_scope': exp_scope,
                'bound_devices': list(exp_bd),
                'groups': groups_list,
                'list_type': 'white' if lt != 'black' else 'black',
                'is_admin': False,  # 安全默认：导出再导入不隐式授予管理员；导入后由 admin 单独授权
                'admin_modalities': [],
                'info_template': info_meta if info_meta else {'enabled': True},
            }
            zf.writestr(f'{folder}/信息.json', json.dumps(info_payload, ensure_ascii=False, indent=2))

            exported_mods = []
            with ctx.store._lock, ctx.store._conn() as conn:
                trows = conn.execute(
                    'SELECT device_id, modality, template FROM bio_templates WHERE subject=? ORDER BY modality, device_id',
                    (subj,)).fetchall()
            for r in trows:
                sm = str(r['modality'])
                if sm == 'nfc':
                    # 安全红线：NFC 模板含卡密钥 card_secret，且 device_id 含完整卡 UID 哈希，
                    # 绝不写入导出 zip（文件名与内容都会泄密）；只保留脱敏说明供现场重绑。
                    continue
                rdev = str(r['device_id'])
                t = _dec_row_template(ctx, r)
                b64 = base64.b64encode(t.encode()).decode('ascii')
                zf.writestr(f'{folder}/templates/{sm}__{rdev}.b64', b64)
                if MOD_LABELS_CN.get(sm, sm) not in exported_mods:
                    exported_mods.append(f'{MOD_LABELS_CN.get(sm, sm)}')

            # 原始样本媒体：便于兼容只认图片/WAV 的旧导入接口
            cap_rows = ctx.captures.list_meta_rows(subj)
            written_media: set = set()
            for cm in cap_rows:
                if not cm['active']:
                    continue
                sm = cm['modality']
                if sm not in MOD_IMPORT_MEDIA or sm in written_media:
                    continue
                cap_obj = ctx.captures.get_version(subj, sm, cm['device_id'], cm['version'])
                if cap_obj is None or not cap_obj.image_bytes:
                    continue
                raw_b = cap_obj.image_bytes
                mime = str(cap_obj.image_mime or cm.get('image_mime') or '')
                target_name = MOD_IMPORT_MEDIA[sm]
                if sm == 'signature' and mime == 'application/json':
                    png_b = _decode_template_bundle_image(raw_b)
                    if png_b:
                        zf.writestr(f'{folder}/{target_name}', png_b)
                        written_media.add(sm)
                elif mime.startswith('image/') or mime in ('audio/wav', 'audio/x-wav', 'video/mp4'):
                    # 保证 WAV 是真正的 wav（避免个别历史记录 mimetype 误标）
                    if sm == 'voiceprint' and raw_b[:4] != b'RIFF':
                        continue
                    if sm == 'face' and raw_b[:2] != b'\xff\xd8' and raw_b[:4] != b'\x89PNG':
                        continue
                    zf.writestr(f'{folder}/{target_name}', raw_b)
                    written_media.add(sm)

            nfc_cards = nfc_mod.list_nfc_cards(ctx.store, subj)
            if nfc_cards:
                nfc_safe = [{'masked_uid': c.get('masked_uid'), 'label': c.get('label'),
                             'device_scope': c.get('device_scope'), 'bound_devices': c.get('bound_devices')}
                            for c in nfc_cards]
                zf.writestr(f'{folder}/NFC绑定说明.json', json.dumps({
                    'note': '出于安全考虑，导出包不包含完整卡号与扇区密钥，导入后请到读卡器现场重新绑卡（一人一卡）。',
                    'cards_count': len(nfc_cards), 'cards': nfc_safe,
                }, ensure_ascii=False, indent=2))
            manifest.append({'name': subj, 'features_count': len(exported_mods), 'nfc_count': len(nfc_cards)})

        readme = (
            'CaosBioGuard 特征批量导出包\n'
            '====================================\n'
            '1. 本包可直接在「特征管理」页面点击「导入 ZIP」重新导入（兼容现有导入接口）。\n'
            '2. 导入默认跳过已存在的同名人员（防误覆盖）。如需覆盖旧记录，请勾选覆盖导入选项。\n'
            '3. 本包内的 templates/*.b64 为无损序列化特征模板编码副本（Base64 编码，未单独加密，'
            '内含人脸/签名/声纹生物特征向量），请像保管生物特征数据一样妥善保管；重新导入时优先无损恢复。\n'
            '4. 安全红线：导出包绝不包含 NFC 模板（含扇区密钥与完整卡号）、NFC 完整卡号与登录密码；'
            'NFC 仅附脱敏卡尾号说明，跨机导入后须现场重新刷卡绑定（一人一卡）。\n'
        )
        zf.writestr('说明.txt', readme)
        zf.writestr('导出清单.json', json.dumps({'exported_at': time.time(), 'people': manifest}, ensure_ascii=False, indent=2))
    return buf.getvalue()
