"""端侧管理员的两种认证：口令（PIN）与人脸 1:1。

安全约定
--------
- 口令只以 PBKDF2-SHA256（20 万次迭代）哈希落盘，比较使用常量时间函数；
- 连续 5 次失败锁定 30 秒（仅内存，重启即解除，避免把设备永久锁死）；
- 管理员人脸单独存放在 ``dd/admin_face.npz``，**不进入通行人员库**，
  不会因为管理员脸被录入而让本人可以刷脸开门；
- 人脸模板只存 512 维向量与质量分，不存原图。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FACE_PATH = ROOT / 'dd' / 'admin_face.npz'

PIN_MIN, PIN_MAX = 4, 8
MAX_ATTEMPTS = 5
LOCK_SECONDS = 30.0
_FACE_THRESHOLD = 0.55


# ---------------------------------------------------------------------------
# 口令
# ---------------------------------------------------------------------------
def hash_pin(pin: str, iterations: int = 200_000) -> str:
    salt = secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac('sha256', pin.encode('utf-8'),
                                 bytes.fromhex(salt), iterations).hex()
    return f'pbkdf2${iterations}${salt}${digest}'


def verify_pin_hash(pin: str, stored: str) -> bool:
    if not stored:
        return False
    if not stored.startswith('pbkdf2$'):
        # 兼容旧版明文 PIN，校验通过后由调用方升级为哈希
        return hmac.compare_digest(pin, stored)
    try:
        _algorithm, iterations, salt, digest = stored.split('$')
        expected = hashlib.pbkdf2_hmac('sha256', pin.encode('utf-8'),
                                       bytes.fromhex(salt), int(iterations)).hex()
        return hmac.compare_digest(digest, expected)
    except (TypeError, ValueError):
        return False


def is_legacy_pin(stored: str) -> bool:
    return bool(stored) and not stored.startswith('pbkdf2$')


def validate_pin(pin: str) -> str:
    """返回错误提示；空字符串表示合法。"""
    if not pin or not pin.isdigit():
        return '口令只能由数字组成'
    if not (PIN_MIN <= len(pin) <= PIN_MAX):
        return f'口令长度需为 {PIN_MIN}–{PIN_MAX} 位数字'
    if len(set(pin)) == 1:
        return '口令不能是同一个数字重复'
    return ''


class AdminAuth:
    """管理员认证状态机（口令 + 人脸），不依赖任何 UI。"""

    def __init__(self, config, face_path: Optional[Path] = None) -> None:
        self.config = config
        self.face_path = Path(face_path or DEFAULT_FACE_PATH)
        self._attempts = 0
        self._locked_until = 0.0
        self._face_cache: Optional[Dict[str, Any]] = None

    # -- 口令 ------------------------------------------------------------
    def _stored_pin(self) -> str:
        return (self.config.get('Terminal', 'admin_pin', '').strip()
                or self.config.get('Kiosk', 'admin_pin', '').strip())

    def has_pin(self) -> bool:
        return bool(self._stored_pin())

    def pin_length(self) -> int:
        """只用于界面提示，返回已设置口令的长度；无法得知时给 6。"""
        stored = self._stored_pin()
        return PIN_MAX if is_legacy_pin(stored) else 6

    def set_pin(self, pin: str) -> None:
        error = validate_pin(pin)
        if error:
            raise ValueError(error)
        self.config.set('Terminal', 'admin_pin', hash_pin(pin))
        self.reset_attempts()

    def verify_pin(self, pin: str) -> bool:
        stored = self._stored_pin()
        ok = verify_pin_hash(pin, stored)
        if ok and is_legacy_pin(stored):
            # 首次成功即升级为哈希，之后不再留存明文
            self.config.set('Terminal', 'admin_pin', hash_pin(pin))
        return ok

    # -- 失败节流 --------------------------------------------------------
    def locked_for(self) -> float:
        return max(0.0, self._locked_until - time.time())

    def register_failure(self) -> int:
        self._attempts += 1
        if self._attempts >= MAX_ATTEMPTS:
            self._locked_until = time.time() + LOCK_SECONDS
            self._attempts = 0
        return max(0, MAX_ATTEMPTS - self._attempts)

    def reset_attempts(self) -> None:
        self._attempts = 0
        self._locked_until = 0.0

    @property
    def remaining_attempts(self) -> int:
        return max(0, MAX_ATTEMPTS - self._attempts)

    # -- 管理员人脸 ------------------------------------------------------
    def has_face(self) -> bool:
        return bool(self.face_embedding() is not None)

    def face_embedding(self) -> Optional[np.ndarray]:
        data = self._load_face()
        if not data:
            return None
        emb = data.get('embedding')
        if emb is None:
            return None
        return np.asarray(emb, dtype=np.float32).reshape(-1)

    def _load_face(self) -> Optional[Dict[str, Any]]:
        if self._face_cache is not None:
            return self._face_cache
        if not self.face_path.exists():
            return None
        try:
            with np.load(self.face_path, allow_pickle=False) as data:
                self._face_cache = {k: data[k] for k in data.files}
            return self._face_cache
        except Exception:
            return None

    def save_face(self, embedding: np.ndarray, quality: float = 0.8) -> None:
        emb = np.asarray(embedding, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(emb)) or 1.0
        emb = emb / norm
        self.face_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(self.face_path, embedding=emb,
                            quality=np.float32(quality), ts=np.float64(time.time()),
                            version=np.int32(1))
        try:
            os.chmod(self.face_path, 0o600)
        except Exception:
            pass
        self._face_cache = {'embedding': emb, 'quality': quality, 'ts': time.time()}

    def clear_face(self) -> None:
        try:
            if self.face_path.exists():
                self.face_path.unlink()
        except Exception:
            pass
        self._face_cache = None

    def verify_face(self, embedding: np.ndarray,
                    threshold: Optional[float] = None) -> Tuple[bool, float]:
        stored = self.face_embedding()
        if stored is None:
            return False, 0.0
        probe = np.asarray(embedding, dtype=np.float32).reshape(-1)
        denominator = (float(np.linalg.norm(stored)) * float(np.linalg.norm(probe))) or 1e-9
        score = float(np.dot(stored, probe) / denominator)
        limit = float(threshold if threshold is not None
                      else self.config.get_float('Terminal', 'admin_face_threshold', _FACE_THRESHOLD))
        return score >= limit, score

    # -- 会话 ------------------------------------------------------------
    def make_session(self) -> 'AdminSession':
        timeout = self.config.get_int('Terminal', 'admin_idle_timeout', 120)
        return AdminSession(timeout=max(30, timeout))


@dataclass
class AdminSession:
    """管理台会话：任何一次交互都会续期，超时自动回到识别界面。"""

    timeout: float = 120.0
    opened_at: float = 0.0
    last_active: float = 0.0

    def __post_init__(self) -> None:
        now = time.time()
        self.opened_at = now
        self.last_active = now

    def touch(self) -> None:
        self.last_active = time.time()

    def remaining(self) -> float:
        return max(0.0, self.timeout - (time.time() - self.last_active))

    def expired(self) -> bool:
        return self.remaining() <= 0.0


# ---------------------------------------------------------------------------
# 人脸工具（与 UI 解耦，便于在 QThreadPool 中执行）
# ---------------------------------------------------------------------------
def face_template(engine, frame: np.ndarray) -> Dict[str, Any]:
    """从单帧中提取最大人脸的模板、质量与裁剪图。"""
    from biometrics import BioSample

    template = engine.extract(BioSample.image(frame))
    arrays = getattr(template, 'arrays', {}) or {}
    embedding = arrays.get('embedding')
    if embedding is None:
        raise ValueError('未检测到人脸，请正对摄像头')
    emb = np.asarray(embedding, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(emb)) or 1.0
    emb = emb / norm
    bbox = arrays.get('bbox')
    bbox = np.asarray(bbox, dtype=np.float32).reshape(-1) if bbox is not None else np.zeros(4)
    if bbox.size < 4:
        raise ValueError('人脸框无效，请调整位置后重试')
    height, width = frame.shape[:2]
    x1 = int(max(0, min(width - 1, bbox[0])))
    y1 = int(max(0, min(height - 1, bbox[1])))
    x2 = int(max(x1 + 1, min(width, bbox[2])))
    y2 = int(max(y1 + 1, min(height, bbox[3])))
    crop = frame[y1:y2, x1:x2].copy()
    if crop.size == 0:
        raise ValueError('未能截取有效人脸，请重试')
    return {
        'embedding': emb,
        'quality': float(getattr(template, 'quality', 0.0) or 0.0),
        'bbox': [x1, y1, x2, y2],
        'crop': crop,
    }


def check_liveness(frame: np.ndarray, bbox, mode: str = 'degraded',
                   threshold: float = 0.55):
    """单帧被动活体检查；``mode='off'`` 时直接通过。"""
    if mode == 'off':
        return True, 1.0, '已关闭活体'
    from biometrics import FaceLivenessDetector, LivenessPolicy, framing_hint
    from biometrics.pad_iic import load_default_pad_model

    hint = framing_hint(bbox, frame.shape)
    if hint:
        return False, 0.0, hint
    policy = LivenessPolicy(mode=mode, heuristic_threshold=threshold,
                            passive_threshold=max(0.6, threshold), consecutive=1)
    report = FaceLivenessDetector(load_default_pad_model(), policy).evaluate(frame, bbox)
    reason = '；'.join(report.reasons[:2]) if report.reasons else ''
    return bool(report.passed), float(report.score), reason
