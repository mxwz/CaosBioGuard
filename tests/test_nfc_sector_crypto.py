"""NFC 扇区密钥加密 + 卡内随机密钥 HMAC 挑战应答（防复制 / 防重放 / 防降级）全链路安全测试。

测试策略（未接物理读卡器/卡片时使用字节级协议仿真）：
1. **协议金标准字节**：ACR122U Load Key / 5 字节参数 Authenticate APDU、Read/Write Block；
   PN532 帧提取（ACK 粘连、半包不消费、噪声与坏 DCS 重同步、串口每次只吐 3 字节的小包流）；
2. **强制认证状态的 FakeM1Card**：未认证读/写一律失败，认证失败重置状态，卡离场/重新 InList 清空认证态，
   写尾块真实改变 KeyA 且物理不可读回（KeyA 回读全 0）；
3. **真实 SectorCardSession** 分别跑通 PC/SC 与 PN532 两种后端的写密钥、升级 KeyA、回读、非空块保护；
4. **绑定与核验安全**：`card_secret` 只进 Fernet 加密模板 `arrays` 不进 `meta`/原始记录/HTTP/日志；
   挑战一次性原子作废、防重放、跨主体盗用不烧原挑战、TTL 过期拒绝；纯 UID 对加密卡一律拒绝、
   防降级 409、同槽位原地升级；
5. **HTTP 边界**：鉴权（匿名 401、非超管改扇区密钥 403）、客户端传 `_card_secret` / `security_mode` 伪造被拒绝、
   端到端经真实协议会话绑定/挑战核验且响应 JSON 零秘密泄漏；NFC 仍只能进 `all` 的后端铁律不松动；
6. **前端静态合规**：严格 CSP 零内联事件、加密卡 DOM 控件齐全、JS 提交体绝不携带密钥。
"""

from __future__ import annotations

import copy
import json
import os
import struct
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from cryptography.fernet import Fernet
from flask import Flask

from biometrics import BioSample, BioTemplateStore
from biometrics import mfa as mfa_mod
from biometrics import nfc as nfc_mod
from biometrics import nfc_crypto as nc
from biometrics import nfc_reader
from biometrics.capture_store import CaptureRepository
from biometrics.types import BioTemplate

UID1 = '04A3B2C1'      # 4 字节 M1 UID
UID2 = '04D4E5F6'
FACTORY_KEY = b'\xff' * 6
PRIVATE_KEY_HEX = '1A2B3C4D5E6F'
PRIVATE_KEY = bytes.fromhex(PRIVATE_KEY_HEX)
ACK = b'\x00\x00\xff\x00\xff\x00'


# ===========================================================================
# 仿真 MIFARE Classic S50 卡与 PC/SC / PN532 传输层（模拟真实硬件规则）
# ===========================================================================

class FakeM1Card:
    def __init__(self, uid_hex: str = UID1) -> None:
        self.uid = bytes.fromhex(uid_hex)
        self.blocks: List[bytearray] = [bytearray(16) for _ in range(64)]
        for s in range(16):
            for k in range(3):
                self.blocks[s * 4 + k] = bytearray(16)  # 出厂数据块全 0x00
            trailer = bytearray(FACTORY_KEY + b'\xff\x07\x80\x69' + FACTORY_KEY)  # 6 + 4 + 6 = 16 字节
            assert len(trailer) == 16
            self.blocks[s * 4 + 3] = trailer
        self.key_a: List[bytes] = [FACTORY_KEY for _ in range(16)]
        self.key_b: List[bytes] = [FACTORY_KEY for _ in range(16)]
        # 0 扇区块 0 厂商卡号块
        self.blocks[0][0:len(self.uid)] = self.uid
        self.auth_sector: Optional[int] = None

    def reset_crypto(self) -> None:
        self.auth_sector = None

    def auth(self, block: int, key6: bytes, key_type: str = 'A') -> bool:
        if block < 0 or block >= 64:
            self.auth_sector = None
            return False
        sec = block // 4
        expect = self.key_a[sec] if key_type == 'A' else self.key_b[sec]
        if bytes(key6) == expect:
            self.auth_sector = sec
            return True
        self.auth_sector = None
        return False

    def read(self, block: int) -> Optional[bytes]:
        if block < 0 or block >= 64:
            return None
        if block != 0 and self.auth_sector != block // 4:
            return None
        if block % 4 == 3:
            # M1 物理特性：KeyA 不可回读（读回全 0），只回访问位+GPB+KeyB
            tail = self.blocks[block]
            return bytes(6) + bytes(tail[6:16])
        return bytes(self.blocks[block])

    def write(self, block: int, data16: bytes) -> bool:
        if block <= 0 or block >= 64 or len(data16) != 16:
            return False
        sec = block // 4
        if self.auth_sector != sec:
            return False
        # FF 07 80 访问位：KeyA 可写数据块与尾块（KeyA/KeyB）
        if block % 4 == 3:
            self.key_a[sec] = bytes(data16[0:6])
            self.blocks[block][6:16] = data16[6:16]
            # 访问位 [6:9] 由本会话只写固定 FF 07 80，保持原样或更新
            self.blocks[block][6:9] = data16[6:9]
            self.key_b[sec] = bytes(data16[10:16])
        else:
            self.blocks[block][:] = data16
        return True


class FakePCSCConnection:
    def __init__(self, card: FakeM1Card) -> None:
        self.card = card
        self.loaded_keys: Dict[int, bytes] = {}
        self.connected = False
        self.sent: List[List[int]] = []

    def connect(self) -> None:
        self.connected = True
        self.loaded_keys.clear()
        self.card.reset_crypto()  # 新 PICC 会话 = 卡片重新上电复位

    def disconnect(self) -> None:
        self.connected = False
        self.card.reset_crypto()

    def transmit(self, apdu: List[int]) -> Tuple[List[int], int, int]:
        apdu = [int(x) & 0xFF for x in apdu]
        self.sent.append(list(apdu))
        if not self.connected:
            return [], 0x69, 0x86
        if apdu == [0xFF, 0xCA, 0x00, 0x00, 0x00]:
            return list(self.card.uid), 0x90, 0x00
        if len(apdu) >= 5 and apdu[:3] == [0xFF, 0x82, 0x00]:
            slot, ln = apdu[3], apdu[4]
            if ln != 6 or len(apdu) != 5 + ln:
                return [], 0x67, 0x00
            self.loaded_keys[slot] = bytes(apdu[5:5 + ln])
            return [], 0x90, 0x00
        if len(apdu) == 10 and apdu[:5] == [0xFF, 0x86, 0x00, 0x00, 0x05]:
            # 官方格式校验：byte5=0x01(version), byte6=0x00(address), byte7=block, byte8=0x60/0x61, byte9=slot
            version, addr, block, kc, slot = apdu[5:]
            if version != 0x01 or addr != 0x00 or kc not in (0x60, 0x61) or slot not in self.loaded_keys:
                return [], 0x6A, 0x81
            kt = 'A' if kc == 0x60 else 'B'
            ok = self.card.auth(block, self.loaded_keys[slot], kt)
            return ([], 0x90, 0x00) if ok else ([], 0x63, 0x00)
        if len(apdu) == 5 and apdu[:3] == [0xFF, 0xB0, 0x00]:
            blk, ln = apdu[3], apdu[4]
            if ln != 16:
                return [], 0x67, 0x00
            data = self.card.read(blk)
            return (list(data), 0x90, 0x00) if data is not None else ([], 0x63, 0x00)
        if len(apdu) == 21 and apdu[:3] == [0xFF, 0xD6, 0x00]:
            blk = apdu[3]
            ok = self.card.write(blk, bytes(apdu[5:21]))
            return ([], 0x90, 0x00) if ok else ([], 0x63, 0x00)
        return [], 0x6D, 0x00


class FakePCSCReader:
    def __init__(self, card: FakeM1Card) -> None:
        self.card = card
        self.conns: List[FakePCSCConnection] = []

    def createConnection(self) -> FakePCSCConnection:
        cc = FakePCSCConnection(self.card)
        self.conns.append(cc)
        return cc

    def __str__(self) -> str:
        return 'ACS ACR122U PICC Interface (Fake)'


def _frame_from_d4_body(d4_body: List[int]) -> bytes:
    """把 ``D4 CMD ...`` 主机指令拆成参数。"""
    assert d4_body[0] == 0xD4
    return d4_body[1:]


def _pn532_response_body(cmd: int, params: List[int]) -> bytes:
    body = [0xD5, cmd] + list(params)
    ln = len(body)
    lcs = (0x100 - ln) & 0xFF
    dcs = (0x100 - (sum(body) & 0xFF)) & 0xFF
    return bytes([0x00, 0x00, 0xFF, ln, lcs]) + bytes(body) + bytes([dcs, 0x00])


class FakePN532Serial:
    """模拟 PN532 UART：每次 write 立即回 ACK + 响应帧，read_available 按小分片吐出以模拟拆包。"""

    def __init__(self, card: FakeM1Card, chunk_size: int = 3) -> None:
        self.card = card
        self.chunk_size = chunk_size
        self.tx = bytearray()
        self.rx = bytearray()
        self.present = True  # 是否把卡放在天线场里
        self.writes: List[bytes] = []

    def write(self, data: bytes) -> int:
        data = bytes(data)
        self.writes.append(data)
        self.rx.extend(data)
        # 切出完整主机帧（主机帧 TFI=0xD4）
        while True:
            while len(self.rx) >= 6 and self.rx[:6] == ACK:
                del self.rx[:6]
            idx = self.rx.find(b'\x00\x00\xff')
            if idx < 0:
                self.rx.clear()
                break
            if idx > 0:
                del self.rx[:idx]
            if len(self.rx) < 5:
                break
            ln = self.rx[3]
            total = 7 + ln
            if len(self.rx) < total:
                break
            body = list(self.rx[5: 5 + ln])
            del self.rx[:total]
            if body and body[0] == 0xD4:
                self._handle_host_command(body)
        return len(data)

    def _handle_host_command(self, body: List[int]) -> None:
        args = body[2:]
        cmd = body[1]
        if cmd == 0x14:  # SAMConfiguration
            self.tx.extend(ACK + _pn532_response_body(0x15, [0x01]))
            return
        if cmd == 0x4A:  # InListPassiveTarget
            # 卡片重新进入场域/被列举 = 重新上电复位，加密状态清空
            self.card.reset_crypto()
            if not self.present:
                self.tx.extend(ACK + _pn532_response_body(0x4B, [0x00]))
            else:
                uid = self.card.uid
                params = [0x01, 0x01, 0x04, 0x00, 0x08, len(uid)] + list(uid)
                self.tx.extend(ACK + _pn532_response_body(0x4B, params))
            return
        if cmd == 0x40 and self.present:  # InDataExchange
            payload = args[1:]
            st, data = self._data_exchange(payload)
            self.tx.extend(ACK + _pn532_response_body(0x41, [st] + list(data)))
            return
        self.tx.extend(ACK + _pn532_response_body(cmd + 1, [0x01]))

    def _data_exchange(self, payload: List[int]) -> Tuple[int, bytes]:
        if not payload:
            return 0x01, b''
        op = payload[0]
        if op in (0x60, 0x61):
            blk, key6 = payload[1], bytes(payload[2:8])
            uid_part = bytes(payload[8:12])
            if uid_part != self.card.uid[:4]:
                return 0x0E, b''
            ok = self.card.auth(blk, key6, 'A' if op == 0x60 else 'B')
            return (0x00, b'') if ok else (0x0E, b'')
        if op == 0x30:
            data = self.card.read(payload[1])
            return (0x00, data) if data is not None else (0x0E, b'')
        if op == 0xA0:
            ok = self.card.write(payload[1], bytes(payload[2:18]))
            return (0x00, b'') if ok else (0x0E, b'')
        return 0x01, b''

    def read_available(self, timeout: float, max_bytes: int) -> bytes:
        n = min(len(self.tx), self.chunk_size, int(max_bytes))
        if n <= 0:
            return b''
        out = bytes(self.tx[:n])
        del self.tx[:n]
        return out

    def close(self) -> None:
        pass


# ===========================================================================
# Fixtures
# ===========================================================================

@pytest.fixture()
def cm_env(tmp_path, monkeypatch):
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    monkeypatch.delenv('CAOS_NFC_SECTOR_KEY', raising=False)
    fkey = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', fkey)

    class CM:
        def __init__(self):
            self.sec: Dict[str, Dict[str, Any]] = {}

        def get_web_admin_config(self):
            return {'token': 'nfc-sec-token'}

        def get_section(self, name):
            return dict(self.sec.get(name, {}))

        def set_section(self, name, values):
            self.sec.setdefault(name, {}).update({str(k).lower(): v for k, v in values.items()})

        def set(self, section, k, v):
            self.sec.setdefault(section, {})[str(k).lower()] = str(v)

        def get(self, section, k, default=None):
            return self.sec.get(section, {}).get(str(k).lower(), default)

        def get_bool(self, section, k, default=False):
            v = self.sec.get(section, {}).get(str(k).lower(), default)
            return str(v).lower() in ('1', 'true', 'yes', 'on') if isinstance(v, str) else bool(v)

        def get_encryption_key(self):
            return fkey

    cm = CM()
    cm.set_section('NFC', {'sector_key_hex': PRIVATE_KEY_HEX, 'sector': '1', 'block': '5', 'auth_key_type': 'A'})

    store = BioTemplateStore(str(tmp_path / 'dd' / 'biometrics.db'), config_manager=cm)
    cap_repo = CaptureRepository(str(tmp_path / 'dd' / 'capture_versions.db'), config_manager=cm)
    return {'tmp': tmp_path, 'cm': cm, 'store': store, 'cap_repo': cap_repo}


def _pcsc_session_factory(card: FakeM1Card, cfg, backend_override: str = 'pcsc'):
    holders: List[FakePCSCReader] = []

    def factory():
        rd = FakePCSCReader(card)
        holders.append(rd)
        return nc.SectorCardSession(cfg, backend=backend_override, pcsc_reader_provider=lambda: [rd])

    factory.holders = holders
    return factory


def _pn532_session_factory(card: FakeM1Card, cfg, chunk_size: int = 3, port: str = '/dev/ttyUSB99'):
    holders: List[FakePN532Serial] = []

    def sf(p, baud):
        io = FakePN532Serial(card, chunk_size=chunk_size)
        holders.append(io)
        return io

    def factory():
        return nc.SectorCardSession(cfg, backend='pn532_uart', port=port, serial_factory=sf)

    factory.holders = holders
    return factory


# ===========================================================================
# 1. 纯协议与字节级金标准
# ===========================================================================

def test_pcsc_apdu_byte_exact():
    assert nc.pcsc_apdu_get_uid() == [0xFF, 0xCA, 0x00, 0x00, 0x00]
    assert nc.pcsc_apdu_load_key(bytes.fromhex('112233AABBCC'), 0) == [
        0xFF, 0x82, 0x00, 0x00, 0x06, 0x11, 0x22, 0x33, 0xAA, 0xBB, 0xCC]
    # ACR122U 官方认证指令为 5 个参数字节 [01 00 block keyType slot]，整帧 10 字节
    apdu = nc.pcsc_apdu_auth(5, 0x60, 0)
    assert apdu == [0xFF, 0x86, 0x00, 0x00, 0x05, 0x01, 0x00, 0x05, 0x60, 0x00]
    assert len(apdu) == 10 and apdu[4] == 0x05
    assert nc.pcsc_apdu_auth(9, 0x61, 0)[5:] == [0x01, 0x00, 0x09, 0x61, 0x00]
    assert nc.pcsc_apdu_read_block(5) == [0xFF, 0xB0, 0x00, 0x05, 0x10]
    assert nc.pcsc_apdu_write_block(6, bytes(range(16)))[:5] == [0xFF, 0xD6, 0x00, 6, 0x10]


def test_pn532_extract_ack_sticky_noise_and_fragment():
    # 先构造一条合法 PN532 InListPassiveTarget 响应帧 D5 4B ...
    body = [0xD5, 0x4B, 0x01, 0x01, 0x04, 0x00, 0x08, 0x04, 0x04, 0xA3, 0xB2, 0xC1]
    ln = len(body)
    frame = bytes([0, 0, 0xFF, ln, (256 - ln) & 0xFF]) + bytes(body) + bytes([(256 - sum(body)) & 0xFF, 0])
    # 噪声 + ACK + 坏 DCS 帧 + ACK + 真帧（粘连在一起）
    bad = bytearray(frame)
    bad[-2] ^= 0xFF  # 破坏校验和
    buf = bytearray(b'\x99\x88' + ACK + bytes(bad) + ACK + frame)
    got = nc.extract_pn532_frame(buf)
    assert got == bytes(body)
    # 缓冲区残余噪声/坏字节已清理或继续消费后为空
    while nc.extract_pn532_frame(buf) is not None:
        pass
    assert len(buf) < 3

    # 逐字节喂入（半包不消费、全部保留，最后一字节到达后完整解析）
    buf2 = bytearray(ACK)  # 粘连 ACK 帧
    full = ACK + frame
    got2 = None
    for i, b in enumerate(full):
        buf2.append(b)
        r = nc.extract_pn532_frame(buf2)
        if i < len(full) - 1:
            assert r is None, f'第 {i} 字节尚未收完不应出帧'
        else:
            got2 = r
    assert got2 == bytes(body)
    assert len(buf2) == 0


def test_key_and_block_validation_guards():
    with pytest.raises(ValueError):
        nc.normalize_sector_key_hex('FFFFFFFFFFFF')
    with pytest.raises(ValueError):
        nc.normalize_sector_key_hex('000000000000')
    with pytest.raises(ValueError):
        nc.normalize_sector_key_hex('1234')
    assert nc.normalize_sector_key_hex('1a:2b:3c:4d:5e:6f') == PRIVATE_KEY_HEX

    # 0 扇区、16 扇区、尾块(3/7/11...)、越界块号全部拒绝
    for sec, blk in [(0, 1), (16, 64), (1, 7), (1, 3), (2, 11), (1, 8), (3, 0), (1, 12)]:
        with pytest.raises(ValueError):
            nc.validate_sector_block(sec, blk)
    assert nc.validate_sector_block(2, None) == (2, 9)
    assert nc.validate_sector_block('3', 13) == (3, 13)


# ===========================================================================
# 2. 真实会话在两个后端跑通（含 PN532 3 字节微分片）
# ===========================================================================

@pytest.mark.parametrize('backend', ['pcsc', 'pn532_uart'])
def test_session_provision_upgrade_and_readback(cm_env, backend):
    card = FakeM1Card(UID1)
    cfg = cm_env['cm']
    sf = _pcsc_session_factory(card, cfg) if backend == 'pcsc' else _pn532_session_factory(card, cfg, chunk_size=3)

    # 1) 未配私有密钥时不允许加密读写
    bare_cm = type('Bare', (), {'get_section': lambda s, n: {}})()
    r0 = nc.read_live_card_secret(bare_cm, session_factory=sf)
    assert not r0['ok'] and r0['error_code'] == 'no_sector_key'

    # 2) 全新出厂白卡未勾选 init_blank_key：拒绝用私有密钥硬试失败后直接用默认密钥写
    r1 = nc.provision_card_secret_on_reader(cfg, init_blank_key=False, session_factory=sf)
    assert not r1['ok'] and r1['error_code'] == 'sector_auth_failed'
    assert card.blocks[5] == bytearray(16)  # 卡内未做任何写入

    # 3) 勾选全新卡初始化：写随机密钥 + 升级扇区 KeyA + 回读复核成功
    r2 = nc.provision_card_secret_on_reader(cfg, init_blank_key=True, session_factory=sf)
    assert r2['ok'] and r2['sector_key_upgraded'] is True
    assert r2['uid'] == UID1 and len(r2['card_secret']) == 16
    secret = r2['card_secret']
    assert bytes(card.blocks[5]) == secret
    assert card.key_a[1] == PRIVATE_KEY  # 1 号扇区 KeyA 已升级
    assert card.key_a[0] == FACTORY_KEY  # 0 号扇区严禁改动
    assert card.key_a[2] == FACTORY_KEY  # 其它扇区未动
    assert bytes(card.blocks[7][6:9]) == b'\xff\x07\x80'  # 访问位标准 FF0780
    # KeyA 物理不可读回（回读全 0）
    assert card.auth(7, PRIVATE_KEY, 'A')
    assert card.read(7)[:6] == bytes(6) and len(card.read(7)) == 16

    # 4) 旧默认密钥已失效，必须用私有密钥才能读卡内密钥
    card.reset_crypto()
    assert not card.auth(5, FACTORY_KEY, 'A')
    card.reset_crypto()
    r3 = nc.read_live_card_secret(cfg, timeout_sec=3.0, session_factory=sf)
    assert r3['ok'] and r3['card_secret'] == secret and r3['uid'] == UID1

    # 5) 块 0 与尾块即使直接调底层 write_block 也被拒绝
    with nc.SectorCardSession(cfg, backend=backend) as _unused:
        pass  # 仅确认可构造（不打开硬件）
    sess = sf()
    with sess:
        assert sess.open()['ok']
        sess.poll_uid(timeout_sec=2.0)
        assert sess.auth_block(5, PRIVATE_KEY, 'A')[0]
        assert sess.write_block(0, b'\x11' * 16)[0] is False
        assert sess.write_block(7, b'\x11' * 16)[0] is False


def test_nonempty_data_block_never_overwritten_without_flag(cm_env):
    card = FakeM1Card(UID1)
    cfg = cm_env['cm']
    # 预先把目标块 5 写成模拟饭卡数据并用私有密钥认证（卡已设好私有密钥但块非空）
    card.key_a[1] = PRIVATE_KEY
    orig = b'LUNCH-CARD-DATA!'  # 恰好 16 字节
    card.blocks[5][:] = orig
    snapshot_before = copy.deepcopy(card.blocks)

    sf = _pcsc_session_factory(card, cfg)
    out = nc.provision_card_secret_on_reader(cfg, allow_overwrite=False, session_factory=sf)
    assert not out['ok'] and out['code'] == 409 and out['error_code'] == 'data_block_not_empty'
    assert card.blocks == snapshot_before  # 所有 64 块字节级完全未动

    # 明确允许覆盖后才可写，且写入为新随机 16 字节
    out2 = nc.provision_card_secret_on_reader(cfg, allow_overwrite=True, session_factory=sf)
    assert out2['ok'] and bytes(card.blocks[5]) != orig


def test_read_lock_held_and_busy_rejected_nonblocking(cm_env):
    card = FakeM1Card(UID1)
    assert nfc_reader._READ_LOCK.acquire(timeout=0.1)
    try:
        # _READ_LOCK 已被占用 → 快速失败返回 reader_busy，绝不重入死锁或并发抢串口拆帧
        sess = nc.SectorCardSession(cm_env['cm'], backend='pcsc', lock_timeout_sec=0.4,
                                    pcsc_reader_provider=lambda: [FakePCSCReader(card)])
        import time as _t
        t0 = _t.monotonic()
        res = sess.open()
        elapsed = _t.monotonic() - t0
        sess.close()
        assert res['ok'] is False and res['error_code'] == 'reader_busy'
        assert 0.2 <= elapsed < 3.0
        # 释放读锁后同一对象可正常 close 且不会误释放他人持有的锁
    finally:
        assert nfc_reader._READ_LOCK.acquire(blocking=False) is False  # 仍由原持有者持有
        nfc_reader._READ_LOCK.release()
    assert nfc_reader._READ_LOCK.acquire(timeout=0.5) is True
    nfc_reader._READ_LOCK.release()


# ===========================================================================
# 3. 挑战应答：一次性、防重放、跨主体防烧毁、过期拒绝
# ===========================================================================

def test_challenge_store_atomic_consume_and_subject_binding():
    cs = nc.NfcChallengeStore()
    issued = cs.issue('张三', ttl_sec=20)
    cid, nonce = issued['challenge_id'], issued['nonce']
    # 李四冒用张三的 challenge_id：拒绝但不烧毁张三的挑战
    nb_bad, err = cs.consume(cid, '李四', nonce)
    assert nb_bad is None and '其他人员' in err
    # 张三用错误 nonce：原子消费，本次作废
    nb_wrong, err_w = cs.consume(cid, '张三', '00' * 16)
    assert nb_wrong is None
    # 再用正确 nonce 也不行（已作废）
    nb_after, _ = cs.consume(cid, '张三', nonce)
    assert nb_after is None

    # 正常一次性消费：第一次成功返回原 nonce，第二次重放立即失败
    iss2 = cs.issue('张三')
    nb1, e1 = cs.consume(iss2['challenge_id'], '张三', iss2['nonce'])
    nb2, e2 = cs.consume(iss2['challenge_id'], '张三', iss2['nonce'])
    assert e1 == '' and nb1 == bytes.fromhex(iss2['nonce'])
    assert nb2 is None and '已使用' in e2 or '不存在' in e2


def test_challenge_ttl_expiry():
    cs = nc.NfcChallengeStore()
    iss = cs.issue('张三', ttl_sec=5)
    # 直接篡改内部过期时间模拟时间流逝
    cs._items[iss['challenge_id']]['expires'] = 1.0
    nb, err = cs.consume(iss['challenge_id'], '张三', iss['nonce'])
    assert nb is None and '过期' in err


# ===========================================================================
# 4. 模板绑定、原地升级、防降级、核验与秘密零泄漏
# ===========================================================================

def test_sector_hmac_bind_verify_upgrade_and_no_secret_leak(cm_env):
    store, cap_repo, cm, tmp = cm_env['store'], cm_env['cap_repo'], cm_env['cm'], cm_env['tmp']
    card = FakeM1Card(UID1)
    sf = _pcsc_session_factory(card, cm)

    # 先以普通 UID 卡绑定
    uid_sample = BioSample('nfc', {'uid': UID1, 'label': '旧普通卡'})
    r_uid = nfc_mod.enroll_nfc_card(store, cap_repo, '张三', [uid_sample], card_label='旧普通卡')
    assert r_uid['ok']
    cards = nfc_mod.list_nfc_cards(store, '张三')
    assert len(cards) == 1 and cards[0]['security_mode'] == 'uid'
    old_slot = cards[0]['device_id']

    # 纯 UID 此时可通过
    ok_plain = nfc_mod.verify_nfc_for_subject(store, '张三', uid_sample)
    assert ok_plain['passed'] is True

    # 原地升级为 sector_hmac（同一 device_id 槽位不新增行）
    prov = nc.provision_card_secret_on_reader(cm, init_blank_key=True, session_factory=sf)
    assert prov['ok']
    secret = prov.pop('card_secret')
    sec_sample = BioSample('nfc', {'uid': UID1, 'label': '蓝色加密卡'})
    out = nfc_mod.enroll_nfc_card(
        store, cap_repo, '张三', [sec_sample], card_label='蓝色加密卡',
        security_mode='sector_hmac', sector=prov['sector'], block=prov['block'], _card_secret=secret,
    )
    assert out['ok'] is True
    cards2 = nfc_mod.list_nfc_cards(store, '张三')
    assert len(cards2) == 1 and cards2[0]['device_id'] == old_slot
    assert cards2[0]['security_mode'] == 'sector_hmac'

    # 1) 纯 UID（普通键盘读卡器或手输卡号）一律拒绝通过加密卡
    v_uid_only = nfc_mod.verify_nfc_for_subject(store, '张三', uid_sample)
    assert v_uid_only['passed'] is False and v_uid_only['security_mode'] == 'sector_hmac'
    assert '加密' in v_uid_only['reason']

    # 2) 防降级：纯卡号重绑同一卡槽返回 409 拒绝，模板仍为 sector_hmac
    r_down = nfc_mod.enroll_nfc_card(store, cap_repo, '张三', [uid_sample], card_label='恶意降级')
    assert r_down['ok'] is False and r_down['code'] == 409
    assert nfc_mod.list_nfc_cards(store, '张三')[0]['security_mode'] == 'sector_hmac'

    # 3) 本机读卡器现场实时读 secret 核验通过；拿错 secret 失败
    v_live = nfc_mod.verify_nfc_for_subject(store, '张三', uid_sample, _live_card_secret=secret)
    assert v_live['passed'] is True and '加密' in v_live['reason']
    v_bad_secret = nfc_mod.verify_nfc_for_subject(store, '张三', uid_sample, _live_card_secret=b'\x11' * 16)
    assert v_bad_secret['passed'] is False

    # 4) 远程 HMAC 挑战应答：一次性有效、第二次重放失败、错误 proof 也消费随机数
    chal = nc.issue_nfc_challenge('张三')
    proof = nc.compute_card_proof(secret, bytes.fromhex(chal['nonce']), UID1)
    s_proof = BioSample('nfc', {'uid': UID1, 'challenge_id': chal['challenge_id'], 'nonce': chal['nonce'], 'proof': proof})
    v1 = nfc_mod.verify_nfc_for_subject(store, '张三', s_proof)
    assert v1['passed'] is True
    v_replay = nfc_mod.verify_nfc_for_subject(store, '张三', s_proof)
    assert v_replay['passed'] is False  # 重放拒绝

    chal2 = nc.issue_nfc_challenge('张三')
    bad_proof = BioSample('nfc', {'uid': UID1, 'challenge_id': chal2['challenge_id'], 'nonce': chal2['nonce'],
                                  'proof': 'ab' * 32})
    assert nfc_mod.verify_nfc_for_subject(store, '张三', bad_proof)['passed'] is False
    # 同一 challenge 再用真 proof 也不行（错误尝试已消费）
    retry_same = BioSample('nfc', {'uid': UID1, 'challenge_id': chal2['challenge_id'], 'nonce': chal2['nonce'], 'proof': proof})
    assert nfc_mod.verify_nfc_for_subject(store, '张三', retry_same)['passed'] is False

    # 5) 秘密零泄漏检查：meta、raw_source、SQLite 加密 BLOB、list_nfc_cards、EnrollResult、卡上其他块
    sec_hex = secret.hex()
    with store._lock, store._conn() as conn:
        rows = conn.execute('SELECT meta, template FROM bio_templates WHERE subject=? AND modality=?',
                            ('张三', 'nfc')).fetchall()
    assert len(rows) == 1
    assert sec_hex not in rows[0]['meta'] and PRIVATE_KEY_HEX not in rows[0]['meta']
    assert secret not in bytes(rows[0]['template'])  # 密文 BLOB 中不存在明文 secret
    t_dec = BioTemplate.decode(store.cipher.decrypt(rows[0]['template']))
    assert t_dec.arrays['card_secret'].tobytes() == secret  # 解密后模板内含卡内密钥
    assert t_dec.meta.get('security_mode') == 'sector_hmac'
    assert sec_hex not in json.dumps(cards2, ensure_ascii=False)
    assert sec_hex not in json.dumps(out['payload'], ensure_ascii=False)
    assert sec_hex not in json.dumps(out['result'].to_dict(), ensure_ascii=False)
    assert PRIVATE_KEY_HEX not in json.dumps(r_uid['payload'], ensure_ascii=False)
    # 落盘的原始样本/元数据文件（非加密 SQLite BLOB）也不含卡内密钥 hex 或扇区密钥
    for p in Path(tmp).rglob('*'):
        if p.is_file() and p.suffix != '.db':
            raw = p.read_bytes()
            assert sec_hex.encode() not in raw and PRIVATE_KEY_HEX.encode() not in raw, f'秘密泄漏到文件 {p}'


def test_anti_clone_copied_uid_blank_card_fails_live_verify(cm_env):
    """复制卡场景：攻击者只复制了 UID 到一张空白 CUID 卡，本机读卡器读卡内密钥块时读不出一致 secret。"""
    real_card = FakeM1Card(UID1)
    sf = _pcsc_session_factory(real_card, cm_env['cm'])
    prov = nc.provision_card_secret_on_reader(cm_env['cm'], init_blank_key=True, session_factory=sf)
    secret = prov.pop('card_secret')
    sample = BioSample('nfc', {'uid': UID1})
    assert nfc_mod.enroll_nfc_card(cm_env['store'], cm_env['cap_repo'], '张三', [sample],
                                   security_mode='sector_hmac', _card_secret=secret,
                                   sector=prov['sector'], block=prov['block'])['ok']

    # 复制卡：UID 与 real_card 完全一样，但块 5 是空 0x00 且不知道私有 KeyA
    clone_card = FakeM1Card(UID1)
    sf_clone = _pcsc_session_factory(clone_card, cm_env['cm'])
    live = nc.read_live_card_secret(cm_env['cm'], session_factory=sf_clone)
    assert not live['ok']  # 私有扇区密钥认证都过不去（块写保护）

    # 哪怕复制卡用某种方式写入了自己的块，secret 不同也过不了 HMAC 与 live 比对
    verify_fake_live = nfc_mod.verify_nfc_for_subject(
        cm_env['store'], '张三', sample, _live_card_secret=b'\x22' * 16)
    assert verify_fake_live['passed'] is False


# ===========================================================================
# 5. HTTP 接口：权限、防伪造、端到端真会话、零泄漏与 all 铁律
# ===========================================================================

@pytest.fixture()
def http_env(tmp_path, monkeypatch):
    monkeypatch.setenv('CAOS_BIO_ALLOW_PLAINTEXT', '0')
    fkey = Fernet.generate_key().decode()
    monkeypatch.setenv('CAOS_ENCRYPTION_KEY', fkey)
    monkeypatch.delenv('CAOS_NFC_SECTOR_KEY', raising=False)

    class CM:
        def __init__(self):
            self.sec: Dict[str, Dict[str, Any]] = {
                'NFC': {'sector_key_hex': PRIVATE_KEY_HEX, 'sector': '1', 'block': '5', 'auth_key_type': 'A'}
            }

        def get_web_admin_config(self):
            return {'token': 'sector-admin-token'}

        def get_section(self, name):
            return dict(self.sec.get(name, {}))

        def set_section(self, name, values):
            self.sec.setdefault(name, {}).update({str(k).lower(): v for k, v in values.items()})

        def set(self, section, k, v):
            self.sec.setdefault(section, {})[str(k).lower()] = str(v)

        def get(self, section, k, default=None):
            return self.sec.get(section, {}).get(str(k).lower(), default)

        def get_bool(self, section, k, default=False):
            v = self.sec.get(section, {}).get(str(k).lower(), default)
            return str(v).lower() in ('1', 'true', 'yes', 'on') if isinstance(v, str) else bool(v)

        def get_encryption_key(self):
            return fkey

    cm = CM()
    app = Flask(__name__)
    app.secret_key = 'sector-http-test-key'
    from web_admin.biometric_api import create_biometric_blueprint
    bp = create_biometric_blueprint(cm, str(tmp_path))
    app.register_blueprint(bp)
    card = FakeM1Card(UID1)
    sf = _pcsc_session_factory(card, cm)
    monkeypatch.setattr(nc, '_make_session',
                        lambda config_manager, **kw: sf())
    return {'tmp': tmp_path, 'cm': cm, 'app': app, 'card': card, 'bp': bp}


def _login(client, user='admin'):
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        sess['user'] = user


def test_http_authz_config_and_forge_guards(http_env):
    app = http_env['app']
    anon = app.test_client()
    # 匿名全部 401
    assert anon.get('/api/biometrics/nfc/sector/config').status_code == 401
    assert anon.post('/api/biometrics/nfc/challenge', json={'subject': '张三'}).status_code == 401
    assert anon.post('/api/biometrics/nfc/sector/bind', json={'subject': '张三'}).status_code == 401
    assert anon.post('/api/biometrics/nfc/sector/verify', json={'subject': '张三'}).status_code == 401
    assert anon.post('/api/biometrics/nfc/sector/config', json={'sector_key_hex': 'ABCDEF123456'}).status_code == 401

    # 普通管理员会话：能读公开配置、申领挑战，但不能修改全局私有扇区密钥（仅超管/Token）
    mgr = app.test_client()
    _login(mgr, '普通管理员甲')
    r_cfg = mgr.get('/api/biometrics/nfc/sector/config')
    assert r_cfg.status_code == 200
    d_cfg = r_cfg.get_json()['data']
    assert d_cfg['sector_key_configured'] is True and d_cfg['sector'] == 1 and d_cfg['block'] == 5
    assert 'sector_key_hex' not in d_cfg and PRIVATE_KEY_HEX not in r_cfg.get_data(as_text=True)

    r_forbid = mgr.post('/api/biometrics/nfc/sector/config', json={'sector_key_hex': 'AABBCCDDEEFF'})
    assert r_forbid.status_code == 403
    assert http_env['cm'].get_section('NFC').get('sector_key_hex') == PRIVATE_KEY_HEX  # 未被篡改

    # 超管保存密钥：拒绝默认 FFFFFFFFFFFF，正常私有密钥写入后不出现于响应
    admin = app.test_client()
    _login(admin, 'admin')
    assert admin.post('/api/biometrics/nfc/sector/config', json={'sector_key_hex': 'FFFFFFFFFFFF'}).status_code == 400
    assert admin.post('/api/biometrics/nfc/sector/config', json={'sector': 0}).status_code == 400
    assert admin.post('/api/biometrics/nfc/sector/config', json={'sector': 1, 'block': 7}).status_code == 400  # 尾块
    ok_save = admin.post('/api/biometrics/nfc/sector/config',
                         json={'sector_key_hex': 'B1C2D3E4F5A6', 'sector': 2, 'auth_key_type': 'A'})
    assert ok_save.status_code == 200
    assert 'B1C2D3E4F5A6' not in ok_save.get_data(as_text=True)
    # 恢复为后续测试统一的私有密钥与块 5
    admin.post('/api/biometrics/nfc/sector/config',
               json={'sector_key_hex': PRIVATE_KEY_HEX, 'sector': 1, 'auth_key_type': 'A'})
    assert http_env['cm'].get_section('NFC').get('block') == '5'

    # 普通 /enroll 伪造加密绑定或传 _card_secret 一律 400 拒绝
    forge = admin.post('/api/biometrics/enroll', json={
        'subject': '张三', 'modality': 'nfc', 'uid': UID1,
        'security_mode': 'sector_hmac', '_card_secret': '11' * 16,
    })
    assert forge.status_code == 400
    forge2 = admin.post('/api/biometrics/enroll', json={
        'subject': '张三', 'modality': 'nfc', 'uid': UID1, '_card_secret': '11' * 16,
    })
    assert forge2.status_code == 400


def test_http_end_to_end_real_session_bind_challenge_verify_and_policy_rule(http_env):
    app = http_env['app']
    card = http_env['card']
    admin = app.test_client()
    _login(admin, 'admin')

    # 1) 超管为本机服务器写全新白卡（init_blank_key=True）：真实走 APDU → M1 认证 → 写块 → 升级尾块 → 落加密库
    r_bind = admin.post('/api/biometrics/nfc/sector/bind', json={
        'subject': '张三', 'card_label': '加密门禁卡', 'init_blank_key': True, 'timeout_sec': 4,
    })
    body_text = r_bind.get_data(as_text=True)
    assert r_bind.status_code == 200, body_text
    d_bind = r_bind.get_json()['data']
    assert d_bind['security_mode'] == 'sector_hmac' and d_bind['sector_key_upgraded'] is True
    assert card.key_a[1] == PRIVATE_KEY and card.key_a[0] == FACTORY_KEY

    # 响应与卡片列表里绝不出现密钥（完整 UID 在 sector 接口响应里也不返回）
    assert PRIVATE_KEY_HEX not in body_text and UID1 not in body_text
    stored_block = bytes(card.blocks[5])
    assert stored_block.hex() not in body_text

    # 卡片列表标出「sector_hmac」且不含卡内密钥
    r_list = admin.get('/api/biometrics/nfc/cards?subject=张三')
    assert r_list.get_json()['data'][0]['security_mode'] == 'sector_hmac'
    assert stored_block.hex() not in r_list.get_data(as_text=True)

    # 2) /nfc/challenge 签发一次性随机数 + 本地计算 HMAC → /verify/mfa 提交
    #    注意：该人员默认策略未配置多因子 → override 仅超管测试台可用；这里先配「加密卡 + 签名」all 策略
    #    验证 NFC 单因子策略会被保存接口拒绝，然后用联调 override 验证 HMAC 样本核验本身，再验证非 override 运行时拦截。
    pol_single = admin.post('/api/biometrics/policy', json={
        'subject': '张三', 'rule': 'all', 'factors': ['nfc'], 'enabled': True, 'enforce_enrolled': True,
    })
    assert pol_single.status_code == 400  # NFC 单独作为认证策略被拒
    pol_any = admin.post('/api/biometrics/policy', json={
        'subject': '张三', 'rule': 'any', 'factors': ['nfc', 'face'], 'enabled': True, 'enforce_enrolled': False,
    })
    assert pol_any.status_code == 400  # NFC 放进 any 被拒

    # 申领随机数（普通登录会话也能为自己的核验申领；必须带 subject）
    assert admin.post('/api/biometrics/nfc/challenge', json={}).status_code == 400
    r_chal = admin.post('/api/biometrics/nfc/sector/challenge', json={'subject': '张三'})
    assert r_chal.status_code == 200
    chal = r_chal.get_json()['data']
    assert len(chal['nonce']) == 32 and chal['challenge_id']
    proof = nc.compute_card_proof(stored_block, bytes.fromhex(chal['nonce']), UID1)

    # override=True 仅供超管硬件联调（不开门不发会话），测试 NFC 因子核验结果本身
    body_verify = {
        'subject': '张三',
        'override_policy': {'rule': 'all', 'factors': ['nfc', 'signature']},
        'samples': {'nfc': {'uid': UID1, 'challenge_id': chal['challenge_id'], 'nonce': chal['nonce'], 'proof': proof}},
    }
    r_v1 = admin.post('/api/biometrics/verify/mfa', json=body_verify)
    assert r_v1.status_code == 200
    v1 = r_v1.get_json()['data']
    assert v1['results']['nfc']['passed'] is True, v1
    # 未提供签名因子 → 按 all 规则整体仍不放行（NFC 不替代生物因子）
    assert v1['passed'] is False and 'signature' in v1['missing']
    assert stored_block.hex() not in r_v1.get_data(as_text=True)

    # 同一随机数第二次提交（重放）→ NFC 因子核验立即失败
    r_replay = admin.post('/api/biometrics/verify/mfa', json=body_verify)
    assert r_replay.get_json()['data']['results']['nfc']['passed'] is False

    # 纯 UID 走 /verify/mfa 打加密卡：无论是否 override 都拒绝 NFC 因子
    r_uid_attack = admin.post('/api/biometrics/verify/mfa', json={
        'subject': '张三', 'override_policy': {'rule': 'all', 'factors': ['nfc', 'signature']},
        'samples': {'nfc': {'uid': UID1, 'security_mode': 'uid'}},
    })
    assert r_uid_attack.get_json()['data']['results']['nfc']['passed'] is False

    # 3) 服务器读卡器现场核验 /nfc/sector/verify：放真卡通过，换一张克隆 UID 空白卡失败
    r_live_ok = admin.post('/api/biometrics/nfc/sector/verify', json={'subject': '张三', 'timeout_sec': 3})
    d_live_ok = r_live_ok.get_json()['data']
    assert r_live_ok.status_code == 200 and d_live_ok['passed'] is True
    assert stored_block.hex() not in r_live_ok.get_data(as_text=True)

    # 模拟卡片被拿走/换成只复制了 UID 的另一张卡（新建另一块卡对象，换 _make_session）
    clone_card = FakeM1Card(UID1)
    sf_clone = _pcsc_session_factory(clone_card, http_env['cm'])
    orig_make = nc._make_session
    nc._make_session = lambda cm, **kw: sf_clone()
    try:
        r_live_bad = admin.post('/api/biometrics/nfc/sector/verify', json={'subject': '张三', 'timeout_sec': 3})
        assert r_live_bad.get_json()['data']['passed'] is False
    finally:
        nc._make_session = orig_make

    # 4) HTTP 防降级：对已加密卡再调普通绑定 → 409
    r_down_http = admin.post('/api/biometrics/enroll', json={'subject': '张三', 'modality': 'nfc', 'uid': UID1})
    assert r_down_http.status_code == 409
    # 跨人抢绑 → 409（且加密绑定写卡前拦截不改卡）
    before_bytes = bytes(card.blocks[5])
    r_steal = admin.post('/api/biometrics/nfc/sector/bind', json={'subject': '李四', 'allow_overwrite': True})
    assert r_steal.status_code == 409
    assert bytes(card.blocks[5]) == before_bytes  # 李四写卡前被拦，张三卡内数据未变

    # 5) 解密数据库确认卡内 secret 只存于加密 BLOB
    from biometrics import BioTemplateStore
    db_store = BioTemplateStore(str(http_env['tmp'] / 'dd' / 'biometrics.db'), config_manager=http_env['cm'])
    with db_store._lock, db_store._conn() as conn:
        r = conn.execute("SELECT meta, template FROM bio_templates WHERE subject='张三' AND modality='nfc'").fetchone()
    assert r is not None
    t = BioTemplate.decode(db_store.cipher.decrypt(r['template']))
    assert t.arrays['card_secret'].tobytes() == stored_block
    assert stored_block.hex() not in r['meta']


def test_http_mfa_verify_never_accepts_live_secret_injection(http_env):
    """攻击者在 HTTP JSON 里塞 `_live_card_secret` / `nfc_live_secret` 企图绕过 HMAC 必须完全无效。"""
    admin = http_env['app'].test_client()
    _login(admin, 'admin')
    # 先用库内正常流程给张三绑定一个加密卡，secret 设为已知 S
    secret = b'\x5a' * 16
    sample = BioSample('nfc', {'uid': UID2})
    nfc_mod.enroll_nfc_card(http_env_store(http_env), http_env_cap(http_env), '张三', [sample],
                            security_mode='sector_hmac', _card_secret=secret, sector=1, block=5)

    # 客户端提交假 secret + 真 UID，服务端不得读取客户端传入的 secret 字段
    r = admin.post('/api/biometrics/verify/mfa', json={
        'subject': '张三', 'override_policy': {'rule': 'all', 'factors': ['nfc', 'signature']},
        'samples': {'nfc': {'uid': UID2, '_live_card_secret': secret.hex(), 'card_secret': secret.hex()}},
        'nfc_live_secret': secret.hex(),
    })
    assert r.status_code == 200
    assert r.get_json()['data']['results']['nfc']['passed'] is False


def http_env_store(env):
    from biometrics import BioTemplateStore
    return BioTemplateStore(str(env['tmp'] / 'dd' / 'biometrics.db'), config_manager=env['cm'])


def http_env_cap(env):
    return CaptureRepository(str(env['tmp'] / 'dd' / 'capture_versions.db'), config_manager=env['cm'])


# ===========================================================================
# 6. 前端与 CSP 静态约束
# ===========================================================================

def test_frontend_csp_and_no_secret_in_client_post():
    root = Path(__file__).resolve().parents[1]
    html = (root / 'web_admin' / 'templates' / 'features.html').read_text(encoding='utf-8')
    js = (root / 'web_admin' / 'static' / 'js' / 'pages' / 'mfa_admin.js').read_text(encoding='utf-8')
    for dom_id in ('mfaNfcSectorKeyInput', 'mfaNfcSectorBindBtn', 'mfaNfcSectorSaveKeyBtn', 'mfaVerifyNfcSectorBtn'):
        assert f'id="{dom_id}"' in html
        assert f"$('{dom_id}')" in js
    # 修正旧误导文案（NFC 不可进 any）
    assert '支持 all 全部通过 / any 任一通过' not in html
    assert '禁止单独放行' in html
    # 严格 CSP：新加控件无内联事件
    import re
    assert not re.search(r'\son(click|change|load|input|submit)\s*=', html, re.I)
    assert 'innerHTML' not in js[js.index('/* ---------- 加密 NFC'):js.index('function acceptNfcInput')]
    # 客户端写卡请求 body 不携带任何密钥字段
    seg = js[js.index('post(\'/api/biometrics/nfc/sector/bind\''):]
    seg = seg[:seg.index('}).then') + 3]
    assert 'sector_key_hex' not in seg and 'card_secret' not in seg
