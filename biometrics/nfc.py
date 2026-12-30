"""NFC 卡持有物认证因子（非生物特征）：卡号哈希模板、一人一卡原子换卡注销与防降级核验。

设计要点：
1. **隐私与落盘安全**：``bio_templates.meta`` 列是明文 JSON，因此 ``template.meta`` **绝不存放原始卡号
   UID**，只放 ``card_fp``（域分离 SHA-256 前 16 hex 字符）、``uid_len``、脱敏尾号 ``masked_uid``、
   用户备注 ``label``；完整哈希放在 ``arrays['uid_hash']`` 中，随整个模板 ``encode()`` 经 Fernet 加密后
   写入 ``bio_templates.template`` BLOB。比对时用 ``hmac.compare_digest`` 常量时间比较。
2. **一人一卡、卡归属唯一（v0.10.42-dev 起安全铁律）**：每张物理卡槽位 ``device_id='nfc_<card_fp>'``：
   - **一名人员名下最多只有一张有效 NFC 卡**：新卡绑定成功落库时，在**同一个 SQLite 事务**内删除本人名下
     其余全部 NFC 模板并写入新卡，被替换的旧卡即刻同步注销失效；同时由数据库部分唯一索引
     ``uq_nfc_one_card_per_subject`` 兜底跨进程并发，无法突破一人一卡；
   - **一卡全库只能归属一名人员**：部分唯一索引 ``uq_nfc_card_owner`` 保证一张物理卡只能属于一个主体，
     把别人已绑定的卡绑给另一人返回 409，不悄悄共享或抢绑；
   - **换卡失败不丢旧卡**：绑定前做覆盖涉及槽位的快照，若新卡模板或加密原始样本落盘失败，精确回滚到新卡
     绑定前状态，本人原有有效卡继续有效，绝不出现“新旧两张都失效”的锁死事故；
   - 同一张卡原地重绑（改备注 / `uid → sector_hmac` 升级 / 加密卡重发随机秘密覆盖）复用原槽位，卡数仍为 1。
3. **核验语义**：NFC 因子回答「当前刷的卡是否为本人**当前唯一绑定有效卡**且满足其安全模式」（1:1 对本人当前卡）。
   普通 IC 卡 UID 可被复制，因此 NFC（含加密卡）只能与生物因子或数字口令组成 ``all`` 多因子使用。
4. **原子性**：模板表换卡与注销在单事务提交；原始样本版本 ``bio_capture_versions`` 独立库写入失败时，
   通过事前快照同时回滚模板表与原始样本表，不留半份绑定、不注销原卡。
"""

from __future__ import annotations

import hmac
import hashlib
import json
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .base import ModalityEngine
from .enroll_tx import _CAPTURE_COLS, _TEMPLATE_COLS
from .service import EnrollResult
from .types import BioSample, BioTemplate, ModalitySpec, QualityReport

NFC_MODALITY = 'nfc'
_UID_DOMAIN = b'CaosBioGuard-NFC-v1\x00'
_HEX_RE = re.compile(r'^[0-9A-F]+$')
_CARD_SLOT_RE = re.compile(r'^nfc_[0-9a-f]{16}$')
_VALID_UID_BYTE_LENS = {4, 5, 6, 7, 8, 10}

class _NfcQualitySkipError(Exception):
    """内部控制流：同卡槽已有更高质量模板时不覆盖、不注销、不改库。"""


# NFC 绑定写事务锁（进程内串行化）；跨进程由 bio_templates 上的两个部分唯一索引兜底
_NFC_WRITE_LOCK = threading.RLock()
_NFC_UNIQUE_INDEX_READY: set = set()


def _ensure_nfc_owner_unique_index(store: Any, capture_repo: Any = None) -> bool:
    """建立 NFC 归属唯一索引 ``uq_nfc_card_owner`` 与一人一卡索引 ``uq_nfc_one_card_per_subject``。

    - ``uq_nfc_card_owner``：``(modality, device_id) WHERE modality='nfc'`` —— 一张物理卡全库最多归属一名人员；
    - ``uq_nfc_one_card_per_subject``：``(subject, modality) WHERE modality='nfc'`` —— 一名人员最多一行有效
      NFC 卡（跨进程并发与绕过 Python 锁直写 SQL 均被 SQLite 拒绝）。
    若老库升级前已存在一人多卡历史行，按「保留 ``updated_at`` 最新（同时间取 ``id`` 最大）的卡、其余注销并记审计」
    安全收敛后建索引，保证升级即满足一人一卡不变量。
    """
    key = str(getattr(store, 'db_path', ''))
    if key and key in _NFC_UNIQUE_INDEX_READY:
        return True
    try:
        with store._lock, store._conn() as conn:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_nfc_card_owner "
                "ON bio_templates(modality, device_id) WHERE modality='nfc'"
            )
            try:
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_nfc_one_card_per_subject "
                    "ON bio_templates(subject, modality) WHERE modality='nfc'"
                )
            except sqlite3.IntegrityError:
                _dedupe_legacy_subject_nfc_in_tx(conn, store, capture_repo)
                conn.commit()
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_nfc_one_card_per_subject "
                    "ON bio_templates(subject, modality) WHERE modality='nfc'"
                )
            conn.commit()
        if key:
            _NFC_UNIQUE_INDEX_READY.add(key)
        return True
    except Exception:
        return False


def _dedupe_legacy_subject_nfc_in_tx(conn: Any, store: Any, capture_repo: Any = None) -> None:
    """在事务内把一人多卡的历史遗留数据收敛为「仅保留最近更新的一张」，注销其余旧卡并留审计日志。"""
    rows = conn.execute(
        'SELECT id, subject, device_id, updated_at FROM bio_templates '
        "WHERE modality='nfc' ORDER BY subject, updated_at DESC, id DESC"
    ).fetchall()
    keep_ids: Dict[str, int] = {}
    drop_by_subj: Dict[str, List[str]] = {}
    for r in rows:
        subj = str(r['subject'])
        if subj not in keep_ids:
            keep_ids[subj] = int(r['id'])
        else:
            drop_by_subj.setdefault(subj, []).append(str(r['device_id']))
    for subj, slots in drop_by_subj.items():
        for slot in slots:
            conn.execute(
                'DELETE FROM bio_templates WHERE subject=? AND modality=? AND device_id=?',
                (subj, NFC_MODALITY, slot),
            )
            store._log(conn, subj, NFC_MODALITY, slot, 'legacy-one-card-dedupe', 0.0)
        if capture_repo is not None and hasattr(capture_repo, '_conn'):
            with capture_repo._lock, capture_repo._conn() as cconn:
                for slot in slots:
                    cconn.execute(
                        'DELETE FROM bio_capture_versions WHERE subject=? AND modality=? AND device_id=?',
                        (subj, NFC_MODALITY, slot),
                    )


def _snapshot_subject_nfc_slots(store: Any, capture_repo: Any, subject: str,
                                slots: Sequence[str]) -> Dict[str, Any]:
    """对本人 NFC 涉及的槽位做模板表 + 原始样本表全字段行级快照（供失败精确恢复原有效卡）。"""
    slots = sorted({str(s) for s in slots if s})
    trows: List[Dict[str, Any]] = []
    crows: List[Dict[str, Any]] = []
    if slots:
        qmarks = ','.join('?' for _ in slots)
        with store._lock, store._conn() as conn:
            trows = [dict(r) for r in conn.execute(
                f'SELECT * FROM bio_templates WHERE subject=? AND modality=? AND device_id IN ({qmarks})',
                (subject, NFC_MODALITY, *slots),
            ).fetchall()]
        if capture_repo is not None and hasattr(capture_repo, '_conn'):
            with capture_repo._lock, capture_repo._conn() as conn:
                crows = [dict(r) for r in conn.execute(
                    f'SELECT * FROM bio_capture_versions WHERE subject=? AND modality=? AND device_id IN ({qmarks})',
                    (subject, NFC_MODALITY, *slots),
                ).fetchall()]
    return {'subject': subject, 'slots': slots, 'templates': trows, 'captures': crows}


def _cleanup_capture_rows(capture_repo: Any, subject: str, slots: Sequence[str],
                          rows: Sequence[Dict[str, Any]]) -> None:
    """在原始样本库单事务内清理指定槽位采集版本并回插快照行（不动其他槽位）。"""
    slots = sorted({str(s) for s in slots if s})
    if capture_repo is None or not hasattr(capture_repo, '_conn') or not slots:
        return
    qmarks = ','.join('?' for _ in slots)
    cols_sql = ','.join(_CAPTURE_COLS)
    ph = ','.join('?' for _ in _CAPTURE_COLS)
    with capture_repo._lock, capture_repo._conn() as conn:
        conn.execute(
            f'DELETE FROM bio_capture_versions WHERE subject=? AND modality=? AND device_id IN ({qmarks})',
            (subject, NFC_MODALITY, *slots),
        )
        for r in rows:
            conn.execute(f'INSERT INTO bio_capture_versions ({cols_sql}) VALUES ({ph})',
                         tuple(r.get(c) for c in _CAPTURE_COLS))


def _compensate_failed_nfc_capture(store: Any, capture_repo: Any, subject: str, slot: str,
                                   our_digest: str, snap: Dict[str, Any]) -> bool:
    """模板事务已提交、后续采集样本保存失败时的跨库补偿。

    安全前提：只有当库中本人当前唯一 NFC 行仍是本次刚写入的 ``slot + our_digest``（未被并发新卡取代）时，
    才在 ``store._lock`` + 单事务内把它换回旧卡快照并恢复涉及槽位的采集版本快照；若已被并发更新的新卡取代，
    绝不删除他人刚提交的新卡，只清理本槽位残留采集版本并返回 False（调用方返回 409 并发取代）。
    """
    restored = False
    with store._lock, store._conn() as conn:
        cur = conn.execute(
            'SELECT device_id, digest FROM bio_templates WHERE subject=? AND modality=?',
            (subject, NFC_MODALITY),
        ).fetchall()
        still_mine = (len(cur) == 1 and str(cur[0]['device_id']) == slot
                      and str(cur[0]['digest']) == str(our_digest))
        if still_mine:
            conn.execute('DELETE FROM bio_templates WHERE subject=? AND modality=?', (subject, NFC_MODALITY))
            cols_sql = ','.join(_TEMPLATE_COLS)
            ph = ','.join('?' for _ in _TEMPLATE_COLS)
            for r in (snap.get('templates') or []):
                conn.execute(f'INSERT INTO bio_templates ({cols_sql}) VALUES ({ph})',
                             tuple(r.get(c) for c in _TEMPLATE_COLS))
            restored = True
    if restored:
        slots = list(snap.get('slots') or [slot])
        crows = snap.get('captures') or []
    else:
        slots = [slot]
        crows = [r for r in (snap.get('captures') or []) if str(r.get('device_id')) == slot]
    _cleanup_capture_rows(capture_repo, subject, slots, crows)
    return restored


def normalize_uid(raw: Any) -> str:
    """把卡号输入规范为大写无分隔十六进制字符串。

    支持 bytes/bytearray（直接转 hex）与字符串（容忍 ``04:A3-1B``、空格、``0x`` 前缀）。
    拒绝奇数长度、非十六进制、非标准 UID 字节长度以及全零空卡号（很多读卡器无卡时返回 ``00000000``）。
    """
    if isinstance(raw, (bytes, bytearray, memoryview)):
        b = bytes(raw)
        if len(b) not in _VALID_UID_BYTE_LENS or not any(b):
            raise ValueError('无效或全零的 NFC 卡号（UID）')
        return b.hex().upper()
    s = str(raw or '').strip()
    if not s:
        raise ValueError('卡号为空，请先刷卡或输入卡号')
    if s[:2].lower() == '0x' and len(s) > 2 and ' ' not in s[2:] and ':' not in s[2:]:
        s = s[2:]
    for sep in (':', '-', '_', '.', ' ', '\t', '\r', '\n'):
        s = s.replace(sep, '')
    s = s.upper()
    if len(s) % 2 != 0:
        raise ValueError(f'卡号十六进制位数为奇数（{len(s)} 位），请检查是否漏输一位')
    if not (8 <= len(s) <= 20):
        raise ValueError('卡号长度应为 4~10 字节（8/14/20 位十六进制常见），当前为 '
                         f'{len(s)} 位十六进制')
    if not _HEX_RE.match(s):
        raise ValueError('卡号只能包含十六进制字符（0-9、A-F）')
    if int(s, 16) == 0:
        raise ValueError('读到的卡号全为 0（通常是未感应到卡或读卡器空返回），请贴近卡片重刷')
    b = bytes.fromhex(s)
    if len(b) not in _VALID_UID_BYTE_LENS:
        raise ValueError(f'暂不支持 {len(b)} 字节长度的卡号')
    return s


def card_uid_hash(uid_hex: str) -> bytes:
    """域分离 SHA-256 卡号哈希（32 字节；跨设备一致，便于模板在端云间迁移）。"""
    u = normalize_uid(uid_hex)
    return hashlib.sha256(_UID_DOMAIN + bytes.fromhex(u)).digest()


def card_slot_device_id(uid_hex: str) -> str:
    h = card_uid_hash(uid_hex)
    return 'nfc_' + h.hex()[:16]


def _extract_uid_label(sample: Any) -> tuple[str, str, str]:
    data: Any = sample.data if isinstance(sample, BioSample) else sample
    if not isinstance(data, dict):
        raw = data if isinstance(data, (str, bytes, bytearray)) else ''
        return normalize_uid(raw), '', 'iso14443'
    uid_raw = data.get('uid') or data.get('uid_hex') or data.get('card_uid') or data.get('uid_text')
    label = str(data.get('label') or data.get('card_label') or '').strip()[:40]
    kind = str(data.get('card_kind') or data.get('card_type') or 'iso14443').strip()[:40] or 'iso14443'
    return normalize_uid(uid_raw), label, kind


class NfcEngine(ModalityEngine):
    """NFC 卡模板引擎：``extract`` 只产出哈希与脱敏信息，``compare`` 做常量时间等值比对。"""

    def __init__(self) -> None:
        self.spec = ModalitySpec(
            name=NFC_MODALITY, label='NFC 门禁卡', kind='nfc',
            description='13.56MHz IC/NFC 卡持有物因子（卡号哈希比对；卡号可被复制，建议与生物特征或口令组合多因子）',
            hardware='免驱 USB HID 键盘读卡器 / USB PC/SC 读卡器（如 ACR122U）/ PN532 串口模块',
            supports_liveness=False, default_threshold=1.0, security_level=1,
        )

    def quality(self, sample: BioSample) -> QualityReport:
        try:
            uid, _, _ = _extract_uid_label(sample)
        except Exception as exc:
            return QualityReport(score=0.0, passed=False, metrics={}, issues=[str(exc)])
        nbytes = len(uid) // 2
        return QualityReport(score=0.95, passed=True,
                             metrics={'uid_bytes': float(nbytes)}, issues=[])

    def extract(self, sample: BioSample) -> BioTemplate:
        uid, label, kind = _extract_uid_label(sample)
        h = card_uid_hash(uid)
        fp = h.hex()[:16]
        meta = {
            'nfc_v': 1,
            'uid_len': len(uid) // 2,
            'card_fp': fp,
            'masked_uid': '****' + uid[-4:],
            'label': label or f'NFC 卡(尾号 {uid[-4:]})',
            'card_kind': kind,
            'anti_clone': 'uid_sha256_domain',
        }
        arr = np.frombuffer(h, dtype=np.uint8).copy()
        return BioTemplate(modality=NFC_MODALITY, version=1,
                           arrays={'uid_hash': arr}, meta=meta, quality=0.95)

    def compare(self, a: BioTemplate, b: BioTemplate) -> float:
        ah = (a.arrays or {}).get('uid_hash')
        bh = (b.arrays or {}).get('uid_hash')
        if ah is None or bh is None or ah.shape != (32,) or bh.shape != (32,):
            return 0.0
        return 1.0 if hmac.compare_digest(bytes(ah.tobytes()), bytes(bh.tobytes())) else 0.0

    def aggregate(self, templates: Sequence[BioTemplate]) -> BioTemplate:
        valid = [t for t in templates if t is not None]
        if not valid:
            raise ValueError('没有可用的 NFC 卡样本')
        first_hash = valid[0].arrays['uid_hash'].tobytes()
        if any(t.arrays.get('uid_hash', b'').tobytes() != first_hash for t in valid[1:]):
            raise ValueError('多次读取到的卡号不一致，请确认全程只刷同一张卡')
        labels = [t.meta.get('label') for t in valid if t.meta.get('label')]
        best = valid[-1]
        return BioTemplate(
            modality=NFC_MODALITY, version=best.version,
            arrays={'uid_hash': np.frombuffer(first_hash, dtype=np.uint8).copy()},
            meta=dict(best.meta, label=(labels[-1] if labels else best.meta.get('label', 'NFC 卡'))),
            quality=max(float(t.quality) for t in valid),
        )


_ENGINE = NfcEngine()


def get_nfc_engine() -> NfcEngine:
    return _ENGINE


def _mk_out(ok: bool, code: int, error: str = '', result: Optional[EnrollResult] = None,
            capture: Any = None, rolled_back: bool = False,
            payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        'ok': bool(ok), 'code': int(code), 'error': str(error or ''), 'result': result,
        'detail': (result.detail if result is not None else {}),
        'capture': capture, 'rolled_back': bool(rolled_back), 'payload': payload,
    }


def list_nfc_cards(store: Any, subject: str) -> List[Dict[str, Any]]:
    """列出某人已绑定的全部 NFC 卡（只读明文非敏感 meta，不返回完整卡号）。"""
    subject = str(subject or '').strip()
    if not subject:
        return []
    with store._lock, store._conn() as conn:
        rows = conn.execute(
            'SELECT device_id, meta, quality, updated_at FROM bio_templates '
            'WHERE subject=? AND modality=? ORDER BY updated_at DESC',
            (subject, NFC_MODALITY),
        ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        try:
            m = json.loads(r['meta'] or '{}')
        except Exception:
            m = {}
        from .device_scope import scope_from_meta
        scope, bound = scope_from_meta(m)
        out.append({
            'device_id': str(r['device_id']),
            'label': str(m.get('label') or '未命名 NFC 卡'),
            'masked_uid': str(m.get('masked_uid') or '****'),
            'uid_len': int(m.get('uid_len') or 0),
            'card_kind': str(m.get('card_kind') or 'iso14443'),
            'security_mode': str(m.get('security_mode') or 'uid'),
            'sector': int(m.get('sector') or 0) if m.get('security_mode') == 'sector_hmac' else None,
            'device_scope': scope,
            'bound_devices': bound,
            'updated_at': float(r['updated_at'] or 0),
        })
    return out


def card_owner_subjects(store: Any, uid_hex: str) -> List[str]:
    """返回已绑定该物理卡号槽位的全部主体姓名（供写卡前归属预检与跨人冲突拦截）。"""
    try:
        slot = card_slot_device_id(uid_hex)
    except Exception:
        return []
    try:
        with store._lock, store._conn() as conn:
            rows = conn.execute(
                'SELECT DISTINCT subject FROM bio_templates WHERE modality=? AND device_id=?',
                (NFC_MODALITY, slot),
            ).fetchall()
        return sorted({str(r['subject']) for r in rows})
    except Exception:
        return []


def subject_has_encrypted_card(store: Any, subject: str) -> bool:
    subject = str(subject or '').strip()
    if not subject:
        return False
    try:
        with store._lock, store._conn() as conn:
            rows = conn.execute(
                'SELECT meta FROM bio_templates WHERE subject=? AND modality=?',
                (subject, NFC_MODALITY),
            ).fetchall()
        for r in rows:
            try:
                m = json.loads(r['meta'] or '{}')
            except Exception:
                m = {}
            if m.get('security_mode') == 'sector_hmac':
                return True
    except Exception:
        return False
    return False


def enroll_nfc_card(
    store: Any,
    capture_repo: Any,
    subject: str,
    samples: Sequence[Any],
    raw_source: Optional[bytes] = None,
    *,
    card_label: str = '',
    capture_meta: Optional[Dict[str, Any]] = None,
    require_capture: bool = True,
    security_mode: Optional[str] = None,
    sector: Optional[int] = None,
    block: Optional[int] = None,
    _card_secret: Optional[bytes] = None,
    device_scope: Optional[str] = None,
    bound_devices: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """原子绑定一张 NFC 卡（一人一卡：新卡生效即原子注销本人其余旧卡、同卡原地升级、跨人抢绑拒绝、失败回滚保旧卡、防降级）。

    ``_card_secret`` 为私有进程内参数：只允许本机 PC/SC / PN532 读卡会话现场读出后传入；
    任何 HTTP API 都不得从客户端 JSON 透传 ``_card_secret``。
    """
    subject = str(subject or '').strip()
    if not subject:
        return _mk_out(False, 400, 'subject 不能为空')
    mode = str(security_mode or ('sector_hmac' if _card_secret is not None else 'uid')).strip().lower()
    if mode not in ('uid', 'sector_hmac'):
        return _mk_out(False, 400, f'未知 NFC 绑定安全模式: {mode}')
    secret_bytes: Optional[bytes] = None
    sec_id: Tuple[int, int] = (1, 5)
    if mode == 'sector_hmac':
        if _card_secret is None:
            return _mk_out(False, 400, '扇区密钥加密绑定必须通过本机 PC/SC 或 PN532 读卡器现场读取卡内密钥，不能仅凭卡号绑定')
        try:
            from .nfc_crypto import validate_new_card_secret, validate_sector_block, sector_key_config
            secret_bytes = validate_new_card_secret(_card_secret)
            s_def = sector_key_config()['sector'] if sector is None else sector
            sec_id = validate_sector_block(s_def, block)
        except Exception as exc:
            return _mk_out(False, 422, f'加密卡参数校验失败：{exc}')

    clean_samples = [s for s in (samples or []) if s is not None]
    if not clean_samples:
        return _mk_out(False, 400, '缺少 NFC 卡号样本')
    try:
        q = _ENGINE.quality(clean_samples[0])
    except Exception as exc:
        return _mk_out(False, 422, f'卡号质量评估失败: {exc}')
    if not q.passed:
        return _mk_out(False, 422, '；'.join(q.issues) or '卡号格式无效',
                       payload={'status': 'error', 'data': {
                           'ok': False, 'subject': subject, 'modality': NFC_MODALITY,
                           'quality': q.score, 'issues': list(q.issues)}})
    try:
        templates = [_ENGINE.extract(s) for s in clean_samples]
        tmpl = _ENGINE.aggregate(templates)
    except Exception as exc:
        msg = str(exc)
        return _mk_out(False, 422, msg,
                       payload={'status': 'error', 'data': {
                           'ok': False, 'subject': subject, 'modality': NFC_MODALITY,
                           'quality': 0.0, 'issues': [msg]}})
    if mode == 'sector_hmac' and secret_bytes is not None:
        tmpl.version = 2
        tmpl.arrays['card_secret'] = np.frombuffer(bytes(secret_bytes), dtype=np.uint8).copy()
        tmpl.meta['security_mode'] = 'sector_hmac'
        tmpl.meta['sector'] = int(sec_id[0])
        tmpl.meta['block'] = int(sec_id[1])
        tmpl.meta['anti_clone'] = 'm1_sector_secret_hmac_challenge'
        tmpl.meta['card_kind'] = 'mifare_classic'
    else:
        tmpl.meta['security_mode'] = 'uid'
    if card_label and str(card_label).strip():
        tmpl.meta['label'] = str(card_label).strip()[:40]
    elif mode == 'sector_hmac' and not tmpl.meta.get('label'):
        tmpl.meta['label'] = f"加密卡(尾号 {str(tmpl.meta.get('masked_uid', '')[-4:])})"

    if device_scope is not None or bound_devices is not None:
        from .device_scope import DEVICES_SCOPE, normalize_bound_devices, normalize_scope
        sc = normalize_scope(device_scope) if device_scope is not None else 'global'
        bd = normalize_bound_devices(bound_devices or [])
        if sc == DEVICES_SCOPE and not bd:
            return _mk_out(False, 400, '选择「指定设备使用」时至少勾选一台目标设备（或包含 WEB 表示 Web 后台可用）')
        tmpl.meta['device_scope'] = sc
        tmpl.meta['bound_devices'] = bd

    # 从样本提取规范化卡号（仅用于生成加密原始记录，不写进 meta/result/payload）
    try:
        uid_hex, _, _ = _extract_uid_label(clean_samples[0])
    except Exception as exc:
        return _mk_out(False, 422, str(exc))

    slot = 'nfc_' + tmpl.meta['card_fp']
    _ensure_nfc_owner_unique_index(store, capture_repo)
    with _NFC_WRITE_LOCK:
        return _enroll_nfc_card_locked(store, capture_repo, subject, clean_samples, raw_source,
                                       tmpl, slot, uid_hex, card_label=card_label,
                                       capture_meta=capture_meta, require_capture=require_capture,
                                       mode=mode, secret_bytes=secret_bytes)


def _conflict_out_for_slot(store: Any, slot: str) -> Dict[str, Any]:
    try:
        with store._lock, store._conn() as conn:
            rows = conn.execute(
                'SELECT DISTINCT subject FROM bio_templates WHERE modality=? AND device_id=?',
                (NFC_MODALITY, slot),
            ).fetchall()
        owners = sorted({str(r['subject']) for r in rows})
    except Exception:
        owners = []
    if owners:
        msg = (f'该 NFC 卡已绑定给「{"、".join(owners)}」，一张卡只能归属一名人员；'
               '请先在原人员名下解绑该卡，再绑定给当前人员')
    else:
        msg = '该 NFC 卡正被其他绑定请求处理或已存在绑定，请刷新卡列表确认后重试'
    return _mk_out(False, 409, msg, payload={'status': 'error', 'error': msg})


def _enroll_nfc_card_locked(
    store: Any, capture_repo: Any, subject: str, clean_samples: Sequence[Any],
    raw_source: Optional[bytes], tmpl: Any, slot: str, uid_hex: str, *,
    card_label: str = '', capture_meta: Optional[Dict[str, Any]] = None, require_capture: bool = True,
    mode: str = 'uid', secret_bytes: Optional[bytes] = None,
) -> Dict[str, Any]:
    # 卡归属唯一：若该物理卡槽位已被其他主体绑定，直接拒绝且不写库
    with store._lock, store._conn() as conn:
        owner_rows = conn.execute(
            'SELECT subject, meta FROM bio_templates WHERE modality=? AND device_id=?',
            (NFC_MODALITY, slot),
        ).fetchall()
    other_owners = sorted({str(r['subject']) for r in owner_rows if str(r['subject']) != subject})
    if other_owners:
        msg = (f'该 NFC 卡已绑定给「{"、".join(other_owners)}」，一张卡只能归属一名人员；'
               '请先在原人员名下解绑该卡，再绑定给当前人员')
        return _mk_out(False, 409, msg, payload={'status': 'error', 'error': msg})

    # 防降级：已绑定为扇区密钥加密卡的槽位，禁止退回纯卡号绑定（攻击者知道卡号即可尝试降级绕过密钥）
    existing_modes = set()
    for r in owner_rows:
        if str(r['subject']) == subject:
            try:
                m = json.loads(r['meta'] or '{}')
            except Exception:
                m = {}
            existing_modes.add(str(m.get('security_mode') or 'uid'))
    if 'sector_hmac' in existing_modes and mode != 'sector_hmac':
        msg = ('该卡当前已绑定为扇区密钥加密卡，禁止降级为普通卡号绑定（防止仅凭卡号恶意降级绕过密钥校验）。'
               '如确需改回普通卡号模式，请管理员先解绑该卡后再重新绑定。')
        return _mk_out(False, 409, msg, payload={'status': 'error', 'error': msg, 'code': 'nfc_downgrade_blocked'})

    if require_capture and not raw_source:
        # 原始样本记录卡号与模式但绝不包含卡内秘密或扇区密钥
        raw_source = json.dumps({'uid': uid_hex, 'ts': time.time(), 'security_mode': mode},
                                ensure_ascii=False).encode('utf-8')

    # 一人一卡：收集本人当前全部 NFC 槽位，快照覆盖「新槽位 + 所有将被同步注销的旧槽位」，
    # 一旦后续任何一步失败，连被删旧卡的原行 id/密文/时间戳与采集版本一起精确还原。
    try:
        with store._lock, store._conn() as conn:
            subj_rows = [dict(r) for r in conn.execute(
                'SELECT device_id, meta FROM bio_templates WHERE subject=? AND modality=?',
                (subject, NFC_MODALITY),
            ).fetchall()]
    except Exception as exc:
        return _mk_out(False, 500, f'读取本人已有 NFC 绑定失败，未做任何修改: {exc}')
    old_slot_meta: Dict[str, str] = {}
    for r in subj_rows:
        did = str(r['device_id'])
        if did != slot:
            try:
                m = json.loads(r['meta'] or '{}')
            except Exception:
                m = {}
            old_slot_meta[did] = str(m.get('label') or '旧 NFC 卡')
    affected_slots = sorted(set(old_slot_meta) | {slot})
    snap = _snapshot_subject_nfc_slots(store, capture_repo, subject, affected_slots)

    # 单连接单事务：先删本人其余 NFC 卡（释放 uq_nfc_one_card_per_subject 唯一占位）→ upsert 新卡
    # → 写旧卡注销审计日志 → 校验本人 NFC 行数恰为 1；任一步异常由 sqlite3 连接上下文整体回滚，绝不部分提交。
    blob = store.cipher.encrypt(tmpl.encode())
    digest = tmpl.digest()
    now = time.time()
    meta_json = json.dumps(tmpl.meta, ensure_ascii=False)
    backend = str(tmpl.meta.get('backend') or 'model').lower()
    try:
        with store._lock, store._conn() as conn:
            prev = conn.execute(
                'SELECT quality FROM bio_templates WHERE subject=? AND modality=? AND device_id=? AND backend=?',
                (subject, NFC_MODALITY, slot, backend),
            ).fetchone()
            if prev is not None and float(prev['quality']) > float(tmpl.quality):
                raise _NfcQualitySkipError()
            conn.execute(
                'DELETE FROM bio_templates WHERE subject=? AND modality=? AND device_id != ?',
                (subject, NFC_MODALITY, slot),
            )
            conn.execute('''
                INSERT INTO bio_templates
                    (subject, modality, device_id, backend, template, quality, digest,
                     version, meta, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(subject, modality, device_id, backend) DO UPDATE SET
                    template=excluded.template, quality=excluded.quality, digest=excluded.digest,
                    version=excluded.version, meta=excluded.meta, updated_at=excluded.updated_at
            ''', (subject, NFC_MODALITY, slot, backend, blob, float(tmpl.quality),
                  digest, int(tmpl.version), meta_json, now, now))
            for old_did in sorted(old_slot_meta):
                store._log(conn, subject, NFC_MODALITY, old_did,
                           'auto-revoke-one-card-per-subject', 0.0)
            store._log(conn, subject, NFC_MODALITY, slot, f'upsert-{backend}', float(tmpl.quality))
            cnt_row = conn.execute(
                'SELECT COUNT(*) FROM bio_templates WHERE subject=? AND modality=?',
                (subject, NFC_MODALITY),
            ).fetchone()
            cnt = int(cnt_row[0] if cnt_row is not None else 0)
            if cnt != 1:
                raise RuntimeError(f'一人一卡原子事务校验失败（本人 NFC 行数={cnt}）')
    except _NfcQualitySkipError:
        return _mk_out(False, 422, '本次样本未写入模板（存储未更新），原有效卡保持不变',
                       rolled_back=False)
    except sqlite3.IntegrityError:
        # 跨进程并发抢绑同一张卡触发 uq_nfc_card_owner：with conn 已原子回滚整个事务（旧卡自动恢复），
        # 严禁再按事前快照覆盖全库（避免抹掉其他并发请求刚提交的新卡）。
        return _conflict_out_for_slot(store, slot)
    except Exception as exc:
        # 同上：单库事务异常已由 SQLite 整体回滚，采集库尚未写入任何内容
        return _mk_out(False, 500, f'NFC 模板入库失败，已回滚（原有有效卡不受影响）: {exc}', rolled_back=True)

    replaced_count = len(old_slot_meta)
    result = EnrollResult(
        ok=True, subject=subject, modality=NFC_MODALITY, quality=float(tmpl.quality),
        samples=len(clean_samples), template_bytes=tmpl.size_bytes(), issues=[],
        detail={
            'label': tmpl.meta['label'], 'masked_uid': tmpl.meta['masked_uid'],
            'card_slot': slot, 'samples_used': len(clean_samples),
            'accepted': len(clean_samples), 'saved': True,
            'security_mode': str(tmpl.meta.get('security_mode') or 'uid'),
            'one_card_per_subject': True,
            'replaced_count': replaced_count,
            'replaced_labels': list(old_slot_meta.values()),
            'message': (f'已绑定新卡并同步注销本人名下 {replaced_count} 张旧卡，旧卡即刻失效（一人一卡）'
                        if replaced_count else '已绑定 NFC 卡（一人一卡，当前唯一有效卡）'),
        },
    )

    # 模板事务已提交，接下来关联加密原始样本版本（不同 SQLite 文件）。
    # 若采集保存失败，走“仅当仍为本进程本次写入行时才恢复旧卡快照”的条件补偿；若期间被并发新卡取代，
    # 只清理本次槽位采集版本并返回 409，绝不回滚掉并发新卡。
    capture = None
    if capture_repo is not None:
        if require_capture and not raw_source:
            still = _compensate_failed_nfc_capture(store, capture_repo, subject, slot, digest, snap)
            return _mk_out(
                False, 400 if still else 409,
                ('原始采集样本缺失，已回滚本次绑定，原有效卡继续有效' if still
                 else '并发换卡：另一张新卡已同时绑定生效（一人一卡）'),
                result=result, rolled_back=still)
        if raw_source:
            try:
                entry = store.get_entry(subject, NFC_MODALITY, device_id=slot, backend=backend)
                if entry is None:
                    raise RuntimeError('写入后读取 NFC 模板为空（可能已被并发新卡取代）')
                capture = capture_repo.save_capture(
                    subject, NFC_MODALITY, raw_source, entry.template,
                    device_id=slot, image_mime='application/json',
                    meta=dict(capture_meta or {'source': 'nfc'}),
                )
                if capture is None:
                    raise RuntimeError('save_capture 未返回版本对象')
            except Exception as exc:
                still = _compensate_failed_nfc_capture(store, capture_repo, subject, slot, digest, snap)
                if still:
                    return _mk_out(False, 500,
                                   f'原始样本加密保存失败，已回滚本次绑定并恢复原有有效卡: {exc}',
                                   result=result, rolled_back=True)
                return _mk_out(False, 409,
                               '并发换卡：另一张新卡已同时绑定生效，本次已被取代（一人一卡）',
                               result=result, rolled_back=False)
            result.detail['capture'] = capture.to_dict()

    # 收尾复核：本次模板写入完成后到采集保存之间，若已被并发另一张卡合法取代，不谎称自己是当前有效卡
    try:
        with store._lock, store._conn() as conn:
            cur_fin = conn.execute(
                'SELECT device_id, digest FROM bio_templates WHERE subject=? AND modality=?',
                (subject, NFC_MODALITY),
            ).fetchall()
        if not (len(cur_fin) == 1 and str(cur_fin[0]['device_id']) == slot
                and str(cur_fin[0]['digest']) == str(digest)):
            _cleanup_capture_rows(capture_repo, subject, [slot],
                                  [r for r in (snap.get('captures') or [])
                                   if str(r.get('device_id')) == slot])
            return _mk_out(False, 409, '并发换卡：另一张新卡已同时绑定生效，本次已被取代（一人一卡）',
                           rolled_back=False)
    except Exception:
        pass

    return _mk_out(True, 200, result=result, capture=capture,
                   payload={'status': 'ok', 'data': result.to_dict()})


def delete_nfc_card(store: Any, capture_repo: Any, subject: str, card_device_id: str) -> int:
    """解绑/注销某人的 NFC 卡（一人一卡下即注销其当前唯一有效卡；``device_id`` 严格限定 ``nfc_<16hex>``，不误删其他模态）。"""
    subject = str(subject or '').strip()
    slot = str(card_device_id or '').strip()
    if not subject or not _CARD_SLOT_RE.match(slot):
        return 0
    with _NFC_WRITE_LOCK:
        if capture_repo is not None and hasattr(capture_repo, '_conn'):
            with capture_repo._lock, capture_repo._conn() as conn:
                conn.execute(
                    'DELETE FROM bio_capture_versions WHERE subject=? AND modality=? AND device_id=?',
                    (subject, NFC_MODALITY, slot),
                )
                conn.commit()
        with store._lock, store._conn() as conn:
            cur = conn.execute(
                'DELETE FROM bio_templates WHERE subject=? AND modality=? AND device_id=?',
                (subject, NFC_MODALITY, slot),
            )
            conn.commit()
            removed_t = int(cur.rowcount or 0)
        return removed_t if removed_t else 0


def verify_nfc_for_subject(
    store: Any,
    subject: str,
    sample: Any,
    *,
    nfc_challenge_store: Any = None,
    _live_card_secret: Optional[bytes] = None,
    device_id: Optional[str] = None,
    device_aliases: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """多因子核验中 ``nfc`` 因子的评估：刷卡是否为本人**当前唯一有效绑定卡**，且满足该卡的安全模式。

    - 普通 ``uid`` 卡：常量时间比对卡号哈希（本人只有一张有效卡，其余旧卡换卡时已同步注销）。
    - 加密 ``sector_hmac`` 卡：**纯卡号一律拒绝通过**（防复制、防降级）；只接受：
      1. 本机读卡器现场读出的 ``_live_card_secret``（进程内参数，HTTP 层绝不透传）；
      2. 一次性挑战应答 ``challenge_id + nonce + proof``（原子消费随机数，常量时间比对 HMAC）。
    """
    label = 'NFC 门禁卡'
    subject = str(subject or '').strip()
    try:
        uid_hex, _, _ = _extract_uid_label(sample)
        probe = _ENGINE.extract(sample)
    except Exception as exc:
        return {'factor': 'nfc', 'label': label, 'state': 'fail', 'passed': False,
                'score': 0.0, 'threshold': 1.0, 'reason': str(exc)}

    with store._lock, store._conn() as conn:
        rows = conn.execute(
            'SELECT device_id, template FROM bio_templates WHERE subject=? AND modality=?',
            (subject, NFC_MODALITY),
        ).fetchall()
    if not rows:
        return {'factor': 'nfc', 'label': label, 'state': 'fail', 'passed': False,
                'score': 0.0, 'threshold': 1.0,
                'reason': f'「{subject}」尚未绑定任何 NFC 卡，请先在管理端绑定卡片'}

    templates: List[BioTemplate] = []
    for r in rows:
        try:
            templates.append(BioTemplate.decode(store.cipher.decrypt(r['template'])))
        except Exception:
            continue
    matched = [t for t in templates if _ENGINE.compare(probe, t) >= 1.0]
    if not matched:
        return {'factor': 'nfc', 'label': label, 'state': 'fail', 'passed': False,
                'score': 0.0, 'threshold': 1.0,
                'reason': '刷入的 NFC 卡不是该人员当前绑定的有效卡（可能是换卡后已注销的旧卡、他人卡片或未绑定卡）'}

    t = matched[0]
    t_mode = str(t.meta.get('security_mode') or 'uid')
    card_lbl = str(t.meta.get('label') or 'NFC 卡')
    masked = str(t.meta.get('masked_uid') or '****')

    if device_id:
        from .device_scope import meta_allows_device
        if not meta_allows_device(t.meta, device_id, device_aliases):
            return {'factor': 'nfc', 'label': label, 'state': 'fail', 'passed': False,
                    'score': 0.0, 'threshold': 1.0, 'security_mode': t_mode,
                    'reason': f'NFC 卡「{card_lbl}」仅授权在指定设备使用，当前设备不在授权范围内',
                    'card_label': card_lbl}

    if t_mode != 'sector_hmac':
        return {'factor': 'nfc', 'label': label, 'state': 'pass', 'passed': True,
                'score': 1.0, 'threshold': 1.0,
                'security_mode': 'uid',
                'reason': f'NFC 卡核验通过（匹配已绑定卡片「{card_lbl}」{masked}）',
                'card_label': card_lbl}

    # ---- sector_hmac 加密卡核验（绝不降级到纯 UID 比对） ----
    sec_arr = (t.arrays or {}).get('card_secret')
    if sec_arr is None or getattr(sec_arr, 'shape', ()) != (16,):
        return {'factor': 'nfc', 'label': label, 'state': 'fail', 'passed': False,
                'score': 0.0, 'threshold': 1.0, 'security_mode': 'sector_hmac',
                'reason': '加密卡模板数据不完整（缺少卡内密钥字段），请管理员重新绑定该加密卡'}
    stored_secret = bytes(sec_arr.tobytes())

    if _live_card_secret is not None:
        ok_live = (isinstance(_live_card_secret, (bytes, bytearray))
                   and len(_live_card_secret) == 16
                   and hmac.compare_digest(bytes(_live_card_secret), stored_secret))
        if ok_live:
            return {'factor': 'nfc', 'label': label, 'state': 'pass', 'passed': True,
                    'score': 1.0, 'threshold': 1.0, 'security_mode': 'sector_hmac',
                    'reason': f'加密 NFC 卡核验通过（卡内密钥块实时读取匹配「{card_lbl}」{masked}）',
                    'card_label': card_lbl}
        return {'factor': 'nfc', 'label': label, 'state': 'fail', 'passed': False,
                'score': 0.0, 'threshold': 1.0, 'security_mode': 'sector_hmac',
                'reason': f'加密 NFC 卡核验失败：卡内密钥与「{card_lbl}」已登记密钥不一致（疑似复制卡或密钥已变更）'}

    data = sample.data if isinstance(sample, BioSample) and isinstance(sample.data, dict) else {}
    cid = str(data.get('challenge_id') or '').strip()
    nonce_hex = str(data.get('nonce') or '').strip()
    proof = str(data.get('proof') or '').strip().lower()
    if not cid or not nonce_hex or not proof:
        return {'factor': 'nfc', 'label': label, 'state': 'fail', 'passed': False,
                'score': 0.0, 'threshold': 1.0, 'security_mode': 'sector_hmac',
                'reason': (
                    f'「{card_lbl}」是扇区密钥加密卡，仅提供卡号不能通过（防复制/防降级）。'
                    '请在终端点「加密卡感应核验」用本机 PC/SC 或 PN532 读卡器读卡；远程客户端请走一次性 HMAC 挑战应答'
                ),
                'card_label': card_lbl}

    store_obj = nfc_challenge_store
    if store_obj is None:
        from .nfc_crypto import _GLOBAL_CHALLENGE_STORE
        store_obj = _GLOBAL_CHALLENGE_STORE
    nonce_bytes, cerr = store_obj.consume(cid, subject, nonce_hex)
    if nonce_bytes is None:
        return {'factor': 'nfc', 'label': label, 'state': 'fail', 'passed': False,
                'score': 0.0, 'threshold': 1.0, 'security_mode': 'sector_hmac',
                'reason': cerr, 'card_label': card_lbl}
    try:
        from .nfc_crypto import compute_card_proof
        expected = compute_card_proof(stored_secret, nonce_bytes, uid_hex)
    except Exception:
        return {'factor': 'nfc', 'label': label, 'state': 'fail', 'passed': False,
                'score': 0.0, 'threshold': 1.0, 'security_mode': 'sector_hmac',
                'reason': '加密卡应答参数无效（本次随机数已作废）', 'card_label': card_lbl}
    if hmac.compare_digest(expected, proof):
        return {'factor': 'nfc', 'label': label, 'state': 'pass', 'passed': True,
                'score': 1.0, 'threshold': 1.0, 'security_mode': 'sector_hmac',
                'reason': f'加密 NFC 卡挑战应答通过（卡内密钥 HMAC 匹配「{card_lbl}」{masked}，随机数已单次作废）',
                'card_label': card_lbl}
    return {'factor': 'nfc', 'label': label, 'state': 'fail', 'passed': False,
            'score': 0.0, 'threshold': 1.0, 'security_mode': 'sector_hmac',
            'reason': '加密 NFC 卡应答校验未通过（密钥不匹配或应答错误），本次随机数已作废，请重新申领后再试',
            'card_label': card_lbl}


def update_nfc_card_scope(
    store: Any,
    subject: str,
    card_device_id: str,
    device_scope: str,
    bound_devices: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """修改已绑定 NFC 卡的使用范围（全局 / 指定多设备），同时写回加密模板 meta 与明文 meta 列。"""
    from .device_scope import DEVICES_SCOPE, normalize_bound_devices, normalize_scope
    subject = str(subject or '').strip()
    slot = str(card_device_id or '').strip()
    if not subject or not _CARD_SLOT_RE.match(slot):
        raise ValueError('subject 或卡槽标识无效')
    sc = normalize_scope(device_scope)
    bd = normalize_bound_devices(bound_devices or [])
    if sc == DEVICES_SCOPE and not bd:
        raise ValueError('选择「指定设备使用」时至少指定一台设备')
    with store._lock, store._conn() as conn:
        row = conn.execute(
            'SELECT backend, template FROM bio_templates '
            'WHERE subject=? AND modality=? AND device_id=?',
            (subject, NFC_MODALITY, slot),
        ).fetchone()
    if not row:
        raise LookupError('未找到该人员的对应 NFC 卡绑定')
    tmpl = BioTemplate.decode(store.cipher.decrypt(row['template']))
    tmpl.meta['device_scope'] = sc
    tmpl.meta['bound_devices'] = bd if sc == DEVICES_SCOPE else []
    backend = str(row['backend'] or tmpl.meta.get('backend') or 'model')
    store.save(subject, tmpl, device_id=slot, replace_lower_quality=False, backend=backend)
    items = [c for c in list_nfc_cards(store, subject) if c['device_id'] == slot]
    return {'card': items[0] if items else {}, 'template': tmpl, 'backend': backend}


__all__ = [
    'NFC_MODALITY', 'NfcEngine', 'get_nfc_engine', 'normalize_uid', 'card_uid_hash',
    'card_slot_device_id', 'list_nfc_cards', 'card_owner_subjects', 'subject_has_encrypted_card',
    'enroll_nfc_card', 'delete_nfc_card', 'verify_nfc_for_subject', 'update_nfc_card_scope',
]
