"""设备 UID、私钥和机器指纹的最小单测。"""

from __future__ import annotations

import base64
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from sideUI.device_identity import (
    DeviceIdentity,
    _clean_serial,
    board_serial_hash,
    hardware_fingerprint,
)
from sideUI.kiosk.data import KioskConfig


def test_board_serial_cleaning() -> None:
    assert _clean_serial('  ABC123  ') == 'ABC123'
    assert _clean_serial('To be filled by O.E.M.') == ''
    assert _clean_serial('Default string') == ''
    assert _clean_serial('') == ''
    assert len(board_serial_hash()) in (0, 64)


def test_identity_key_and_signature(tmp_path: Path) -> None:
    config = KioskConfig(tmp_path / 'config.ini')
    identity = DeviceIdentity(config)
    assert identity.key_path.exists()
    assert len(base64.b64decode(identity.public_key_b64())) == 32
    signature = identity.sign_b64(b'hello')
    public = Ed25519PublicKey.from_public_bytes(
        base64.b64decode(identity.public_key_b64()))
    public.verify(base64.b64decode(signature), b'hello')
    assert identity.key_id() == identity.key_id()
    assert len(hardware_fingerprint()) == 64


def test_reload_keeps_same_key(tmp_path: Path) -> None:
    config = KioskConfig(tmp_path / 'config.ini')
    first = DeviceIdentity(config)
    second = DeviceIdentity(config)
    assert first.public_key_b64() == second.public_key_b64()
