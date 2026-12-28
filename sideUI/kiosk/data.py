"""Kiosk 数据层：配置、考勤事件库、主体仓库（人脸 + 多模态模板）。"""

from __future__ import annotations

import csv
import json
import logging
import os
import pickle
from safe_serialization import safe_pickle_load
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from biometrics import BioTemplate, BioTemplateStore, CaptureRepository

ROOT = Path(__file__).resolve().parents[2]
from biometrics.paths import data_dir as _default_data_dir
DD_DIR = _default_data_dir()
DD_DIR.mkdir(parents=True, exist_ok=True)


class KioskConfig:
    """只读写 UI/Kiosk 相关键，避免碰云端隐私配置。"""

    def __init__(self, path: Optional[Path] = None):
        import configparser
        self._lock = threading.RLock()
        if path is None:
            env_path = os.environ.get('CAOS_EDGE_CONFIG', '').strip()
            if env_path:
                path = Path(env_path)
            else:
                from config_paths import edge_config_path, ensure_runtime_configs
                ensure_runtime_configs()
                path = edge_config_path()
        self.path = Path(path)
        self._parser = configparser.ConfigParser()
        if self.path.exists():
            self._parser.read(self.path, encoding='utf-8')
        self._defaults()

    def _defaults(self) -> None:
        self._ensure('UI', {'theme': 'obsidian', 'app': 'terminal',
                            'cursor_hide_timeout_ms': '5000'})
        self._ensure('Kiosk', {
            'camera_index': '0',
            'fullscreen': '1',
            'threshold': '0.40',
            'liveness_mode': 'strict',
            'liveness_threshold': '0.60',
            'infer_fps': '0',
            'idle_fps': '1',
            'ort_threads': '0',
            'cooldown': '3.0',
            'device_id': 'EDGE-KIOSK-01',
            'company': 'Caos BioGuard',
            'admin_pin': '',
        })
        # 摄像头：auto 即可跨平台；插着 USB 用 USB，树莓派没 V4L2 节点走 CSI
        self._ensure('Camera', {
            'backend': 'auto',
            'index': '0',
            'width': '1280',
            'height': '720',
            'color': 'auto',
            'fourcc': 'MJPG',
            'pipeline': '',
        })
        self._ensure('Startup', {'autostart': '0', 'force_fullscreen': '1'})

    def _ensure(self, section: str, values: Dict[str, str]) -> None:
        if section not in self._parser:
            self._parser[section] = {}
        for k, v in values.items():
            if k not in self._parser[section]:
                self._parser[section][k] = v

    def reload(self) -> None:
        """从磁盘重读 config.ini（后台改完配置后，端侧无需重启即可生效）。"""
        import configparser
        parser = configparser.ConfigParser()
        if self.path.exists():
            parser.read(self.path, encoding='utf-8')
        with self._lock:
            self._parser = parser
            self._defaults()

    def get(self, section: str, key: str, fallback: str = '') -> str:
        with self._lock:
            return self._parser.get(section, key, fallback=fallback)

    def get_int(self, section: str, key: str, fallback: int = 0) -> int:
        try:
            return int(float(self.get(section, key, str(fallback))))
        except Exception:
            return fallback

    def get_float(self, section: str, key: str, fallback: float = 0.0) -> float:
        try:
            return float(self.get(section, key, str(fallback)))
        except Exception:
            return fallback

    def get_bool(self, section: str, key: str, fallback: bool = False) -> bool:
        return self.get(section, key, '1' if fallback else '0').strip().lower() in ('1', 'true', 'yes', 'on')

    def get_section(self, section: str) -> Dict[str, str]:
        with self._lock:
            if not self._parser.has_section(section):
                return {}
            return dict(self._parser[section])

    def get_encryption_key(self) -> str:
        with self._lock:
            return (os.environ.get('CAOS_ENCRYPTION_KEY')
                    or (self._parser.get('Security', 'encryptionkey')
                        if self._parser.has_option('Security', 'encryptionkey') else '')
                    or self._parser.get('Security', 'EncryptionKey', fallback=''))

    def set(self, section: str, key: str, value: Any) -> None:
        with self._lock:
            if section not in self._parser:
                self._parser[section] = {}
            self._parser[section][key] = str(value)
            with open(self.path, 'w', encoding='utf-8') as f:
                self._parser.write(f)


@dataclass
class EdgeEvent:
    ts: float
    subject: str
    modality: str
    score: float
    liveness: float
    passed: bool
    device_id: str = ''
    detail: str = ''
    snapshot: str = ''

    @property
    def time_text(self) -> str:
        return datetime.fromtimestamp(self.ts).strftime('%H:%M:%S')

    @property
    def date_text(self) -> str:
        return datetime.fromtimestamp(self.ts).strftime('%Y-%m-%d')

    @property
    def result_text(self) -> str:
        return '通过' if self.passed else '拒绝'


class EventStore:
    """本地考勤/门禁事件库（WAL，线程安全）。"""

    def __init__(self, db_path: Optional[Path] = None, retention_days: float = 90.0, max_rows: int = 200000):
        self.path = Path(db_path or (DD_DIR / 'kiosk_events.db'))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.retention_days = max(0.0, float(retention_days))
        self.max_rows = max(0, int(max_rows))
        self._last_prune_ts = 0.0
        self._closed = False
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute('PRAGMA busy_timeout=5000')
        self._conn.execute('PRAGMA journal_mode=WAL')
        self._conn.execute('''
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                subject TEXT NOT NULL,
                modality TEXT NOT NULL,
                score REAL DEFAULT 0,
                liveness REAL DEFAULT 0,
                passed INTEGER DEFAULT 0,
                device_id TEXT DEFAULT '',
                detail TEXT DEFAULT '',
                snapshot TEXT DEFAULT ''
            )''')
        self._conn.execute('CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC)')
        self._conn.commit()

    def add(self, event: EdgeEvent) -> int:
        with self._lock:
            cur = self._conn.execute(
                'INSERT INTO events(ts,subject,modality,score,liveness,passed,device_id,detail,snapshot) '
                'VALUES(?,?,?,?,?,?,?,?,?)',
                (event.ts, event.subject, event.modality, event.score, event.liveness,
                 int(event.passed), event.device_id, event.detail, event.snapshot))
            self._conn.commit()
            row_id = int(cur.lastrowid)
            self._maybe_prune()
            return row_id

    def _maybe_prune(self) -> None:
        if not self._closed and (time.time() - self._last_prune_ts) >= 3600.0:
            self.prune(force=False)

    def prune(self, force: bool = False) -> Dict[str, int]:
        """按保留天数与最大行数分批清理边缘事件，防止 7x24 运行撑爆 SD 卡/磁盘。

        默认每小时最多自动执行一次（force=True 立即执行）；分批删除避免长事务锁库。
        """
        stats = {'deleted_old': 0, 'deleted_over': 0}
        with self._lock:
            if self._closed:
                return stats
            now = time.time()
            if not force and (now - self._last_prune_ts) < 3600.0:
                return stats
            self._last_prune_ts = now
            try:
                if self.retention_days > 0:
                    cutoff = now - self.retention_days * 86400.0
                    while True:
                        cur = self._conn.execute(
                            'DELETE FROM events WHERE id IN '
                            '(SELECT id FROM events WHERE ts < ? ORDER BY ts ASC LIMIT 2000)',
                            (cutoff,),
                        )
                        n = int(cur.rowcount or 0)
                        stats['deleted_old'] += n
                        if n < 2000:
                            break
                if self.max_rows > 0:
                    cur = self._conn.execute(
                        'DELETE FROM events WHERE id IN '
                        '(SELECT id FROM events ORDER BY ts DESC, id DESC LIMIT -1 OFFSET ?)',
                        (self.max_rows,),
                    )
                    stats['deleted_over'] = max(0, int(cur.rowcount or 0))
                self._conn.commit()
            except Exception as exc:
                try:
                    self._conn.rollback()
                except Exception:
                    pass
                logging.getLogger(__name__).debug('EventStore prune skipped: %s', exc)
        return stats

    def recent(self, limit: int = 80, result: str = '', modality: str = '') -> List[EdgeEvent]:
        sql = 'SELECT ts,subject,modality,score,liveness,passed,device_id,detail,snapshot FROM events WHERE 1=1'
        params: list = []
        if result == 'pass':
            sql += ' AND passed=1'
        elif result == 'deny':
            sql += ' AND passed=0'
        if modality:
            sql += ' AND modality=?'
            params.append(modality)
        sql += ' ORDER BY ts DESC LIMIT ?'
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [EdgeEvent(*r) for r in rows]

    def stats_today(self) -> Dict[str, int]:
        start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self._lock:
            total = self._conn.execute('SELECT COUNT(*) FROM events WHERE ts>=?', (start,)).fetchone()[0]
            passed = self._conn.execute('SELECT COUNT(*) FROM events WHERE ts>=? AND passed=1',
                                        (start,)).fetchone()[0]
        return {'total': total, 'passed': passed, 'denied': total - passed}

    def export_csv(self, target: Path, limit: int = 5000) -> Path:
        rows = self.recent(limit=limit)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, 'w', newline='', encoding='utf-8-sig') as f:
            writer = csv.writer(f)
            writer.writerow(['时间', '主体', '模态', '分数', '活体', '结果', '设备', '详情'])
            for e in rows:
                writer.writerow([datetime.fromtimestamp(e.ts).strftime('%Y-%m-%d %H:%M:%S'),
                                 e.subject, e.modality, f'{e.score:.3f}', f'{e.liveness:.3f}',
                                 e.result_text, e.device_id, e.detail])
        return target

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()


class SubjectRepository:
    """统一主体视图：人脸库（兼容旧 pkl）+ 多模态模板库。"""

    def __init__(self, config: Optional[KioskConfig] = None):
        self.config = config or KioskConfig()
        self.face_db_path = Path(self.config.get('Paths', 'face_database', str(DD_DIR / 'face_database.pkl')))
        if not self.face_db_path.is_absolute():
            self.face_db_path = ROOT / self.face_db_path
        self._lock = threading.RLock()
        self.images_dir = self.face_db_path.parent / 'face_images'
        self.images_dir.mkdir(parents=True, exist_ok=True)
        self.bio_store = BioTemplateStore(
            str(DD_DIR / 'biometrics.db'), config_manager=self.config
        )
        self._migrate_legacy_face_pkl()
        self._faces: Dict[str, np.ndarray] = self._load_faces()
        self.capture_repo = CaptureRepository(
            str(DD_DIR / 'capture_versions.db'), config_manager=self.config
        )

    def _load_legacy_pkl(self) -> Dict[str, np.ndarray]:
        if not self.face_db_path.exists():
            return {}
        try:
            with open(self.face_db_path, 'rb') as f:
                data = safe_pickle_load(f)
            return {str(k): np.asarray(v, dtype=np.float32) for k, v in data.items()}
        except Exception:
            return {}

    def _migrate_legacy_face_pkl(self) -> None:
        try:
            if self.bio_store.subjects('face'):
                return
        except Exception:
            return
        legacy = self._load_legacy_pkl()
        for name, embedding in legacy.items():
            template = BioTemplate(
                'face',
                arrays={'embedding': np.asarray(embedding, dtype=np.float32)},
                quality=0.7,
                meta={'source': 'legacy-pkl-migration'},
            )
            self.bio_store.save(name, template, device_id='legacy')

    def _load_faces(self) -> Dict[str, np.ndarray]:
        faces: Dict[str, np.ndarray] = {}
        try:
            for name, template in self.bio_store.gallery('face'):
                embedding = template.arrays.get('embedding')
                if embedding is not None:
                    faces[str(name)] = np.asarray(embedding, dtype=np.float32)
        except Exception:
            pass
        return faces

    def _persist(self) -> None:
        # 人脸模板以加密 BioTemplateStore 为权威库，不再写入明文 pkl。
        return None

    def names(self) -> List[str]:
        with self._lock:
            names = set(self._faces.keys())
        if self.bio_store:
            try:
                names.update(self.bio_store.subjects())
            except Exception:
                pass
        return sorted(names)

    def embedding(self, name: str) -> Optional[np.ndarray]:
        with self._lock:
            emb = self._faces.get(name)
        return emb.copy() if emb is not None else None

    def gallery(self) -> Tuple[List[str], Optional[np.ndarray]]:
        with self._lock:
            names = list(self._faces.keys())
            if not names:
                return [], None
            mat = np.stack([self._faces[n] for n in names]).astype(np.float32)
        return names, mat

    def add_face(self, name: str, embedding: np.ndarray, image: Optional[np.ndarray] = None,
                 quality: float = 0.8) -> None:
        if image is None:
            raise ValueError('人脸录入必须提供原始采集图片')
        import cv2
        ok, buffer = cv2.imencode('.jpg', image, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if not ok:
            raise RuntimeError('原始人脸图片编码失败')
        image_bytes = buffer.tobytes()
        device_id = self.config.get('Kiosk', 'device_id', 'EDGE-KIOSK-01')
        template = BioTemplate(
            'face',
            arrays={'embedding': np.asarray(embedding, dtype=np.float32)},
            quality=float(quality),
            meta={'source': 'kiosk_face_enroll'},
        )
        self.bio_store.save(name, template, device_id=device_id)
        with self._lock:
            self._faces[name] = np.asarray(embedding, dtype=np.float32)
        self._push_face_to_cloud(name, embedding, image)
        self.capture_repo.save_capture(
            name, 'face', image_bytes, template,
            device_id=device_id,
            image_mime='image/jpeg',
            meta={'source': 'kiosk_face_enroll'},
        )

    def _push_face_to_cloud(self, name: str, embedding, image=None) -> None:
        """录入后尽力推到云端；未绑定/离线只影响云端可见性，不影响本机录入。"""
        try:
            from sideUI.cloud_sync import CloudSyncClient
            client = CloudSyncClient(self.config)
            if not client.enabled():
                return
            ok, msg = client.push_face(name, np.asarray(embedding, dtype=np.float32),
                                       image=image,
                                       metadata={'source': 'kiosk_face_enroll'})
            logger = logging.getLogger(__name__)
            (logger.info if ok else logger.warning)(f'[cloud] 人脸同步 {name}: {msg}')
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning(f'[cloud] 人脸同步异常 {name}: {exc}')

    def remove(self, name: str) -> None:
        with self._lock:
            if name in self._faces:
                del self._faces[name]
                self._persist()
        for ext in ('.jpg', '.png', '.jpeg'):
            p = self.images_dir / f'{name}{ext}'
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                pass
        if self.bio_store:
            try:
                self.bio_store.delete(name)
            except Exception:
                pass

    def image_path(self, name: str) -> Optional[Path]:
        key = name.replace('/', '_')
        for ext in ('.jpg', '.png', '.jpeg'):
            p = self.images_dir / f'{key}{ext}'
            if p.exists():
                return p
        return None

    def save_image(self, name: str, image: np.ndarray) -> Optional[Path]:
        try:
            import cv2
            target = self.images_dir / f'{name}.jpg'
            cv2.imwrite(str(target), image, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
            return target
        except Exception:
            return None

    def bio_summary(self) -> Dict[str, int]:
        if not self.bio_store:
            return {}
        try:
            stats = self.bio_store.stats()
            return stats.get('by_modality', {}) if isinstance(stats, dict) else {}
        except Exception:
            return {}
