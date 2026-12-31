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
        self._faces_version = 0
        self._faces_sig = None
        self._faces_last_check_mono = 0.0
        self._scope_cache: Dict[str, Tuple[float, bool, str]] = {}
        try:
            from biometrics.device_scope import local_device_context
            self.local_device_id, self.device_aliases = local_device_context(
                self.config, str(self.bio_store.db_path))
        except Exception:
            self.local_device_id = self.config.get('Kiosk', 'device_id', '') or 'admin'
            self.device_aliases = {}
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

    def _db_dd_dir(self) -> str:
        p = Path(str(self.bio_store.db_path)).resolve().parent
        return str(p)

    def _load_faces(self) -> Dict[str, np.ndarray]:
        faces: Dict[str, np.ndarray] = {}
        try:
            try:
                items = self.bio_store.gallery(
                    'face', for_device=self.local_device_id, aliases=self.device_aliases)
            except TypeError:
                items = self.bio_store.gallery('face')
            from biometrics.device_scope import local_scope_allows
            for name, template in items:
                meta = getattr(template, 'meta', {}) or {}
                if not local_scope_allows(meta, self.local_device_id, self.device_aliases):
                    continue
                embedding = template.arrays.get('embedding')
                if embedding is not None:
                    faces[str(name)] = np.asarray(embedding, dtype=np.float32)
        except Exception:
            pass
        return faces

    def subject_device_allowed(self, name: str) -> Tuple[bool, str]:
        """现场门禁放行前置判定：黑名单一律拒绝；有显式 device_scope 时须至少一条人脸允许本机。
        按人 1.0 秒短缓存，供每帧识别结果回调调用不压垮 SQLite。"""
        subj = str(name or '').strip()
        if not subj:
            return True, ''
        now = time.time()
        with self._lock:
            hit = self._scope_cache.get(subj)
            if hit and now - hit[0] < 0.5:
                return bool(hit[1]), hit[2]
        ok, reason = True, ''
        try:
            from biometrics.device_scope import is_blacklisted_subject, local_scope_allows, scope_from_meta
            if is_blacklisted_subject(subj, db_dir=self._db_dd_dir(), config_manager=self.config):
                ok, reason = False, '黑名单人员，禁止通行'
            elif hasattr(self.bio_store, '_conn'):
                try:
                    import json as _json
                    with self.bio_store._lock, self.bio_store._conn() as _c:
                        _rows = _c.execute(
                            "SELECT meta FROM bio_templates WHERE subject=? AND modality='face'",
                            (subj,)).fetchall()
                    if _rows:
                        any_allow = False
                        has_explicit_scope = False
                        for _r in _rows:
                            try:
                                _m = _json.loads(_r['meta'] or '{}')
                            except Exception:
                                _m = {}
                            _sc, _ = scope_from_meta(_m)
                            if _sc == 'devices':
                                has_explicit_scope = True
                            if local_scope_allows(_m, self.local_device_id, self.device_aliases):
                                any_allow = True
                        # 仅有显式限定设备的模板且无一允许本机时才拒绝；全为历史全局默认模板则放行
                        if has_explicit_scope and not any_allow:
                            # 也可能存在一条无 scope 的全局行，any_allow 已覆盖该行
                            ok, reason = False, '该人员人脸未授权在当前设备使用'
                except Exception:
                    raise
        except Exception as exc:
            ok, reason = False, f'权限状态读取异常，拒绝放行（{exc}）'
        with self._lock:
            self._scope_cache[subj] = (now, bool(ok), reason)
            if len(self._scope_cache) > 2048:
                self._scope_cache.clear()
        return bool(ok), reason

    def maybe_reload_faces(self, max_age: float = 2.5, force: bool = False) -> bool:
        """按文件 mtime/size 签名 + 节流低频感知生物库/角色/名单变更，重载人脸 gallery。"""
        now_m = time.monotonic()
        interval = max(0.3, min(0.6, float(max_age) / 2.0))
        if not force and (now_m - self._faces_last_check_mono) < interval:
            return False
        self._faces_last_check_mono = now_m
        dd = Path(self._db_dd_dir())
        base_root = dd.parent
        sig_parts = []
        raw_paths = [
            dd / 'biometrics.db', dd / 'biometrics.db-wal',
            dd / 'admin_roles.json', base_root / 'dd' / 'admin_roles.json',
            dd / 'records.db', dd / 'records.db-wal',
            # faces 镜像与 admin 旧表的真实位置在 <root>/sideUI/dd/records.db（不是根 dd/records.db）
            base_root / 'sideUI' / 'dd' / 'records.db',
            base_root / 'sideUI' / 'dd' / 'records.db-wal',
        ]
        if os.environ.get('CAOS_DATA_DIR'):
            p_extra = Path(str(os.environ['CAOS_DATA_DIR'])) / 'sideUI' / 'dd'
            raw_paths.extend([p_extra / 'records.db', p_extra / 'records.db-wal'])
        uniq_paths = list(dict.fromkeys(str(p) for p in raw_paths))
        sig_parts = []
        for p_str in uniq_paths:
            fp = Path(p_str)
            try:
                st = fp.stat()
                sig_parts.append((str(fp), st.st_mtime_ns, st.st_size))
            except Exception:
                sig_parts.append((str(fp), 0, 0))
        sig = tuple(sig_parts)
        if not force and sig == self._faces_sig:
            return False
        faces = self._load_faces()
        with self._lock:
            self._faces = faces
            self._faces_version = getattr(self, '_faces_version', 0) + 1
            self._faces_sig = sig
            self._scope_cache.clear()
        try:
            from biometrics.device_scope import clear_scope_caches
            clear_scope_caches()
        except Exception:
            pass
        return True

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
        self.bio_store.save(name, template, device_id=device_id, replace_lower_quality=False)
        with self._lock:
            self._faces[name] = np.asarray(embedding, dtype=np.float32)
            self._faces_version = getattr(self, '_faces_version', 0) + 1
            self._faces_sig = None
            self._scope_cache.clear()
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

    def _invalidate_faces_cache(self, name: str, remove_face: bool = False) -> None:
        with self._lock:
            removed = False
            if remove_face and name in self._faces:
                del self._faces[name]
                removed = True
            if hasattr(self, '_scope_cache') and isinstance(self._scope_cache, dict):
                self._scope_cache.clear()
            if removed or remove_face:
                self._faces_version = getattr(self, '_faces_version', 0) + 1
                self._faces_sig = None
                try:
                    self._persist()
                except Exception:
                    pass

    @staticmethod
    def feature_modality_label(modality: str) -> str:
        labels = {
            'face': '人脸',
            'fingerprint': '指纹',
            'nfc': 'NFC 门禁卡',
            'signature': '手写签名',
            'voiceprint': '声纹',
            'voice_challenge': '声纹·数字口令挑战',
        }
        if modality in labels:
            return labels[modality]
        try:
            from biometrics.mfa import FACTOR_DEFS
            for d in FACTOR_DEFS:
                if str(d.get('modality') or '') == modality:
                    return str(d.get('label') or modality)
        except Exception:
            pass
        return modality

    def list_subject_features(self, name: str) -> List[Dict[str, Any]]:
        """列出某个人已录入的单个特征项（供边缘管理台逐项查看/删除）。

        粒度：人脸整项；指纹按左右手+手指槽位逐根列出；NFC 按卡列出；
        签名/声纹/厂商模态按模态各列一项。不返回模板内容与敏感凭证。
        """
        from collections import Counter
        name = str(name or '').strip()
        if not name:
            return []
        mod_rows: List[str] = []
        try:
            if self.bio_store:
                mod_rows = list(self.bio_store.modalities_of(name) or [])
        except Exception:
            mod_rows = []
        counts = Counter(mod_rows)
        items: List[Dict[str, Any]] = []

        has_face = counts.get('face', 0) > 0
        if not has_face:
            try:
                has_face = self.embedding(name) is not None
            except Exception:
                has_face = False
        if has_face:
            items.append({
                'key': 'face', 'kind': 'face', 'modality': 'face',
                'label': '人脸', 'detail': '用于刷脸核验',
                'count': max(1, int(counts.get('face', 1))),
            })

        if counts.get('fingerprint', 0) > 0:
            slots: List[Dict[str, Any]] = []
            try:
                if self.bio_store:
                    slots = list(self.bio_store.finger_slots(name) or [])
            except Exception:
                slots = []
            if slots:
                for s in slots:
                    slot = str(s.get('slot') or '')
                    backend = str(s.get('backend') or 'model')
                    label = str(s.get('label') or '').strip() or (
                        '未指定手指（旧模板）' if not slot else slot)
                    q = float(s.get('quality') or 0.0)
                    items.append({
                        'key': f'fingerprint:{backend}',
                        'kind': 'fingerprint',
                        'modality': 'fingerprint',
                        'backend': backend,
                        'slot': slot,
                        'label': f'指纹 · {label}',
                        'detail': f'质量 {q:.2f}' if q > 0 else '已录入',
                        'count': 1,
                    })
            else:
                items.append({
                    'key': 'fingerprint',
                    'kind': 'fingerprint',
                    'modality': 'fingerprint',
                    'backend': '',
                    'slot': '',
                    'label': '指纹',
                    'detail': f"{int(counts['fingerprint'])} 条模板",
                    'count': int(counts['fingerprint']),
                })

        if counts.get('nfc', 0) > 0:
            cards: List[Dict[str, Any]] = []
            try:
                from biometrics import nfc as nfc_mod
                if self.bio_store:
                    cards = list(nfc_mod.list_nfc_cards(self.bio_store, name) or [])
            except Exception:
                cards = []
            for c in cards:
                dev = str(c.get('device_id') or '')
                card_label = str(c.get('label') or '未命名 NFC 卡')
                masked = str(c.get('masked_uid') or '****')
                items.append({
                    'key': f'nfc:{dev}',
                    'kind': 'nfc',
                    'modality': 'nfc',
                    'device_id': dev,
                    'label': f'NFC 门禁卡 · {card_label}',
                    'detail': f'卡号 {masked}',
                    'count': 1,
                })
            if not cards:
                items.append({
                    'key': 'nfc',
                    'kind': 'nfc',
                    'modality': 'nfc',
                    'device_id': '',
                    'label': 'NFC 门禁卡',
                    'detail': f"{int(counts['nfc'])} 张卡",
                    'count': int(counts['nfc']),
                })

        for mod in sorted(counts):
            if mod in ('face', 'fingerprint', 'nfc'):
                continue
            n = int(counts.get(mod, 0))
            if n <= 0:
                continue
            items.append({
                'key': f'modality:{mod}',
                'kind': 'modality',
                'modality': mod,
                'label': self.feature_modality_label(mod),
                'detail': f'{n} 条模板',
                'count': n,
            })
        return items

    def delete_subject_feature(self, name: str, item: Dict[str, Any]) -> int:
        """只删除指定人员的某一个特征项，保留其他特征；返回删除的模板行数。"""
        name = str(name or '').strip()
        if not name or not isinstance(item, dict):
            return 0
        kind = str(item.get('kind') or '')
        modality = str(item.get('modality') or '')
        if kind == 'face' or modality == 'face':
            return self.remove_face(name)
        if kind == 'nfc' or modality == 'nfc':
            slot = str(item.get('device_id') or '').strip()
            if not self.bio_store:
                return 0
            if slot:
                try:
                    from biometrics import nfc as nfc_mod
                    return int(nfc_mod.delete_nfc_card(
                        self.bio_store, getattr(self, 'capture_repo', None), name, slot) or 0)
                except Exception:
                    return 0
            # 没有精确卡槽时退回按模态清理（只清 NFC，不影响其他模态）
            modality = 'nfc'
        if not self.bio_store:
            return 0
        if kind == 'fingerprint' or modality == 'fingerprint':
            backend = str(item.get('backend') or '').strip()
            try:
                if backend:
                    n = int(self.bio_store.delete(name, 'fingerprint', backend=backend) or 0)
                else:
                    n = int(self.bio_store.delete(name, 'fingerprint') or 0)
            except Exception:
                n = 0
            # 仅当此人已无任何指纹模板时，再清理指纹原始样本记录，避免误删其他手指的存档
            try:
                left = self.bio_store.modalities_of(name)
                if 'fingerprint' not in left and getattr(self, 'capture_repo', None):
                    self.capture_repo.delete_all(name, 'fingerprint')
            except Exception:
                pass
            self._invalidate_faces_cache(name, remove_face=False)
            return n
        if not modality:
            return 0
        try:
            n = int(self.bio_store.delete(name, modality) or 0)
        except Exception:
            n = 0
        try:
            if getattr(self, 'capture_repo', None):
                self.capture_repo.delete_all(name, modality)
        except Exception:
            pass
        self._invalidate_faces_cache(name, remove_face=False)
        return n

    def remove_face(self, name: str) -> int:
        """只删除某人的人脸模板（含本地底图与样本存档），保留多模态特征。"""
        name = str(name or '').strip()
        if not name:
            return 0
        n = 0
        if getattr(self, 'bio_store', None):
            try:
                n = int(self.bio_store.delete(name, 'face') or 0)
            except Exception:
                n = 0
        self._invalidate_faces_cache(name, remove_face=True)
        for ext in ('.jpg', '.png', '.jpeg'):
            try:
                p = self.images_dir / f'{name}{ext}'
                if p.exists():
                    p.unlink()
            except Exception:
                pass
        try:
            if getattr(self, 'capture_repo', None):
                self.capture_repo.delete_all(name, 'face')
        except Exception:
            pass
        return n

    def remove(self, name: str) -> None:
        """删除整个主体及其全部特征（人脸、多模态模板与原始样本）。"""
        self._invalidate_faces_cache(name, remove_face=True)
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
        try:
            if getattr(self, 'capture_repo', None):
                self.capture_repo.delete_all(name)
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
