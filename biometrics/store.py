"""加密生物特征模板库（SQLite + Fernet）。

- 只落库**不可逆模板**，不保存人脸/指纹原图；
- 同一 ``(subject, modality, device_id)`` 唯一，重复注册按质量择优覆盖；
- 支持按设备隔离（与现有 device_id 机制一致）；
- 模板整体加密后存储，密钥复用 ``config.ini [Security] encryptionkey``。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .base import ModalityEngine
from .paths import resolve_store_db_path
from .types import BioTemplate

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 加密
# ---------------------------------------------------------------------------


class TemplateCipher:
    """Fernet 加密封装；默认禁止明文写入，仅允许读取历史明文。"""

    PREFIX = b'CAOSBIO1:'

    def __init__(self, key: Optional[bytes] = None, allow_plaintext: bool = False):
        self.allow_plaintext = bool(allow_plaintext)
        self._fernet = None
        self.enabled = False
        try:
            from cryptography.fernet import Fernet
            if key:
                self._fernet = Fernet(key)
                self.enabled = True
        except Exception as exc:
            logger.warning(f'模板加密不可用: {exc}')
        if not self.enabled and not self.allow_plaintext:
            raise RuntimeError('模板加密未启用，禁止明文写入生物特征模板')

    def encrypt(self, data: bytes) -> bytes:
        if self.enabled and self._fernet is not None:
            return self.PREFIX + self._fernet.encrypt(data)
        if self.allow_plaintext:
            return data
        raise RuntimeError('模板加密未启用，拒绝明文写入')

    def decrypt(self, data: bytes) -> bytes:
        if self.enabled and self._fernet is not None and data.startswith(self.PREFIX):
            return self._fernet.decrypt(data[len(self.PREFIX):])
        return data


def _cipher_from_config(config_manager: Any, allow_plaintext: bool = False) -> TemplateCipher:
    key = None
    if config_manager is not None:
        try:
            raw = config_manager.get_encryption_key()
            if raw:
                key = raw.encode() if isinstance(raw, str) else raw
        except Exception as exc:
            logger.warning(f'读取加密密钥失败: {exc}')
    return TemplateCipher(key, allow_plaintext=allow_plaintext)


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


@dataclass
class StoredTemplate:
    subject: str
    modality: str
    device_id: str
    backend: str
    template: BioTemplate
    quality: float
    updated_at: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            'subject': self.subject, 'modality': self.modality,
            'device_id': self.device_id, 'backend': self.backend,
            'quality': round(self.quality, 3),
            'updated_at': self.updated_at,
            'template_bytes': self.template.size_bytes(),
        }


class BioTemplateStore:
    """线程安全的模板库。"""

    def __init__(self, db_path: str = './dd/biometrics.db', config_manager: Any = None,
                 cipher: Optional[TemplateCipher] = None, allow_plaintext: bool = False):
        self.db_path = resolve_store_db_path(db_path)
        self._lock = threading.RLock()
        self.cipher = cipher or _cipher_from_config(
            config_manager, allow_plaintext=allow_plaintext
        )
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)) or '.', exist_ok=True)
        self._init_db()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=15000')
        try:
            conn.execute('PRAGMA journal_mode=WAL')
        except sqlite3.Error:
            pass
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _txn(self, conn: Optional[sqlite3.Connection] = None):
        """复用调用方事务连接（不提前 commit，不额外加锁）；未传时自建独立事务。"""
        if conn is not None:
            yield conn
        else:
            with self._lock, self._conn() as c:
                yield c

    def _init_db(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS bio_templates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject TEXT NOT NULL,
                    modality TEXT NOT NULL,
                    device_id TEXT NOT NULL DEFAULT 'admin',
                    backend TEXT NOT NULL DEFAULT 'model',
                    template BLOB NOT NULL,
                    quality REAL DEFAULT 0,
                    digest TEXT NOT NULL,
                    version INTEGER DEFAULT 1,
                    meta TEXT DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(subject, modality, device_id, backend)
                )
            ''')
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(bio_templates)')}
            if 'backend' not in columns:
                self._migrate_backend_column(conn)
            conn.execute('CREATE INDEX IF NOT EXISTS idx_bio_modality ON bio_templates(modality)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_bio_subject ON bio_templates(subject)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_bio_backend ON bio_templates(backend)')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS bio_enroll_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject TEXT, modality TEXT, device_id TEXT,
                    action TEXT, quality REAL, detail TEXT, created_at REAL
                )
            ''')
            conn.commit()

    @staticmethod
    def _migrate_backend_column(conn: sqlite3.Connection) -> None:
        conn.execute('ALTER TABLE bio_templates RENAME TO bio_templates_old')
        conn.execute('''
            CREATE TABLE bio_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject TEXT NOT NULL,
                modality TEXT NOT NULL,
                device_id TEXT NOT NULL DEFAULT 'admin',
                backend TEXT NOT NULL DEFAULT 'model',
                template BLOB NOT NULL,
                quality REAL DEFAULT 0,
                digest TEXT NOT NULL,
                version INTEGER DEFAULT 1,
                meta TEXT DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(subject, modality, device_id, backend)
            )
        ''')
        conn.execute('''
            INSERT INTO bio_templates
                (subject, modality, device_id, backend, template, quality, digest,
                 version, meta, created_at, updated_at)
            SELECT subject, modality, device_id, 'model', template, quality, digest,
                   version, meta, created_at, updated_at
            FROM bio_templates_old
        ''')
        conn.execute('DROP TABLE bio_templates_old')

    # ------------------------------------------------------------------
    def save(self, subject: str, template: BioTemplate, device_id: str = 'admin',
             replace_lower_quality: bool = True, backend: Optional[str] = None,
             conn: Optional[sqlite3.Connection] = None) -> bool:
        subject = str(subject).strip()
        if not subject:
            raise ValueError('subject 不能为空')
        backend = (backend or template.meta.get('backend', 'model')).lower()
        blob = self.cipher.encrypt(template.encode())
        digest = template.digest()
        now = time.time()
        with self._txn(conn) as cur:
            row = cur.execute(
                'SELECT quality FROM bio_templates WHERE subject=? AND modality=? AND device_id=? AND backend=?',
                (subject, template.modality, device_id, backend),
            ).fetchone()
            if row and replace_lower_quality and float(row['quality']) > template.quality:
                self._log(cur, subject, template.modality, device_id,
                          f'skip-lower-quality-{backend}', template.quality)
                if conn is None:
                    cur.commit()
                return False
            cur.execute('''
                INSERT INTO bio_templates
                    (subject, modality, device_id, backend, template, quality, digest,
                     version, meta, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(subject, modality, device_id, backend) DO UPDATE SET
                    template=excluded.template, quality=excluded.quality, digest=excluded.digest,
                    version=excluded.version, meta=excluded.meta, updated_at=excluded.updated_at
            ''', (subject, template.modality, device_id, backend, blob, template.quality,
                  digest, int(template.version), json.dumps(template.meta, ensure_ascii=False), now, now))
            self._log(cur, subject, template.modality, device_id, f'upsert-{backend}', template.quality)
            if conn is None:
                cur.commit()
        return True

    def _log(self, conn, subject, modality, device_id, action, quality, detail=''):
        conn.execute(
            'INSERT INTO bio_enroll_log (subject, modality, device_id, action, quality, detail, created_at) VALUES (?,?,?,?,?,?,?)',
            (subject, modality, device_id, action, float(quality), detail, time.time()),
        )

    # ------------------------------------------------------------------
    def load(self, subject: str, modality: str, device_id: Optional[str] = None,
             backend: Optional[str] = None) -> Optional[BioTemplate]:
        sql = 'SELECT template FROM bio_templates WHERE subject=? AND modality=?'
        args: List[Any] = [subject, modality]
        if device_id:
            sql += ' AND device_id=?'
            args.append(device_id)
        if backend:
            sql += ' AND backend=?'
            args.append(backend)
        with self._lock, self._conn() as conn:
            row = conn.execute(sql + ' ORDER BY quality DESC LIMIT 1', args).fetchone()
        if not row:
            return None
        return BioTemplate.decode(self.cipher.decrypt(row['template']))

    def get_entry(self, subject: str, modality: str, device_id: Optional[str] = None,
                  backend: Optional[str] = None) -> Optional[StoredTemplate]:
        sql = 'SELECT * FROM bio_templates WHERE subject=? AND modality=?'
        args: List[Any] = [subject, modality]
        if device_id:
            sql += ' AND device_id=?'
            args.append(device_id)
        if backend:
            sql += ' AND backend=?'
            args.append(backend)
        with self._lock, self._conn() as conn:
            row = conn.execute(sql + ' ORDER BY quality DESC LIMIT 1', args).fetchone()
        if not row:
            return None
        return StoredTemplate(row['subject'], row['modality'], row['device_id'], row['backend'],
                              BioTemplate.decode(self.cipher.decrypt(row['template'])),
                              float(row['quality']), float(row['updated_at']))

    def gallery(self, modality: str, device_id: Optional[str] = None,
                backend: Optional[str] = None,
                for_device: Optional[str] = None,
                aliases: Optional[Dict[str, str]] = None) -> List[Tuple[str, BioTemplate]]:
        """返回候选模板库；``for_device`` 非空时按模板 ``device_scope`` 过滤可用设备（兼容旧全局模板）。"""
        from .device_scope import meta_allows_device
        def _row_meta_allows(row_obj, tmpl_meta) -> bool:
            if not for_device:
                return True
            if not meta_allows_device(tmpl_meta, for_device, aliases):
                return False
            try:
                sm = json.loads(row_obj['meta'] or '{}')
            except Exception:
                sm = {}
            if isinstance(sm, dict) and sm and sm != (tmpl_meta or {}):
                return bool(meta_allows_device(sm, for_device, aliases))
            return True
        sql = 'SELECT subject, template, backend, quality, meta FROM bio_templates WHERE modality=?'
        args: List[Any] = [modality]
        if device_id:
            sql += ' AND device_id=?'
            args.append(device_id)
        if backend:
            sql += ' AND backend=?'
            args.append(backend)
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()

        if backend:
            out = []
            for row in rows:
                try:
                    t = BioTemplate.decode(self.cipher.decrypt(row['template']))
                    if not _row_meta_allows(row, t.meta):
                        continue
                    out.append((row['subject'], t))
                except Exception as exc:
                    logger.warning(f'模板解码失败 {row["subject"]}/{modality}: {exc}')
            return out

        grouped: Dict[Any, List[Tuple[sqlite3.Row, BioTemplate]]] = {}
        for row in rows:
            try:
                t = BioTemplate.decode(self.cipher.decrypt(row['template']))
            except Exception as exc:
                logger.warning(f'模板解码失败 {row["subject"]}/{modality}: {exc}')
                continue
            if not _row_meta_allows(row, t.meta):
                continue
            if modality == 'fingerprint':
                # 指纹按「人 + 手指槽位」分组：同一人录入多根手指时每根都作为独立候选模板返回，
                # 1:N 检索与本人核验都能命中任意一根已录入手指（同槽位只保留质量最高/首选 sdk 的一行）。
                # 兼容旧模板：没有 finger_slot 且 backend=model 的归入空槽位。
                slot = str((t.meta or {}).get('finger_slot') or '').strip().lower()
                if not slot:
                    raw_b = str(row['backend'] or '')
                    if raw_b.startswith('model:'):
                        slot = raw_b.split(':', 1)[1]
                grouped.setdefault((row['subject'], slot), []).append((row, t))
            else:
                grouped.setdefault(row['subject'], []).append((row, t))
        out = []
        for key, entries in grouped.items():
            subject = key[0] if isinstance(key, tuple) else key
            preferred = next(((r, t) for r, t in entries if r['backend'] == 'sdk'), None)
            row_t = preferred or max(entries, key=lambda rt: rt[0]['quality'])
            out.append((subject, row_t[1]))
        return out

    def load_all(self, subject: str, modality: str, device_id: Optional[str] = None,
                 backend: Optional[str] = None) -> List[BioTemplate]:
        """返回某人在某模态下的全部模板行（按质量降序；指纹多手指核验用）。"""
        sql = 'SELECT template FROM bio_templates WHERE subject=? AND modality=?'
        args: List[Any] = [subject, modality]
        if device_id:
            sql += ' AND device_id=?'
            args.append(device_id)
        if backend:
            sql += ' AND backend=?'
            args.append(backend)
        sql += ' ORDER BY quality DESC, updated_at DESC'
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        out: List[BioTemplate] = []
        for row in rows:
            try:
                out.append(BioTemplate.decode(self.cipher.decrypt(row['template'])))
            except Exception as exc:
                logger.warning(f'模板解码失败 {subject}/{modality}: {exc}')
        return out

    def finger_slots(self, subject: str, device_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """返回某人已录入的指纹手指槽位（含质量/后端），不解密模板，仅读元数据列。"""
        from .fingerprint_slots import finger_slot_label, slot_label_from_meta
        sql = "SELECT backend, quality, meta, updated_at FROM bio_templates WHERE subject=? AND modality='fingerprint'"
        args: List[Any] = [subject]
        if device_id:
            sql += ' AND device_id=?'
            args.append(device_id)
        with self._lock, self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        best: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            try:
                meta = json.loads(row['meta'] or '{}')
            except Exception:
                meta = {}
            slot = slot_label_from_meta(meta, row['backend'])
            item = {
                'slot': slot,
                'label': finger_slot_label(slot),
                'quality': round(float(row['quality'] or 0), 3),
                'backend': str(row['backend'] or ''),
                'updated_at': float(row['updated_at'] or 0),
            }
            prev = best.get(slot)
            if prev is None or item['quality'] > prev['quality']:
                best[slot] = item
        return sorted(best.values(), key=lambda x: x['updated_at'], reverse=True)

    def subjects(self, modality: Optional[str] = None, device_id: Optional[str] = None) -> List[str]:
        sql = 'SELECT DISTINCT subject FROM bio_templates'
        cond, args = [], []
        if modality:
            cond.append('modality=?')
            args.append(modality)
        if device_id:
            cond.append('device_id=?')
            args.append(device_id)
        if cond:
            sql += ' WHERE ' + ' AND '.join(cond)
        with self._lock, self._conn() as conn:
            return [r['subject'] for r in conn.execute(sql + ' ORDER BY subject', args).fetchall()]

    def modalities_of(self, subject: str, device_id: Optional[str] = None) -> List[str]:
        sql = 'SELECT modality FROM bio_templates WHERE subject=?'
        args: List[Any] = [subject]
        if device_id:
            sql += ' AND device_id=?'
            args.append(device_id)
        with self._lock, self._conn() as conn:
            return [r['modality'] for r in conn.execute(sql, args).fetchall()]

    def delete(self, subject: str, modality: Optional[str] = None, device_id: Optional[str] = None,
               backend: Optional[str] = None, conn: Optional[sqlite3.Connection] = None) -> int:
        sql = 'DELETE FROM bio_templates WHERE subject=?'
        args: List[Any] = [subject]
        if modality:
            sql += ' AND modality=?'
            args.append(modality)
        if device_id:
            sql += ' AND device_id=?'
            args.append(device_id)
        if backend:
            sql += ' AND backend=?'
            args.append(backend)
        with self._txn(conn) as c:
            cur = c.execute(sql, args)
            n = int(cur.rowcount or 0)
            self._log(c, subject, modality or '*', device_id or '*', 'delete', 0.0, f'rows={n}')
            if conn is None:
                c.commit()
            return n

    def stats(self) -> Dict[str, Any]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                'SELECT modality, backend, COUNT(*) AS n, AVG(quality) AS q '
                'FROM bio_templates GROUP BY modality, backend'
            ).fetchall()
            total = conn.execute('SELECT COUNT(*) AS n FROM bio_templates').fetchone()['n']
        modalities: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            item = modalities.setdefault(row['modality'], {'count': 0, 'backends': {}})
            item['count'] += int(row['n'])
            item['backends'][row['backend']] = {
                'count': int(row['n']),
                'avg_quality': round(float(row['q'] or 0), 3),
            }
        return {
            'total': int(total),
            'encrypted': bool(self.cipher.enabled),
            'modalities': modalities,
        }

    def locate_gallery(self, modality: str, engine: ModalityEngine,
                       probe: BioTemplate, device_id: Optional[str] = None,
                       threshold: Optional[float] = None,
                       margin_threshold: float = 0.05,
                       for_device: Optional[str] = None,
                       aliases: Optional[Dict[str, str]] = None):
        """1:N 检索：返回最佳 MatchResult（含 margin）。``for_device`` 非空时按设备作用域过滤。"""
        backend = probe.meta.get('backend')
        if modality == 'fingerprint' and (
                not backend or str(backend) == 'model' or str(backend).startswith('model:')):
            # 指纹模板按手指槽位存为 model:<slot>，探针没有槽位概念（统一 model），
            # 1:N / 核验必须检索该人所有槽位，不能只查 backend='model' 漏掉其余手指。
            backend = None
        entries = self.gallery(modality, device_id, backend=backend,
                               for_device=for_device, aliases=aliases)
        if not entries:
            from .types import MatchResult
            return MatchResult(modality, 0.0, threshold or engine.threshold, False, '')
        from .base import TemplateGallery
        gallery = TemplateGallery(entries)
        return gallery.match(probe, engine.compare, threshold or engine.threshold, margin_threshold)
