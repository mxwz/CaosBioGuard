"""MIFARE Classic 扇区密钥加密 + 卡内随机密钥 HMAC 挑战应答（NFC 防复制 / 防重放）。

安全模型（与 ``biometrics.nfc`` 的 ``all`` 辅助因子底线配合）：
1. **静态 UID 不够**：普通 IC 卡 UID 可用复制卡或手机 NFC 模拟。加密卡把一张卡独有的
   16 字节随机秘密 ``card_secret`` 写入受扇区密钥保护的 M1 数据块（sector 1..15 的普通数据块），
   核验时证明「知道卡内秘密」，而不是只报卡号。
2. **两条验证通道，密钥都不出可信本机进程**：
   - 本机读卡器（PC/SC 如 ACR122U，或 PN532 UART）：现场扇区认证后读出 ``card_secret`` 在内存直接比对；
   - 远程带本地读卡器的客户端：服务器签发一次性 16 字节 ``nonce``，客户端本地计算
     ``HMAC-SHA256(card_secret, domain || nonce || uid)`` 提交；服务器核验后即销毁该 nonce。
3. **绝不泄露秘密**：``card_secret`` 与扇区 KeyA 绝不写进 ``meta``、``raw_source`` JSON、日志、异常文本或
   HTTP JSON 响应；``card_secret`` 仅作为加密模板的 ``arrays['card_secret']`` 随 Fernet 加密落盘。
4. **卡与数据保护底线**：
   - 普通数据块操作严格只允许 sector 1..15、块号 ``sector*4``..``sector*4+2``，**绝不碰块 0、绝不碰扇区尾块**；
   - 写入前必须先读原块：非全 00、非全 FF 且不等于待写密钥时，未显式 ``allow_overwrite=True`` 一律拒绝；
   - 写入后必须回读 ``compare_digest`` 比对；
   - **只有显式 ``init_blank_key=True``（全新空白卡初始化）**才允许使用出厂默认密钥认证，并把指定
     1..15 号扇区的 KeyA 升级为配置的非默认私有密钥（固定标准访问位 ``FF 07 80``、保留原 GPB 与 KeyB，
     绝不改 0 号扇区，绝不动其它扇区），升级后立即重认证并回读数据块验证。
5. **读卡互斥**：整段「寻卡 → 认证 → 读写」会话持有 ``nfc_reader._READ_LOCK``，绝不与普通 ``read_card_once``
   并发拆帧；密钥类错误消息只包含状态码 / SW hex，不包含任何密钥字节。

免驱 HID 键盘读卡器**物理上无法做扇区认证**（它只会像键盘一样敲出 UID），因此本模块面向
支持 APDU 的 PC/SC 读卡器（如 ACR122U）或 PN532 串口模块。M1 Crypto-1 算法本身存在已知学术弱点，
所以即便加密卡也**只作为 ``all`` 多因子的辅助持有物因子**，不单独开门、不进 ``any``。
"""

from __future__ import annotations

import hmac
import hashlib
import os
import re
import secrets
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import nfc as nfc_mod
from . import nfc_reader
from .types import BioSample

_HMAC_DOMAIN = b'CaosBioGuard-NFC-HMAC-v1\x00'
_HEX12_RE = re.compile(r'^[0-9A-F]{12}$')
_HEX32_RE = re.compile(r'^[0-9a-fA-F]{32}$')
_HEX64_RE = re.compile(r'^[0-9a-fA-F]{64}$')

# 公开已知默认/弱密钥：生产绑定的 sector_key_hex 强制拒绝使用这些密钥
KNOWN_DEFAULT_SECTOR_KEYS = frozenset({
    'FFFFFFFFFFFF', '000000000000', 'A0A1A2A3A4A5',
    'D3F7D3F7D3F7', 'B0B1B2B3B4B5',
})
FACTORY_TRANSPORT_KEY_HEX = 'FFFFFFFFFFFF'
TRAILER_ACCESS_BITS = bytes([0xFF, 0x07, 0x80])  # 标准出厂访问位：KeyA 全权、数据块需认证

DEFAULT_SECTOR = 1
DEFAULT_CHALLENGE_TTL_SEC = 20.0


# ---------------------------------------------------------------------------
# 纯函数：密钥 / 块号校验、HMAC 公式、APDU 构造、PN532 帧切分
# ---------------------------------------------------------------------------

def normalize_sector_key_hex(raw: Any, *, allow_default: bool = False) -> str:
    s = str(raw or '').strip().upper().replace(':', '').replace(' ', '').replace('-', '')
    if s.startswith('0X'):
        s = s[2:]
    if not _HEX12_RE.match(s):
        raise ValueError('扇区密钥 KeyA 必须是 12 位十六进制（6 字节，如 1A2B3C4D5E6F）')
    if not allow_default and s in KNOWN_DEFAULT_SECTOR_KEYS:
        raise ValueError('禁止使用出厂/公开默认扇区密钥（如 FFFFFFFFFFFF、000000000000），请设置 6 字节私有扇区密钥')
    b = bytes.fromhex(s)
    if b == b'\x00' * 6 or b == b'\xff' * 6:
        if not allow_default:
            raise ValueError('扇区密钥不能为全 0 或全 FF 等出厂默认值')
    return s


def normalize_auth_key_type(raw: Any) -> str:
    s = str(raw or 'A').strip().upper()
    if s in ('A', '0X60', '60', 'KEYA'):
        return 'A'
    if s in ('B', '0X61', '61', 'KEYB'):
        return 'B'
    raise ValueError('认证密钥类型只能是 A（0x60）或 B（0x61）')


def validate_sector_block(sector: Any, block: Optional[Any] = None) -> Tuple[int, int]:
    try:
        s = int(sector)
    except Exception:
        raise ValueError('扇区号必须是整数（1~15，0 号扇区含厂商卡号块，严禁用于写密钥）')
    if s < 1 or s > 15:
        raise ValueError(f'扇区号必须在 1~15 之间（0 号扇区受保护严禁使用），当前 {s}')
    if block is None or str(block).strip() == '':
        b = s * 4 + 1
    else:
        try:
            b = int(block)
        except Exception:
            raise ValueError('数据块号必须是整数')
    lo, hi = s * 4, s * 4 + 2
    if b < lo or b > hi or b % 4 == 3 or b == 0:
        raise ValueError(
            f'数据块号 {b} 不合法：只允许扇区 {s} 的普通数据块 {lo}~{hi}（禁止尾块/密钥控制块与 0 号块）')
    return s, b


def sector_key_config(config_manager: Any = None) -> Dict[str, Any]:
    """读取服务端扇区密钥与块配置（``CAOS_NFC_SECTOR_KEY`` 环境变量优先于 ini ``[NFC] sector_key_hex``）。"""
    low: Dict[str, Any] = {}
    if config_manager is not None:
        try:
            if hasattr(config_manager, 'get_section'):
                sec = config_manager.get_section('NFC') or {}
                low = {str(k).lower(): v for k, v in dict(sec).items()}
        except Exception:
            low = {}
        if not low or 'sector_key_hex' not in low:
            for k in ('sector_key_hex', 'auth_key_type', 'sector', 'block', 'challenge_ttl_sec'):
                if k in low:
                    continue
                try:
                    v = config_manager.get('NFC', k, '')
                    if v not in (None, ''):
                        low[k] = v
                except Exception:
                    pass

    env_key = str(os.environ.get('CAOS_NFC_SECTOR_KEY') or '').strip()
    raw_key = env_key or str(low.get('sector_key_hex') or '').strip()
    key_err = ''
    norm_key = ''
    key_configured = False
    if raw_key:
        try:
            norm_key = normalize_sector_key_hex(raw_key, allow_default=False)
            key_configured = True
        except Exception as exc:
            key_err = str(exc)
            key_configured = False

    try:
        auth_key_type = normalize_auth_key_type(low.get('auth_key_type') or 'A')
    except Exception:
        auth_key_type = 'A'

    try:
        sector = int(low.get('sector') or DEFAULT_SECTOR)
    except Exception:
        sector = DEFAULT_SECTOR
    try:
        block_raw = low.get('block')
        sector, block = validate_sector_block(sector, block_raw)
        block_err = ''
    except Exception as exc:
        sector = DEFAULT_SECTOR
        block = DEFAULT_SECTOR * 4 + 1
        block_err = str(exc)

    try:
        ttl = float(low.get('challenge_ttl_sec') or DEFAULT_CHALLENGE_TTL_SEC)
        ttl = min(max(ttl, 5.0), 60.0)
    except Exception:
        ttl = DEFAULT_CHALLENGE_TTL_SEC

    key_source = ('env' if env_key else ('ini' if raw_key else '')) if key_configured else ('env' if env_key else '')
    return {
        'sector_key_hex': norm_key,  # 仅进程内使用，禁止放进任何 JSON 响应/日志
        'sector_key_configured': bool(key_configured),
        'sector_key_error': key_err or block_err,
        'key_source': key_source,
        'auth_key_type': auth_key_type,
        'sector': sector,
        'block': block,
        'challenge_ttl_sec': ttl,
    }


def public_sector_config(config_manager: Any = None) -> Dict[str, Any]:
    """可安全返回给浏览器的公开配置摘要（不含扇区密钥本身）。"""
    cfg = sector_key_config(config_manager)
    return {
        'sector_key_configured': bool(cfg['sector_key_configured']),
        'sector_key_error': str(cfg['sector_key_error'] or ''),
        'key_source': str(cfg['key_source'] or ''),
        'auth_key_type': str(cfg['auth_key_type']),
        'sector': int(cfg['sector']),
        'block': int(cfg['block']),
        'challenge_ttl_sec': int(cfg['challenge_ttl_sec']),
    }


def compute_card_proof(card_secret: bytes, nonce_bytes: bytes, uid_hex: str) -> str:
    """HMAC-SHA256 挑战应答公式（域分离前缀 + nonce(16B) + uid_bytes）。"""
    if not isinstance(card_secret, (bytes, bytearray)) or len(card_secret) != 16:
        raise ValueError('card_secret 必须是 16 字节')
    if not isinstance(nonce_bytes, (bytes, bytearray)) or len(nonce_bytes) != 16:
        raise ValueError('nonce 必须是 16 字节')
    u = nfc_mod.normalize_uid(uid_hex)
    msg = _HMAC_DOMAIN + bytes(nonce_bytes) + bytes.fromhex(u)
    return hmac.new(bytes(card_secret), msg, hashlib.sha256).hexdigest()


def validate_new_card_secret(secret: Any) -> bytes:
    if not isinstance(secret, (bytes, bytearray)):
        raise ValueError('card_secret 必须是 16 字节 bytes')
    b = bytes(secret)
    if len(b) != 16 or b == b'\x00' * 16 or b == b'\xff' * 16:
        raise ValueError('card_secret 必须是 16 字节非全 0/非全 FF 随机密钥')
    return b


# ---- PC/SC APDU（ACR122U API V2.04 官方规范核对） ----

def pcsc_apdu_get_uid() -> List[int]:
    return [0xFF, 0xCA, 0x00, 0x00, 0x00]


def pcsc_apdu_load_key(key6: bytes, slot: int = 0) -> List[int]:
    if len(key6) != 6:
        raise ValueError('PC/SC Load Key 需要 6 字节密钥')
    return [0xFF, 0x82, 0x00, int(slot) & 0xFF, 0x06] + list(key6)


def pcsc_apdu_auth(block: int, key_cmd: int = 0x60, slot: int = 0) -> List[int]:
    """ACR122U 官方 Authenticate APDU：FF 86 00 00 05 [01 00 block keyType slot]（5 字节数据）。"""
    return [
        0xFF, 0x86, 0x00, 0x00, 0x05,
        0x01, 0x00, int(block) & 0xFF, int(key_cmd) & 0xFF, int(slot) & 0xFF,
    ]


def pcsc_apdu_read_block(block: int) -> List[int]:
    return [0xFF, 0xB0, 0x00, int(block) & 0xFF, 0x10]


def pcsc_apdu_write_block(block: int, data16: bytes) -> List[int]:
    if len(data16) != 16:
        raise ValueError('M1 数据块必须为 16 字节')
    return [0xFF, 0xD6, 0x00, int(block) & 0xFF, 0x10] + list(data16)


# ---- PN532 帧解析与 InDataExchange ----

def extract_pn532_frame(buf: bytearray) -> Optional[bytes]:
    """从可变缓冲区原地提取一条完整合法的 PN532 回帧（``D5 ...``），自动跳过 ACK 帧与噪声。

    - ACK 帧 ``00 00 FF 00 FF 00``（恰好 6 字节）：直接消费并继续查找下一帧；
    - 半包：保留所有未消费字节并返回 ``None``（下一次读串口可继续拼接）；
    - 坏校验 / 坏后导字节：逐字节重同步；
    - 返回的 ``bytes`` 为 TFI 到参数末尾（即 ``D5 CMD ...``），不含 LCS/DCS/00。
    """
    while True:
        if len(buf) < 3:
            return None
        idx = buf.find(b'\x00\x00\xff')
        if idx < 0:
            # 只保留末尾可能是前导前缀的 1~2 个 0x00 字节
            keep = 2 if bytes(buf[-2:]) == b'\x00\x00' else (1 if buf[-1] == 0 else 0)
            if keep:
                del buf[:-keep]
            else:
                buf.clear()
            return None
        if idx > 0:
            del buf[:idx]
        if len(buf) < 5:
            return None
        ln = int(buf[3])
        lcs = int(buf[4])
        # ACK 帧固定 00 00 FF 00 FF 00
        if ln == 0 and lcs == 0xFF:
            if len(buf) < 6:
                return None
            if buf[5] == 0x00:
                del buf[:6]
                continue
            del buf[:3]
            continue
        if ((ln + lcs) & 0xFF) != 0 or ln < 2 or ln > 250:
            del buf[:3]
            continue
        total = 7 + ln
        if len(buf) < total:
            return None
        body = bytes(buf[5: 5 + ln])
        dcs = int(buf[5 + ln])
        post = int(buf[6 + ln])
        if post != 0x00 or ((sum(body) + dcs) & 0xFF) != 0:
            del buf[:3]
            continue
        del buf[:total]
        if len(body) >= 2 and body[0] == 0xD5:
            return body


def pn532_in_data_exchange(tg: int, payload: Sequence[int]) -> bytes:
    return nfc_reader.pn532_build_frame([0x40, int(tg) & 0xFF] + [int(x) & 0xFF for x in payload])


def pn532_build_in_data_response(status: int, data: bytes = b'') -> bytes:
    """构造 PN532 发往主机的 ``D5 41 <status> <data...>`` 帧（测试模拟器与协议核对用）。"""
    cmd_body = [0xD5, 0x41, int(status) & 0xFF] + [int(x) & 0xFF for x in bytes(data)]
    ln = len(cmd_body)
    lcs = (0x100 - ln) & 0xFF
    dcs = (0x100 - (sum(cmd_body) & 0xFF)) & 0xFF
    return bytes([0x00, 0x00, 0xFF, ln, lcs]) + bytes(cmd_body) + bytes([dcs, 0x00])


def _pn532_build_raw_frame(tfi_body: Sequence[int]) -> bytes:
    body = bytes(int(x) & 0xFF for x in tfi_body)
    ln = len(body)
    lcs = (0x100 - ln) & 0xFF
    dcs = (0x100 - (sum(body) & 0xFF)) & 0xFF
    return bytes([0x00, 0x00, 0xFF, ln, lcs]) + body + bytes([dcs, 0x00])


def _is_empty_block(block16: bytes) -> bool:
    return (len(block16) == 16 and (all(x == 0x00 for x in block16) or all(x == 0xFF for x in block16)))


# ---------------------------------------------------------------------------
# 一次性 HMAC 挑战存储（TTL + 原子单次消费 + 容量上限）
# ---------------------------------------------------------------------------

class NfcChallengeStore:
    def __init__(self, max_entries: int = 2048) -> None:
        self._lock = threading.Lock()
        self._items: Dict[str, Dict[str, Any]] = {}
        self._max_entries = max(64, int(max_entries))

    def issue(self, subject: str, ttl_sec: float = DEFAULT_CHALLENGE_TTL_SEC) -> Dict[str, Any]:
        subj = str(subject or '').strip()
        if not subj:
            raise ValueError('签发加密卡随机数必须绑定具体人员 subject')
        ttl = min(max(float(ttl_sec or DEFAULT_CHALLENGE_TTL_SEC), 5.0), 60.0)
        nonce = secrets.token_bytes(16)
        cid = secrets.token_urlsafe(16)
        now = time.time()
        with self._lock:
            for k in [k for k, v in self._items.items() if float(v['expires']) <= now]:
                self._items.pop(k, None)
            if len(self._items) >= self._max_entries:
                oldest = sorted(self._items.items(), key=lambda kv: kv[1]['expires'])[:max(16, self._max_entries // 10)]
                for k, _ in oldest:
                    self._items.pop(k, None)
            self._items[cid] = {
                'nonce_bytes': nonce, 'subject': subj, 'expires': now + ttl,
            }
        return {'challenge_id': cid, 'nonce': nonce.hex(), 'expires_in': int(round(ttl))}

    def consume(self, challenge_id: str, subject: str, nonce_hex: str) -> Tuple[Optional[bytes], str]:
        cid = str(challenge_id or '').strip()
        subj = str(subject or '').strip()
        nh = str(nonce_hex or '').strip().lower()
        if not cid:
            return None, '缺少 challenge_id（请先请求下发一次性随机数）'
        if not _HEX32_RE.match(nh):
            return None, 'nonce 格式无效（应为 32 位十六进制）'
        now = time.time()
        with self._lock:
            for k in [k for k, v in self._items.items() if float(v['expires']) <= now]:
                self._items.pop(k, None)
            rec = self._items.get(cid)
            if rec is None:
                return None, '加密卡挑战不存在、已过期或已使用（禁止重放），请重新获取随机数'
            # 防止他人用错误 subject 恶意烧掉受害者的有效随机数
            if str(rec['subject']) != subj:
                return None, '该随机数挑战绑定的是其他人员，本次拒绝且不消费原挑战'
            nonce = bytes(rec['nonce_bytes'])
            # 归属与有效期核对通过后立即原子 pop：无论后续 HMAC 成败都单次有效
            self._items.pop(cid, None)
            if not hmac.compare_digest(nonce.hex(), nh):
                return None, '提交的 nonce 与服务器下发的随机数不一致，本次挑战已作废'
            return nonce, ''


_GLOBAL_CHALLENGE_STORE = NfcChallengeStore()


def issue_nfc_challenge(subject: str, ttl_sec: float = DEFAULT_CHALLENGE_TTL_SEC) -> Dict[str, Any]:
    return _GLOBAL_CHALLENGE_STORE.issue(subject, ttl_sec=ttl_sec)


def consume_nfc_challenge(challenge_id: str, subject: str, nonce_hex: str) -> Tuple[Optional[bytes], str]:
    return _GLOBAL_CHALLENGE_STORE.consume(challenge_id, subject, nonce_hex)


# ---------------------------------------------------------------------------
# 扇区会话：在同一 PC/SC 连接或 PN532 串口上完成 Load Key → Auth → Read/Write
# ---------------------------------------------------------------------------

class SectorCardSession:
    """一段完整的扇区操作会话；持有 ``nfc_reader._READ_LOCK`` 直到 ``close()``，防止与其它读卡并发拆帧。"""

    def __init__(self, config_manager: Any = None, *, backend: Optional[str] = None,
                 port: Optional[str] = None, serial_factory: Optional[Callable] = None,
                 pcsc_reader_provider: Optional[Callable] = None, key_slot: int = 0,
                 lock_timeout_sec: float = 15.0) -> None:
        self.config_manager = config_manager
        self.cfg = nfc_reader.nfc_config(config_manager)
        self.backend_req = str(backend or self.cfg['backend'] or 'auto').strip().lower()
        self.port_override = str(port).strip() if port else ''
        self.serial_factory = serial_factory
        self.pcsc_reader_provider = pcsc_reader_provider
        self.key_slot = max(0, min(31, int(key_slot)))  # 默认 0，兼容 ACR122U 0x00~0x01 易失槽位
        self.lock_timeout_sec = min(max(float(lock_timeout_sec), 0.05), 28.0)

        self._lock_held = False
        self._conn: Any = None
        self._io: Any = None
        self._rx = bytearray()
        self._tg = 1
        self.backend = ''
        self.reader_name = ''
        self._uid_hex = ''
        self._uid_bytes = b''

    # ---- 生命周期与连接 ----
    def __enter__(self) -> 'SectorCardSession':
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def open(self) -> Dict[str, Any]:
        if self._lock_held:
            return {'ok': True, 'backend': self.backend, 'reader': self.reader_name}
        if not nfc_reader._READ_LOCK.acquire(timeout=self.lock_timeout_sec):
            return {'ok': False, 'error_code': 'reader_busy',
                    'error': 'NFC 读卡器正被其它读卡请求占用，请稍候重试', 'backend': self.backend_req}
        self._lock_held = True
        try:
            if self.backend_req == 'pn532_uart':
                r = self._open_pn532(self.port_override or self.cfg['uart_port'])
                if not r['ok']:
                    self.close()
                return r
            if self.backend_req == 'pcsc':
                r = self._open_pcsc()
                if not r['ok']:
                    self.close()
                return r
            # auto：PC/SC 优先，缺 pyscard 或无 PC/SC 读卡器且配置了串口才回退 PN532
            r = self._open_pcsc()
            if r['ok']:
                return r
            if r.get('error_code') in ('no_pyscard', 'no_reader', 'pcsc_service_error') and (self.port_override or self.cfg['uart_port']):
                r2 = self._open_pn532(self.port_override or self.cfg['uart_port'])
                if r2['ok']:
                    return r2
                self.close()
                return r2
            self.close()
            return r
        except Exception as exc:
            self.close()
            return {'ok': False, 'error_code': 'open_exception',
                    'error': f'打开 NFC 读卡会话失败：{exc}', 'backend': self.backend_req}

    def _default_sc_readers(self):
        from smartcard.System import readers as sc_readers
        return list(sc_readers() or [])

    def _open_pcsc(self) -> Dict[str, Any]:
        try:
            reader_objs = list(self.pcsc_reader_provider() if self.pcsc_reader_provider else self._default_sc_readers())
        except ImportError:
            return {'ok': False, 'error_code': 'no_pyscard',
                    'error': '未安装 pyscard，无法使用 PC/SC 加密卡扇区读写；请安装 pyscard 或配置 PN532 串口'}
        except Exception as exc:
            return {'ok': False, 'error_code': 'pcsc_service_error',
                    'error': f'无法访问 PC/SC 服务（请确认 pcscd/智能卡服务已启动）：{exc}'}
        if not reader_objs:
            return {'ok': False, 'error_code': 'no_reader',
                    'error': '未检测到 PC/SC 读卡器（如 ACR122U）；免驱键盘读卡器不支持扇区密钥读取'}
        pref_name = self.cfg.get('reader_name') or ''
        pairs = [(str(obj), obj) for obj in reader_objs]
        pref = [(n, o) for n, o in pairs if pref_name and pref_name.lower() in n.lower()]
        ordered = pref + [(n, o) for n, o in pairs if (n, o) not in pref]
        last_err = ''
        for name, robj in ordered:
            try:
                cc = robj.createConnection()
                cc.connect()
                self._conn = cc
                self.backend = 'pcsc'
                self.reader_name = name
                return {'ok': True, 'backend': 'pcsc', 'reader': name}
            except Exception as exc:
                last_err = str(exc)
                try:
                    cc.disconnect()
                except Exception:
                    pass
        self._conn = None
        return {'ok': False, 'error_code': 'connect_failed',
                'error': f'PC/SC 读卡器连接失败：{last_err or "请检查 USB 连接与驱动"}'}

    def _reconnect_pcsc(self) -> bool:
        try:
            if self._conn is not None:
                try:
                    self._conn.disconnect()
                except Exception:
                    pass
            self._conn = None
        except Exception:
            pass
        try:
            reader_objs = list(self.pcsc_reader_provider() if self.pcsc_reader_provider else self._default_sc_readers())
        except Exception:
            reader_objs = []
        pref_name = self.cfg.get('reader_name') or ''
        pairs = [(str(obj), obj) for obj in reader_objs]
        pairs.sort(key=lambda item: (0 if pref_name and pref_name.lower() in item[0].lower() else 1))
        for name, robj in pairs:
            try:
                cc = robj.createConnection()
                cc.connect()
                self._conn = cc
                self.reader_name = name
                return True
            except Exception:
                try:
                    cc.disconnect()
                except Exception:
                    pass
        return False

    def _open_pn532(self, port: str) -> Dict[str, Any]:
        port = str(port or '').strip()
        if not port:
            return {'ok': False, 'error_code': 'no_port',
                    'error': '未配置 PN532 串口（请在 [NFC] 段设置 uart_port，如 /dev/ttyUSB0）'}
        # 仅在真实系统串口打开（未注入测试 serial_factory）时做外部进程占用与配置冲突预检；
        # HTTP 调用方无法通过参数关闭该预检，防抢占智行领航/雷达/其他服务串口。
        if self.serial_factory is None:
            chk = nfc_reader.validate_nfc_serial_port(port, self.config_manager, check_open_fds=True)
            if not chk.get('ok'):
                return {'ok': False, 'error_code': chk.get('error_code') or 'port_invalid',
                        'error': str(chk.get('error') or '串口预检未通过'), 'backend': 'pn532_uart'}
        try:
            io = (self.serial_factory(port, self.cfg['baudrate'])
                  if self.serial_factory else nfc_reader._open_serial(port, self.cfg['baudrate']))
            self._io = io
            self._rx = bytearray()
            # 唤醒 PN532 并配置 SAM 普通模式；排干 ACK 与 SAM 配置响应
            try:
                io.write(nfc_reader._PN532_WAKE)
                io.read_available(0.06, 256)
                io.write(nfc_reader.pn532_build_frame([0x14, 0x01]))
                deadline = time.monotonic() + 0.4
                while time.monotonic() < deadline:
                    self._rx.extend(io.read_available(0.06, 256))
                    while extract_pn532_frame(self._rx) is not None:
                        pass
            except Exception:
                pass
            self.backend = 'pn532_uart'
            self.reader_name = port
            return {'ok': True, 'backend': 'pn532_uart', 'reader': port}
        except Exception as exc:
            if self._io is not None:
                try:
                    self._io.close()
                except Exception:
                    pass
            self._io = None
            return {'ok': False, 'error_code': 'uart_error',
                    'error': f'PN532 串口打开失败（{port}）：{exc}'}

    # ---- 寻卡与读写 ----
    def poll_uid(self, timeout_sec: float = 8.0, *, require_m1: bool = False) -> Dict[str, Any]:
        deadline = time.monotonic() + max(0.2, float(timeout_sec))
        last_err = ''
        first = True
        while first or time.monotonic() < deadline:
            first = False
            if self.backend == 'pcsc' and self._conn is not None:
                try:
                    data, sw1, sw2 = self._conn.transmit(pcsc_apdu_get_uid())
                    if int(sw1) == 0x90 and int(sw2) == 0x00 and data:
                        raw = bytes(int(x) & 0xFF for x in data)
                        if any(raw):
                            uid = nfc_mod.normalize_uid(raw)
                            self._uid_hex = uid
                            self._uid_bytes = bytes.fromhex(uid)
                            return {
                                'ok': True, 'uid': uid, 'uid_bytes': self._uid_bytes,
                                'masked_uid': nfc_reader.mask_uid(uid), 'uid_len': len(self._uid_bytes),
                                'card_kind': 'iso14443_card', 'backend': 'pcsc', 'reader': self.reader_name,
                            }
                    last_err = f'SW={int(sw1):02X}{int(sw2):02X}'
                except Exception as exc:
                    # ACR122U 卡离开后再放回常需重连 PICC 会话
                    last_err = str(exc)
                    self._reconnect_pcsc()
            elif self.backend == 'pn532_uart' and self._io is not None:
                try:
                    self._io.write(nfc_reader.pn532_build_frame([0x4A, 0x01, 0x00]))
                    slice_end = min(deadline, time.monotonic() + 0.35)
                    while time.monotonic() < slice_end:
                        self._rx.extend(self._io.read_available(0.08, 512))
                        parsed = self._extract_inlist()
                        if parsed is not None:
                            if parsed.get('card_found') and parsed.get('uid'):
                                uid = nfc_mod.normalize_uid(str(parsed['uid']))
                                sak = int(parsed.get('sak') or 0)
                                if require_m1 and (len(uid) != 8 or not (sak & 0x08)):
                                    last_err = f'卡型不是 4 字节 UID 的 MIFARE Classic（SAK=0x{sak:02X}）'
                                    break
                                self._uid_hex = uid
                                self._uid_bytes = bytes.fromhex(uid)
                                self._tg = int(parsed.get('target') or 1)
                                return {
                                    'ok': True, 'uid': uid, 'uid_bytes': self._uid_bytes,
                                    'masked_uid': nfc_reader.mask_uid(uid), 'uid_len': len(self._uid_bytes),
                                    'card_kind': nfc_reader.card_kind_from_sak(sak),
                                    'sak': sak, 'backend': 'pn532_uart', 'reader': self.reader_name,
                                }
                            break
                except Exception as exc:
                    return {'ok': False, 'error_code': 'uart_read_error',
                            'error': f'PN532 串口寻卡异常：{exc}', 'backend': 'pn532_uart'}
            time.sleep(0.12)
        return {
            'ok': False, 'error_code': 'timeout', 'backend': self.backend,
            'error': f'{int(timeout_sec)} 秒内未感应到可用卡片（请把 MIFARE Classic 卡贴近读卡器天线）' + (f'：{last_err}' if last_err else ''),
        }

    def _extract_inlist(self) -> Optional[Dict[str, Any]]:
        # 复用 nfc_reader 的严格 InListPassiveTarget 解析（其内部自带滑动缓冲扫描），
        # 但注意 pn532_parse_inlist_response 不消费 ACK 粘连时的偏移，这里用干净帧提取器保证不错位
        while True:
            body = extract_pn532_frame(self._rx)
            if body is None:
                return None
            if len(body) >= 8 and body[1] == 0x4B:  # D5 4B（InListPassiveTarget 响应）
                nbtg = int(body[2])
                if nbtg < 1:
                    return {'card_found': False}
                # body: D5 4B NbTg Tg ATQA(2) SAK IDLen UID...
                atqa = body[4:6]
                sak = body[6]
                uid_len = body[7]
                uid = body[8: 8 + uid_len]
                if uid_len not in (4, 7, 10) or len(uid) != uid_len or not any(uid):
                    return {'card_found': False}
                return {
                    'card_found': True, 'uid': uid.hex().upper(), 'sak': sak,
                    'atqa': atqa.hex().upper(), 'target': int(body[3]), 'uid_len': uid_len,
                }

    def auth_block(self, block: int, key6: bytes, key_type: str = 'A') -> Tuple[bool, str]:
        key6 = bytes(key6)
        if len(key6) != 6:
            return False, '密钥长度错误（需 6 字节）'
        kc = 0x60 if key_type.upper() == 'A' else 0x61
        try:
            if self.backend == 'pcsc' and self._conn is not None:
                _d, sw1, sw2 = self._conn.transmit(pcsc_apdu_load_key(key6, slot=self.key_slot))
                if int(sw1) != 0x90 or int(sw2) != 0x00:
                    return False, f'读卡器装载密钥失败（SW={int(sw1):02X}{int(sw2):02X}）'
                _d, sw1, sw2 = self._conn.transmit(pcsc_apdu_auth(block, key_cmd=kc, slot=self.key_slot))
                if int(sw1) == 0x90 and int(sw2) == 0x00:
                    return True, ''
                return False, f'扇区密钥认证未通过（SW={int(sw1):02X}{int(sw2):02X}，可能是密钥不符或非 MIFARE Classic 卡）'
            if self.backend == 'pn532_uart' and self._io is not None:
                if not self._uid_bytes:
                    return False, '尚未获取卡号 UID'
                payload = [kc, int(block) & 0xFF] + list(key6) + list(self._uid_bytes[:4])
                status, _data = self._pn532_data_exchange(payload)
                if status == 0x00:
                    return True, ''
                code = f'{status:02X}' if status is not None else 'TIMEOUT'
                return False, f'扇区密钥认证未通过（PN532 状态 {code}，可能是密钥不符、卡已移开或非 MIFARE Classic 卡）'
            return False, '读卡会话未打开'
        except Exception as exc:
            # 异常字符串可能来自驱动，做长度截断且不拼接密钥/指令原文
            msg = str(exc)[:120]
            return False, f'扇区认证通信异常：{msg}'

    def read_block(self, block: int) -> Tuple[Optional[bytes], str]:
        try:
            if self.backend == 'pcsc' and self._conn is not None:
                data, sw1, sw2 = self._conn.transmit(pcsc_apdu_read_block(block))
                if int(sw1) == 0x90 and int(sw2) == 0x00 and data and len(data) == 16:
                    return bytes(int(x) & 0xFF for x in data), ''
                return None, f'读取数据块失败（SW={int(sw1):02X}{int(sw2):02X}）'
            if self.backend == 'pn532_uart' and self._io is not None:
                status, data = self._pn532_data_exchange([0x30, int(block) & 0xFF])
                if status == 0x00 and len(data) >= 16:
                    return bytes(data[:16]), ''
                code = f'{status:02X}' if status is not None else 'TIMEOUT'
                return None, f'读取数据块失败（PN532 状态 {code}）'
            return None, '读卡会话未打开'
        except Exception as exc:
            return None, f'读取数据块异常：{str(exc)[:100]}'

    def write_block(self, block: int, data16: bytes) -> Tuple[bool, str]:
        data16 = bytes(data16)
        if len(data16) != 16:
            return False, '写入数据块必须为 16 字节'
        # 防呆最后一道门：普通写块接口绝不接受尾块与 0 号块
        if int(block) <= 0 or int(block) % 4 == 3:
            return False, f'安全保护：禁止向块 {block} 写入（严禁块 0 与扇区密钥尾块）'
        try:
            if self.backend == 'pcsc' and self._conn is not None:
                _d, sw1, sw2 = self._conn.transmit(pcsc_apdu_write_block(block, data16))
                if int(sw1) == 0x90 and int(sw2) == 0x00:
                    return True, ''
                return False, f'写入数据块失败（SW={int(sw1):02X}{int(sw2):02X}）'
            if self.backend == 'pn532_uart' and self._io is not None:
                status, _d = self._pn532_data_exchange([0xA0, int(block) & 0xFF] + list(data16))
                if status == 0x00:
                    return True, ''
                code = f'{status:02X}' if status is not None else 'TIMEOUT'
                return False, f'写入数据块失败（PN532 状态 {code}）'
            return False, '读卡会话未打开'
        except Exception as exc:
            return False, f'写入数据块异常：{str(exc)[:100]}'

    def _write_trailer_key_a_only(self, sector: int, new_key6: bytes) -> Tuple[bool, str]:
        """仅供显式全新空白卡初始化内部调用：把指定扇区（1..15）的 KeyA 升级为私有密钥。

        严格固定访问位 ``FF 07 80``、保留原扇区 GPB 字节（byte 9）与 KeyB（bytes 10..15），
        绝不触碰 0 号扇区尾块或其它任何尾块。
        """
        sector, _blk = validate_sector_block(sector, None)
        if len(new_key6) != 6:
            return False, '新扇区密钥长度错误'
        trailer_block = sector * 4 + 3
        raw_trailer, err = self.read_block(trailer_block)
        if raw_trailer is None or len(raw_trailer) != 16:
            return False, f'读取扇区尾块失败（{err}），为保护卡片已停止升级密钥'
        # KeyA 物理不可读（回读全 0 属正常），只取字节 9..15（GPB + KeyB）原样保留，绝不从回读拼 KeyA
        new_trailer = bytes(new_key6) + TRAILER_ACCESS_BITS + bytes(raw_trailer[9:16])
        ok, werr = self._write_trailer_raw(trailer_block, new_trailer)
        if not ok:
            return False, f'写入扇区密钥尾块失败（{werr}）'
        return True, ''

    def _write_trailer_raw(self, trailer_block: int, data16: bytes) -> Tuple[bool, str]:
        # 与 write_block 相同传输指令，仅绕过普通数据块号门禁，由 _write_trailer_key_a_only 严格控制来源
        try:
            if self.backend == 'pcsc' and self._conn is not None:
                _d, sw1, sw2 = self._conn.transmit(pcsc_apdu_write_block(trailer_block, data16))
                return (int(sw1) == 0x90 and int(sw2) == 0x00,
                        '' if (int(sw1) == 0x90 and int(sw2) == 0x00) else f'SW={int(sw1):02X}{int(sw2):02X}')
            if self.backend == 'pn532_uart' and self._io is not None:
                status, _d = self._pn532_data_exchange([0xA0, int(trailer_block) & 0xFF] + list(data16))
                return status == 0x00, '' if status == 0x00 else f'PN532 状态 {status}'
            return False, '会话未打开'
        except Exception as exc:
            return False, str(exc)[:80]

    def _pn532_data_exchange(self, payload: Sequence[int]) -> Tuple[Optional[int], bytes]:
        if self._io is None:
            return None, b''
        req = pn532_in_data_exchange(self._tg, payload)
        self._io.write(req)
        deadline = time.monotonic() + 1.6
        while time.monotonic() < deadline:
            chunk = self._io.read_available(0.1, 512)
            if chunk:
                self._rx.extend(chunk)
            while True:
                body = extract_pn532_frame(self._rx)
                if body is None:
                    break
                if len(body) >= 3 and body[1] == 0x41:  # D5 41 <status> <data...>
                    return int(body[2]), bytes(body[3:])
            if not chunk:
                time.sleep(0.01)
        return None, b''

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.disconnect()
            except Exception:
                pass
            self._conn = None
        if self._io is not None:
            try:
                self._io.close()
            except Exception:
                pass
            self._io = None
        if self._lock_held:
            try:
                nfc_reader._READ_LOCK.release()
            except Exception:
                pass
            self._lock_held = False


def _make_session(config_manager: Any, *, timeout_hint: float = 8.0,
                  backend: Optional[str] = None, port: Optional[str] = None,
                  session_factory: Optional[Callable] = None) -> SectorCardSession:
    if session_factory is not None:
        return session_factory()
    return SectorCardSession(config_manager, backend=backend, port=port)


def read_live_card_secret(
    config_manager: Any = None, *,
    sector: Optional[int] = None, block: Optional[int] = None,
    timeout_sec: float = 8.0, backend: Optional[str] = None, port: Optional[str] = None,
    session_factory: Optional[Callable] = None,
) -> Dict[str, Any]:
    """在服务器/终端本机读卡器读取加密卡的 ``card_secret``。

    返回 dict 中 ``card_secret`` 为 16 字节 bytes（仅进程内使用；**调用方转 JSON 前必须剥离**）。
    """
    cfg = sector_key_config(config_manager)
    if not cfg['sector_key_configured']:
        return {'ok': False, 'error_code': 'no_sector_key',
                'error': cfg['sector_key_error'] or '尚未配置私有扇区密钥（请配置环境变量 CAOS_NFC_SECTOR_KEY 或 [NFC] sector_key_hex）'}
    s_sec = int(sector) if sector is not None else int(cfg['sector'])
    b_blk = int(block) if block is not None else int(cfg['block'])
    try:
        validate_sector_block(s_sec, b_blk)
        key6 = bytes.fromhex(normalize_sector_key_hex(cfg['sector_key_hex']))
    except Exception as exc:
        return {'ok': False, 'error_code': 'bad_sector_config', 'error': str(exc)}

    sess = _make_session(config_manager, backend=backend, port=port, session_factory=session_factory)
    with sess:
        opened = sess.open()
        if not opened['ok']:
            return {'ok': False, 'error_code': opened.get('error_code', 'open_failed'), 'error': opened['error']}
        card = sess.poll_uid(timeout_sec=timeout_sec, require_m1=(sess.backend == 'pn532_uart'))
        if not card['ok']:
            return {'ok': False, 'error_code': card.get('error_code', 'timeout'), 'error': card['error']}
        ok_a, aerr = sess.auth_block(b_blk, key6, cfg['auth_key_type'])
        if not ok_a:
            return {'ok': False, 'error_code': 'sector_auth_failed', 'uid': card['uid'],
                    'masked_uid': card['masked_uid'], 'backend': sess.backend, 'error': aerr}
        block_bytes, rerr = sess.read_block(b_blk)
        if block_bytes is None:
            return {'ok': False, 'error_code': 'block_read_failed', 'uid': card['uid'], 'error': rerr}
        try:
            secret = validate_new_card_secret(block_bytes)
        except Exception:
            return {'ok': False, 'error_code': 'no_card_secret_on_card', 'uid': card['uid'],
                    'masked_uid': card['masked_uid'],
                    'error': '卡内目标数据块尚未初始化随机密钥（为空块），请先用「加密卡绑定」初始化该卡'}
        res = {
            'ok': True, 'uid': card['uid'], 'masked_uid': card['masked_uid'],
            'card_kind': card.get('card_kind') or 'mifare_classic', 'backend': sess.backend,
            'sector': s_sec, 'block': b_blk, 'card_secret': secret,
        }
        return res


def provision_card_secret_on_reader(
    config_manager: Any = None, *,
    allow_overwrite: bool = False,
    init_blank_key: bool = False,
    timeout_sec: float = 10.0,
    backend: Optional[str] = None,
    port: Optional[str] = None,
    preflight_owner_check: Optional[Callable[[str], Tuple[bool, str]]] = None,
    session_factory: Optional[Callable] = None,
) -> Dict[str, Any]:
    """在物理卡上写入随机 ``card_secret``（可选把全新白卡扇区 KeyA 升级为私有密钥）。

    不写数据库模板；调用方拿到 ``card_secret`` 后立即用于 ``enroll_nfc_card`` 并清除引用。
    严格顺序：寻卡 → 归属预检（若提供）→ 配置密钥认证（失败且 ``init_blank_key`` 时尝试出厂密钥）
    → **先检查原数据块是否可写** → 写数据块并回读验证 → （可选）升级尾块 KeyA 并重新认证回读验证。
    """
    cfg = sector_key_config(config_manager)
    if not cfg['sector_key_configured']:
        return {'ok': False, 'error_code': 'no_sector_key',
                'error': cfg['sector_key_error'] or '尚未配置私有扇区密钥（请在上方扇区密钥配置或 CAOS_NFC_SECTOR_KEY 中设置 6 字节非默认密钥）'}
    sector = int(cfg['sector'])
    block = int(cfg['block'])
    auth_type = str(cfg['auth_key_type'])
    try:
        validate_sector_block(sector, block)
        new_key6 = bytes.fromhex(normalize_sector_key_hex(cfg['sector_key_hex'], allow_default=False))
    except Exception as exc:
        return {'ok': False, 'error_code': 'bad_sector_config', 'error': str(exc)}

    sess = _make_session(config_manager, backend=backend, port=port, session_factory=session_factory)
    with sess:
        opened = sess.open()
        if not opened['ok']:
            return {'ok': False, 'error_code': opened.get('error_code', 'open_failed'), 'error': opened['error']}
        card = sess.poll_uid(timeout_sec=timeout_sec, require_m1=(sess.backend == 'pn532_uart'))
        if not card['ok']:
            return {'ok': False, 'error_code': card.get('error_code', 'timeout'), 'error': card['error']}
        uid = card['uid']

        # 在写卡前先确认该卡未绑定给其他人员，避免无效请求改动他人卡内密钥
        if preflight_owner_check is not None:
            allow_owner, owner_msg = preflight_owner_check(uid)
            if not allow_owner:
                return {'ok': False, 'code': 409, 'error_code': 'card_owner_conflict',
                        'uid': uid, 'masked_uid': card['masked_uid'], 'error': owner_msg}

        ok_cur, cur_err = sess.auth_block(block, new_key6, auth_type)
        using_factory = False
        factory_key6 = bytes.fromhex(FACTORY_TRANSPORT_KEY_HEX)
        if not ok_cur:
            if not init_blank_key:
                return {
                    'ok': False, 'error_code': 'sector_auth_failed', 'uid': uid, 'masked_uid': card['masked_uid'],
                    'error': (
                        f'配置的私有扇区密钥认证失败（{cur_err}）。若这是一张全新出厂白卡，请勾选「全新空白 M1 卡初始化'
                        f'（升级出厂扇区密钥）」；若是他人已设密钥的卡，本系统不会也不应猜测或破解其密钥。'
                    ),
                }
            if auth_type != 'A':
                return {'ok': False, 'error_code': 'init_requires_key_a',
                        'error': '全新白卡扇区密钥初始化仅支持 KeyA（默认扇区出厂 KeyA=FFFFFFFFFFFF）；请把认证密钥类型设为 A'}
            # 仅在显式全新卡初始化时使用出厂传输密钥尝试认证
            ok_fac, fac_err = sess.auth_block(block, factory_key6, 'A')
            if not ok_fac:
                return {
                    'ok': False, 'error_code': 'sector_auth_failed', 'uid': uid, 'masked_uid': card['masked_uid'],
                    'error': f'配置私有密钥与出厂默认密钥均未能认证该扇区（{fac_err}），该卡可能非标准 M1 卡或已设其它密钥，为保护卡片未写入',
                }
            using_factory = True

        # 安全检查 1：先读原数据块，非空数据未经明确允许绝不覆盖
        orig_block, rerr = sess.read_block(block)
        if orig_block is None:
            return {'ok': False, 'error_code': 'block_read_failed', 'uid': uid, 'masked_uid': card['masked_uid'], 'error': rerr}
        if not _is_empty_block(orig_block) and not allow_overwrite:
            return {
                'ok': False, 'code': 409, 'error_code': 'data_block_not_empty',
                'uid': uid, 'masked_uid': card['masked_uid'],
                'error': (
                    f'扇区 {sector} 的目标数据块 {block} 已有非空数据（可能是门禁/饭卡原有数据），为保护卡片未做任何写入。'
                    '请换一个空白数据块，或确认该块数据可丢弃后勾选「允许覆盖目标数据块」重试。'
                ),
            }

        card_secret = secrets.token_bytes(16)
        # 步骤 A：写入卡内随机密钥并回读常量时间比对
        wok, werr = sess.write_block(block, card_secret)
        if not wok:
            return {'ok': False, 'error_code': 'block_write_failed', 'uid': uid, 'masked_uid': card['masked_uid'],
                    'error': werr}
        back, berr = sess.read_block(block)
        if back is None or not hmac.compare_digest(bytes(back), card_secret):
            return {'ok': False, 'error_code': 'block_verify_failed', 'uid': uid, 'masked_uid': card['masked_uid'],
                    'error': f'写入后回读校验未通过（{berr or "数据不一致"}），已终止绑定，模板未写入'}

        # 步骤 B：显式全新白卡初始化 → 把该扇区 KeyA 升级为私有密钥并重新认证复核
        upgraded = False
        if using_factory and init_blank_key:
            tok, terr = sess._write_trailer_key_a_only(sector, new_key6)
            if not tok:
                # 数据块已是随机密钥但私有密钥仍读不出：严禁用旧出厂默认密钥绑定，直接报错不落库
                return {'ok': False, 'error_code': 'sector_key_upgrade_failed', 'uid': uid, 'masked_uid': card['masked_uid'],
                        'error': f'数据块已写入，但扇区私有密钥升级未完成（{terr}）。为保护安全本次不绑定模板，请勿直接断电并重新检查该卡'}
            ok_new, nerr = sess.auth_block(block, new_key6, 'A')
            back2, berr2 = (sess.read_block(block) if ok_new else (None, nerr))
            if not ok_new or back2 is None or not hmac.compare_digest(bytes(back2), card_secret):
                return {'ok': False, 'error_code': 'sector_key_recheck_failed', 'uid': uid, 'masked_uid': card['masked_uid'],
                        'error': f'升级私有扇区密钥后重新认证/回读复核失败（{nerr or berr2}），为保护安全未写入绑定模板'}
            upgraded = True

        # 安全兜底：若本次未升级尾块，必须确认卡上密钥不是出厂默认密钥（已在前面 non-default 校验过 cfg）
        res = {
            'ok': True, 'uid': uid, 'masked_uid': card['masked_uid'],
            'card_kind': 'mifare_classic', 'backend': sess.backend,
            'sector': sector, 'block': block, 'sector_key_upgraded': upgraded,
            'card_secret': card_secret,
        }
        return res


def sector_hmac_proof_matches(card_secret: bytes, uid_hex: str, nonce_bytes: bytes, proof_hex: str) -> bool:
    ph = str(proof_hex or '').strip().lower()
    if not _HEX64_RE.match(ph):
        return False
    expected = compute_card_proof(card_secret, nonce_bytes, uid_hex)
    return hmac.compare_digest(expected, ph)


__all__ = [
    'KNOWN_DEFAULT_SECTOR_KEYS', 'FACTORY_TRANSPORT_KEY_HEX',
    'normalize_sector_key_hex', 'normalize_auth_key_type', 'validate_sector_block',
    'sector_key_config', 'public_sector_config', 'compute_card_proof', 'validate_new_card_secret',
    'pcsc_apdu_get_uid', 'pcsc_apdu_load_key', 'pcsc_apdu_auth',
    'pcsc_apdu_read_block', 'pcsc_apdu_write_block',
    'extract_pn532_frame', 'pn532_in_data_exchange', 'pn532_build_in_data_response',
    'NfcChallengeStore', 'issue_nfc_challenge', 'consume_nfc_challenge',
    'SectorCardSession', 'read_live_card_secret', 'provision_card_secret_on_reader',
    'sector_hmac_proof_matches',
]
