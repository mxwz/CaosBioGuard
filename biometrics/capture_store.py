"""加密原始采集样本与生物特征版本库。

设计目标：
- 原始人脸、指纹、虹膜等采集样本与提取后的模板均加密落盘；
- 每个 ``(subject, modality, device_id)`` 仅保留最近两个版本：0=上一版，1=当前版；
- 首次录入只有版本 1；再次录入时上一版降为 0，新版本为 1；
- 回退只切换激活游标，不删除历史版本；
- 重新录入时以当前激活版本作为上一版，旧的未激活版本会被覆盖清理。
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .paths import resolve_store_db_path
from .store import TemplateCipher
from .types import BioTemplate


@dataclass(frozen=True)
class CaptureVersion:
    subject: str
    modality: str
    device_id: str
    version: int
    active: bool
    image_bytes: bytes
    image_mime: str
    template: BioTemplate
    quality: float
    digest: str
    updated_at: float
    meta: Dict[str, Any]

    def to_dict(self, include_bytes: bool = False) -> Dict[str, Any]:
        data = {
            'subject': self.subject,
            'modality': self.modality,
            'device_id': self.device_id,
            'version': self.version,
            'active': self.active,
            'image_mime': self.image_mime,
            'quality': round(self.quality, 4),
            'digest': self.digest,
            'updated_at': self.updated_at,
            'meta': self.meta,
            'image_bytes': len(self.image_bytes),
            'template_bytes': self.template.size_bytes(),
        }
        if include_bytes:
            data['image_bytes'] = self.image_bytes
        return data


class CaptureRepository:
    """线程安全的原始样本与模板版本仓库。"""

    def __init__(self, db_path: str = './dd/capture_versions.db',
                 config_manager: Any = None,
                 cipher: Optional[TemplateCipher] = None,
                 allow_plaintext: bool = False):
        self.db_path = resolve_store_db_path(db_path)
        self._lock = threading.RLock()
        if cipher is not None:
            self.cipher = cipher
        else:
            key = None
            if config_manager is not None:
                raw = config_manager.get_encryption_key()
                key = raw.encode() if isinstance(raw, str) else raw
            self.cipher = TemplateCipher(key, allow_plaintext=allow_plaintext)
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)) or '.', exist_ok=True)
        self._init_db()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=15000')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS bio_capture_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject TEXT NOT NULL,
                    modality TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    version INTEGER NOT NULL CHECK(version IN (0,1)),
                    is_active INTEGER NOT NULL DEFAULT 1,
                    image BLOB NOT NULL,
                    image_mime TEXT NOT NULL DEFAULT 'application/octet-stream',
                    template BLOB NOT NULL,
                    quality REAL NOT NULL DEFAULT 0,
                    digest TEXT NOT NULL,
                    meta TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(subject, modality, device_id, version)
                )
            ''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_capture_lookup '
                         'ON bio_capture_versions(subject, modality, device_id, version)')
            conn.commit()

    def save_capture(self, subject: str, modality: str, image_bytes: bytes,
                     template: BioTemplate, device_id: str = 'admin',
                     image_mime: str = 'image/jpeg',
                     meta: Optional[Dict[str, Any]] = None) -> CaptureVersion:
        subject = str(subject).strip()
        if not subject:
            raise ValueError('subject 不能为空')
        if not image_bytes:
            raise ValueError('原始采集样本不能为空')
        now = time.time()
        meta = dict(meta or {})
        encrypted_image = self.cipher.encrypt(image_bytes)
        encrypted_template = self.cipher.encrypt(template.encode())
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                'SELECT id, version FROM bio_capture_versions WHERE subject=? AND modality=? AND device_id=? ORDER BY version',
                (subject, modality, device_id),
            ).fetchall()
            if rows:
                active_row = conn.execute(
                    'SELECT id, version FROM bio_capture_versions '
                    'WHERE subject=? AND modality=? AND device_id=? AND is_active=1',
                    (subject, modality, device_id),
                ).fetchone()
                source = active_row or rows[-1]
                source_row = conn.execute(
                    'SELECT * FROM bio_capture_versions WHERE id=?', (source['id'],)
                ).fetchone()
                # 只保留当前激活版本作为上一版；清理其它旧版本，避免超过两个版本。
                conn.execute(
                    'DELETE FROM bio_capture_versions WHERE subject=? AND modality=? AND device_id=?',
                    (subject, modality, device_id),
                )
                conn.execute(
                    'INSERT INTO bio_capture_versions '
                    '(subject, modality, device_id, version, is_active, image, image_mime, '
                    'template, quality, digest, meta, created_at, updated_at) '
                    'VALUES (?,?,?,0,0,?,?,?,?,?,?,?,?)',
                    (subject, modality, device_id, source_row['image'], source_row['image_mime'],
                     source_row['template'], source_row['quality'], source_row['digest'],
                     source_row['meta'], source_row['created_at'], now),
                )
            conn.execute(
                'INSERT INTO bio_capture_versions '
                '(subject, modality, device_id, version, is_active, image, image_mime, '
                'template, quality, digest, meta, created_at, updated_at) '
                'VALUES (?,?,?,1,1,?,?,?,?,?,?,?,?)',
                (subject, modality, device_id, encrypted_image, image_mime,
                 encrypted_template, float(template.quality), template.digest(),
                 json.dumps(meta, ensure_ascii=False), now, now),
            )
            conn.commit()
        result = self.get_version(subject, modality, device_id, 1)
        if result is None:
            raise RuntimeError('保存采集版本后读取失败')
        return result

    def _row_to_capture(self, row: sqlite3.Row) -> CaptureVersion:
        image_bytes = self.cipher.decrypt(row['image'])
        template = BioTemplate.decode(self.cipher.decrypt(row['template']))
        return CaptureVersion(
            subject=row['subject'], modality=row['modality'], device_id=row['device_id'],
            version=int(row['version']), active=bool(row['is_active']),
            image_bytes=image_bytes, image_mime=row['image_mime'], template=template,
            quality=float(row['quality']), digest=row['digest'],
            updated_at=float(row['updated_at']), meta=json.loads(row['meta'] or '{}'),
        )

    def get_version(self, subject: str, modality: str, device_id: str,
                    version: int) -> Optional[CaptureVersion]:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                'SELECT * FROM bio_capture_versions '
                'WHERE subject=? AND modality=? AND device_id=? AND version=?',
                (subject, modality, device_id, int(version)),
            ).fetchone()
        return self._row_to_capture(row) if row else None

    def active_version(self, subject: str, modality: str,
                       device_id: str) -> Optional[CaptureVersion]:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                'SELECT * FROM bio_capture_versions '
                'WHERE subject=? AND modality=? AND device_id=? AND is_active=1',
                (subject, modality, device_id),
            ).fetchone()
        return self._row_to_capture(row) if row else None

    def active_any_device(self, subject: str, modality: str) -> Optional[CaptureVersion]:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                'SELECT * FROM bio_capture_versions '
                'WHERE subject=? AND modality=? AND is_active=1 '
                'ORDER BY updated_at DESC LIMIT 1',
                (subject, modality),
            ).fetchone()
        return self._row_to_capture(row) if row else None

    def list_versions(self, subject: str, modality: str,
                      device_id: str) -> List[CaptureVersion]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                'SELECT * FROM bio_capture_versions '
                'WHERE subject=? AND modality=? AND device_id=? ORDER BY version',
                (subject, modality, device_id),
            ).fetchall()
        return [self._row_to_capture(row) for row in rows]

    def activate_version(self, subject: str, modality: str, device_id: str,
                         version: int) -> CaptureVersion:
        """把指定版本样本激活为当前生效基准（其余版本置为非激活），并返回该激活版本。"""
        version = int(version)
        with self._lock, self._conn() as conn:
            rows = [int(r['version']) for r in conn.execute(
                'SELECT version FROM bio_capture_versions '
                'WHERE subject=? AND modality=? AND device_id=?',
                (subject, modality, device_id),
            ).fetchall()]
            if version not in rows:
                raise ValueError(f'样本版本 v{version} 不存在或已被清理')
            now = time.time()
            conn.execute(
                'UPDATE bio_capture_versions SET is_active=0, updated_at=? '
                'WHERE subject=? AND modality=? AND device_id=? AND version<>?',
                (now, subject, modality, device_id, version),
            )
            conn.execute(
                'UPDATE bio_capture_versions SET is_active=1, updated_at=? '
                'WHERE subject=? AND modality=? AND device_id=? AND version=?',
                (now, subject, modality, device_id, version),
            )
        result = self.active_version(subject, modality, device_id)
        if result is None:
            raise RuntimeError('切换激活版本后读取失败')
        return result

    def rollback(self, subject: str, modality: str, device_id: str) -> CaptureVersion:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                'SELECT version FROM bio_capture_versions '
                'WHERE subject=? AND modality=? AND device_id=? ORDER BY version',
                (subject, modality, device_id),
            ).fetchall()
            versions = {int(row['version']) for row in rows}
            if 0 not in versions:
                raise ValueError('不存在可回退的上一版本')
            conn.execute(
                'UPDATE bio_capture_versions SET is_active=0, updated_at=? '
                'WHERE subject=? AND modality=? AND device_id=?',
                (time.time(), subject, modality, device_id),
            )
            conn.execute(
                'UPDATE bio_capture_versions SET is_active=1, updated_at=? '
                'WHERE subject=? AND modality=? AND device_id=? AND version=0',
                (time.time(), subject, modality, device_id),
            )
            conn.commit()
        result = self.active_version(subject, modality, device_id)
        if result is None:
            raise RuntimeError('回退后读取激活版本失败')
        return result

    def list_meta_rows(self, subject: str, modality: Optional[str] = None,
                       device_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """只读元数据列表（不解密图像/模板大字段），供详情弹窗快速展示历史版本。"""
        sql = ('SELECT modality, device_id, version, is_active, image_mime, quality, digest, '
               'meta, updated_at FROM bio_capture_versions WHERE subject=?')
        args: list = [str(subject)]
        if modality:
            sql += ' AND modality=?'
            args.append(str(modality))
        if device_id:
            sql += ' AND device_id=?'
            args.append(str(device_id))
        sql += ' ORDER BY modality, device_id, is_active DESC, version'
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, tuple(args)).fetchall()
        out = []
        for r in rows:
            try:
                meta = json.loads(r['meta'] or '{}')
            except Exception:
                meta = {}
            mime = str(r['image_mime'] or 'application/octet-stream')
            # 历史录入未传 image_mime 时，按模态纠正展示类型（声纹 WAV / 签名 JSON bundle）
            if r['modality'] == 'voiceprint' and mime.startswith('image/'):
                mime = 'audio/wav'
            elif r['modality'] == 'signature' and mime.startswith('image/'):
                try:
                    if isinstance(meta, dict) and (meta.get('format') == 'signature_bundle' or meta.get('bundle')):
                        mime = 'application/json'
                except Exception:
                    pass
            out.append({
                'modality': str(r['modality']), 'device_id': str(r['device_id']),
                'version': int(r['version']), 'active': bool(r['is_active']),
                'image_mime': mime, 'quality': round(float(r['quality'] or 0), 4),
                'digest': str(r['digest'] or '')[:12], 'meta': meta if isinstance(meta, dict) else {},
                'updated_at': float(r['updated_at'] or 0),
            })
        return out

    def delete_version(self, subject: str, modality: str, device_id: str,
                       version: int) -> Dict[str, Any]:
        """删除指定样本版本，并把存活的另一版本重编号为唯一激活版本（version=1, is_active=1）。

        - 仅剩 1 个版本时拒绝删除并抛 ``ValueError``（防误删唯一有效基准）；
        - 删除非激活旧版本时，原生效版本保持激活；删除当前激活版本时，自动回退到上一版本；
        - 调用方负责把返回的 ``active_capture.template`` 写回生效模板库 ``BioTemplateStore``。
        """
        subject = str(subject).strip()
        version = int(version)
        if version not in (0, 1):
            raise ValueError('版本号只能是 0 或 1')
        with self._lock, self._conn() as conn:
            rows = [dict(r) for r in conn.execute(
                'SELECT * FROM bio_capture_versions '
                'WHERE subject=? AND modality=? AND device_id=? ORDER BY version',
                (subject, modality, device_id),
            ).fetchall()]
            if len(rows) <= 1:
                raise ValueError('该来源下仅有 1 个样本版本（唯一有效基准），不能单独删除；如需清除请删除该模态')
            target = next((r for r in rows if int(r['version']) == version), None)
            if target is None:
                raise ValueError(f'版本 {version} 不存在或已被清理')
            survivor = next(r for r in rows if int(r['id']) != int(target['id']))
            was_active = bool(target['is_active'])
            now = time.time()
            conn.execute(
                'DELETE FROM bio_capture_versions WHERE subject=? AND modality=? AND device_id=?',
                (subject, modality, device_id),
            )
            conn.execute(
                'INSERT INTO bio_capture_versions '
                '(subject, modality, device_id, version, is_active, image, image_mime, '
                'template, quality, digest, meta, created_at, updated_at) '
                'VALUES (?,?,?,1,1,?,?,?,?,?,?,?,?)',
                (survivor['subject'], survivor['modality'], survivor['device_id'],
                 survivor['image'], survivor['image_mime'], survivor['template'],
                 survivor['quality'], survivor['digest'], survivor['meta'],
                 survivor['created_at'], now),
            )
            conn.commit()
        active = self.active_version(subject, modality, device_id)
        return {
            'deleted_version': version,
            'was_active': was_active,
            'reverted_to_previous': was_active,
            'active_capture': active,
        }

    def delete_all(self, subject: str, modality: Optional[str] = None,
                   device_id: Optional[str] = None) -> int:
        """按精确范围删除原始样本版本记录（不触碰其他模态/设备）。"""
        sql = 'DELETE FROM bio_capture_versions WHERE subject=?'
        args: list = [str(subject)]
        if modality:
            sql += ' AND modality=?'
            args.append(str(modality))
        if device_id:
            sql += ' AND device_id=?'
            args.append(str(device_id))
        with self._lock, self._conn() as conn:
            cur = conn.execute(sql, tuple(args))
            conn.commit()
            return int(cur.rowcount or 0)

    def stats(self) -> Dict[str, Any]:
        with self._lock, self._conn() as conn:
            total = conn.execute('SELECT COUNT(*) AS c FROM bio_capture_versions').fetchone()['c']
            active = conn.execute('SELECT COUNT(*) AS c FROM bio_capture_versions WHERE is_active=1').fetchone()['c']
        return {'total_versions': int(total), 'active_versions': int(active)}
