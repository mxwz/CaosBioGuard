# X2000 Face / Palm Vein Recognition Module — Development Requirements

> Version: v0.3 | Status: plaintext serial driver layer, standalone device module and the terminal no-video-frame recognition source are implemented
> Code: `x2000/` | Integration notes: `docs/x2000-module_en.md`
> Protocol basis: X2000 Face Recognition Module Communication Protocol V1.0

[**简体中文**](x2000_开发需求文档.md) | [**English**](x2000-requirements_en.md)

---

## 1. Background and goals

Caos BioGuard is a **distributed face access control and attendance system**: the cloud `web_admin` handles central management, and the edge `sideUI` performs camera face recognition using `InsightFace`. The roadmap already includes "multi-biometric fusion (face + palm vein)".

The X2000 is a **face + palm vein recognition hardware module with its own algorithms**, communicating with the host over UART. Goals for adopting it:

1. Give the edge **hardware-level face/palm recognition** alongside camera recognition (the module extracts features and matches internally, so the host runs no large model).
2. Provide an **independent, reusable, debuggable** serial driver layer that hides protocol details and lets upper layers (`sideUI` / `web_admin` / third-party scripts) integrate freely.

This phase (phase 0) delivers only the **plaintext serial driver layer**; encryption, UI integration and the rest follow the roadmap.

---

## 2. Terms and objects

| Term | Description |
| :--- | :--- |
| Host | The host machine running this driver (PC / Raspberry Pi / turnstile host) |
| Module | The X2000 hardware module |
| SyncWord | Frame sync word `0xEF 0xAA` |
| REPLY | The module's response to a command (`mid + result + data`) |
| NOTE | A message the module pushes on its own (READY / face state / OTA etc.) |
| IMAGE | Image data sent back by the module |

---

## 3. Hardware interface and serial parameters

| Item | Value |
| :--- | :--- |
| Interface | UART serial |
| Baud rate | 115200 (default, configurable) |
| Data bits | 8 |
| Stop bits | 1 |
| Parity | None |
| Flow control | None |
| Power-on init | About 1.1 s, then it reports `NID_READY` |

### 3.1 Raspberry Pi 5 deployment notes

The driver layer is pure Python + `pyserial` and cross-platform; Raspberry Pi 5 (Raspberry Pi OS, Python 3.11) runs it unchanged.

1. Install the dependency: `pip install pyserial`
2. Enable UART:
   - Append `enable_uart=1` to `/boot/firmware/config.txt`
   - `sudo raspi-config` → Interface Options → Serial Port: disable the "login shell" and enable "serial port hardware"
   - After rebooting use device `/dev/serial0` (GPIO14 TX / GPIO15 RX, i.e. `/dev/ttyAMA0`)
3. Grant permissions: `sudo usermod -aG dialout $USER`
4. When using a USB-to-TTL adapter the device is `/dev/ttyUSB0` (or `/dev/ttyACM0`)

Command-line examples:

```bash
python -m x2000 --port /dev/serial0 version
python -m x2000 --port /dev/ttyUSB0 enroll-palm --name "Zhang San"
```

Hardware notes:

- **Levels**: Pi 5 GPIO is 3.3 V and not 5 V tolerant. The X2000 is 3.3 V TTL and can connect to GPIO14/15 directly; 5 V TTL or RS232 requires level conversion.
- **Common ground**: X2000 and Pi 5 must share ground, with TX↔RX crossed.
- Before wiring, confirm the module's TX/RX/power pins and supply range against the X2000 product specification V1.0.

---

## 4. Communication protocol

### 4.1 Frame format

```
SyncWord(2) | MsgID(1) | Size(2, big-endian) | Data(N) | ParityCheck(1)
```

- `ParityCheck` = byte-wise **XOR** of all bytes except SyncWord (MsgID + Size + Data).
- `Size` is the Data length in bytes, big-endian, `0 <= Size <= 65535`.
- Message types: `REPLY(0x00)`, `NOTE(0x01)`, `IMAGE(0x02)`.
- A single image frame is at most 4000 bytes.

### 4.2 REPLY data

```
mid(1) | result(1) | data(n)
```

See 4.5 for `result` values.

### 4.3 NOTE data

```
nid(1) | data(n)
```

| nid | Description |
| :--- | :--- |
| `NID_READY(0)` | Module ready; the first data byte is the firmware kind (may be ignored) |
| `NID_FACE_STATE(1)` | Algorithm face/palm information (`s_note_data_face`) |
| `NID_UNKNOWNERROR(2)` | Unknown error |
| `NID_OTA_DONE(3)` | OTA complete |
| `NID_EYE_STATE(4)` | Eye open/closed state |

`s_note_data_face` (8 int16 fields, **little-endian / LSB**): `state, left, top, right, bottom, yaw, pitch, roll`.

### 4.4 Key byte-order conventions

The protocol uses **mixed byte order**; each field follows the documented convention:

| Field | Byte order |
| :--- | :--- |
| `user_id` (`heb/leb` two bytes) | big-endian / MSB (`heb << 8 \| leb`) |
| Image size / offset / firmware packet sequence | big-endian / MSB |
| Image width and height (receiving image resolution) | little-endian / LSB |
| int16 fields of `s_note_data_face` | little-endian / LSB (measured: `state=0x01 0x00 → 1`) |

### 4.5 Result codes (`result`)

| code | Description |
| :--- | :--- |
| 0 | Success |
| 1 | Module rejected the command |
| 2 | Algorithm terminated |
| 4 | Camera open failed |
| 8 | No enrolled users |
| 9 | Exceeded the maximum number of users |
| 10 | Face already enrolled |
| 12 | Liveness detection failed |
| 13 | Enrolment/unlock timeout |
| 239 | Palm vein verification failed |
| 241 | Duplicate palm vein |
| … | See `x2000/constants.py` for the rest |

---

## 5. Command set (wrapped in this phase)

| Command | Code | Driver method | Description |
| :--- | :--- | :--- | :--- |
| `MID_RESET` | 0x10 | `reset()` | Reset to standby |
| `MID_GETSTATUS` | 0x11 | `get_status()` | Query working state |
| `MID_VERIFY` | 0x12 | `verify()` | Authentication/unlock |
| `MID_ENROLL` | 0x13 | `enroll_face()` | Interactive enrolment (single direction) |
| `MID_ENROLL_SINGLE` | 0x1D | `enroll_face_single()` / `enroll_palm()` | Single-frame / palm vein enrolment |
| `MID_DELUSER` | 0x20 | `delete_user()` | Delete one user |
| `MID_DELALL` | 0x21 | `delete_all()` | Bulk delete |
| `MID_GETUSERINFO` | 0x22 | `get_user_info()` | Query user information |
| `MID_FACERESET` | 0x23 | `face_reset()` | Reset algorithm state |
| `MID_GET_ALL_USERID` | 0x24 | `get_all_user_ids()` | Get all user IDs |
| `MID_GET_VERSION` | 0x30 | `get_version()` | Software version |
| `MID_GETLIBRARY_VERSION` | 0xF3 | `get_library_version()` | Algorithm library version |
| `MID_SNAPIMAGE` | 0x16 | `snapshot()` | Capture and store an image |
| `MID_GETSAVEDIMAGE` | 0x17 | `get_saved_image_size()` | Query image size |
| `MID_UPLOADIMAGE` | 0x18 | `upload_image_chunk()` / `capture_image()` | Download an image |

> Unwrapped commands (OTA, encryption, enrolment from a pushed photo, threshold settings, etc.) can be called through the low-level `client.request()`; high-level methods are added as needed later.

---

## 6. System architecture and layering

```
┌─────────────────────────────────────────────────┐
│ Application layer (sideUI / web_admin / scripts / CLI) │
└───────────────────────┬─────────────────────────┘
                        │ high-level business API
┌───────────────────────▼─────────────────────────┐
│ x2000.client  X2000Client (enrol/verify/delete/capture) │
├─────────────────────────────────────────────────┤
│ x2000.transport  SerialTransport (frame I/O/resync) │
├─────────────────────────────────────────────────┤
│ x2000.frame  Frame / pack / unpack / XOR checksum │
├─────────────────────────────────────────────────┤
│ x2000.constants / errors (protocol constants / exceptions) │
└───────────────────────┬─────────────────────────┘
                        │ pyserial
              UART (115200 8N1) → X2000 module
```

Design principle: **the driver layer is decoupled from business logic**. `x2000` depends only on `pyserial`, not on the project's database, UI or configuration modules, so any upper layer can `import` it freely.

---

## 7. Module design

### 7.1 Directory structure

```
x2000/
  __init__.py       # public API exports
  constants.py      # protocol constants, enums, name maps
  errors.py         # exception hierarchy
  frame.py          # frame packing/unpacking/XOR checksum/byte read-write
  transport.py      # serial open/frame I/O/sync-word resync
  client.py         # X2000Client high-level business API (script style)
  config.py         # [X2000] configuration parsing
  events.py         # event and business result structures
  device.py         # resident device session: frame thread, serialised commands, auto reconnect
  service.py        # business service: auth/enrol/users/capture/unlock linkage
  adapter.py        # plugin adapter (VendorAdapter)
  __main__.py       # command-line debugging tool (python -m x2000 ...)
```

### 7.2 Core classes

| Class | Responsibility |
| :--- | :--- |
| `SerialTransport` | Serial lifecycle, byte-wise sync-word location, frame parsing, XOR checksum, timeouts |
| `X2000Client` | Wraps business semantics and unifies `REPLY/NOTE/IMAGE` collection and callbacks |
| `Frame` | Data structure for one message frame |
| `Reply / FaceState / VerifyResult / EnrollResult / UserInfo` | Result data structures |

### 7.3 Key interface conventions

- `X2000Client.request(msgid, data, timeout, on_note, on_image) -> Reply`
  Sends a command and keeps reading frames, collecting NOTE/IMAGE, until the target `REPLY` arrives or the timeout expires.
- `on_note(nid, payload)` lets upper layers show face position and pose live during enrolment/verification to guide the user.

---

## 8. Key business flows

### 8.1 Power-up and connection

1. `connect()` opens the serial port and clears buffers.
2. Optionally `wait_ready()` waits for `NID_READY` (power-up/reset scenarios).
3. `get_version()` / `get_status()` probe connectivity.

### 8.2 Enrolment (face)

1. `enroll_face(name, face_direction=…)` sends `MID_ENROLL`.
2. The module keeps reporting face state through `NID_FACE_STATE`, and the host guides the user's posture accordingly.
3. Success returns `user_id`; failure returns the specific `result` reason (liveness failure / timeout / already enrolled, etc.).

### 8.3 Enrolment (palm vein)

`enroll_palm(name)` → `MID_ENROLL_SINGLE` with `face_direction=0xFD`; the rest is the same.

### 8.4 Unlock (authentication)

`verify(timeout, verify_mode)` → on success returns `user_id / user_name / admin / unlock_status`.

### 8.5 Image capture

`capture_image()` combines `GETSAVEDIMAGE` (get the size) with `UPLOADIMAGE` (chunked download ≤ 4K).

---

## 9. Exceptions and timeout handling

| Exception | Trigger | Recommended handling |
| :--- | :--- | :--- |
| `SerialConnectionError` | Serial open/read/write failure | Check port occupancy, driver, wiring order |
| `FrameParseError` | Incomplete frame / wrong sync word | Check baud rate, cable, levels |
| `ChecksumError` | XOR checksum failure | High interference; consider resending/resyncing |
| `X2000Timeout` | Waiting for a reply timed out | Send `MID_GETSTATUS` to check for a hang; `reset` or power-cycle if needed |
| `X2000ResultError` | Module returned a non-zero result code | Prompt the user using `result_name()` |

The protocol layer implements **automatic sync-word resynchronisation** and tolerates a few noise bytes causing misalignment.

---

## 10. Roadmap

| Phase | Content | Status |
| :--- | :--- | :--- |
| 0 | Plaintext serial driver layer (this phase) | ✅ Done |
| 1 | Standalone device module: resident frame reading / events / auto reconnect / configuration / plugin manifest / CLI (see `docs/x2000-module_en.md`) | ✅ Delivered (terminal recognition source is phase 2) |
| 2 | Edge `sideUI` bridge: with `[Terminal] recognize_source=x2000` the module captures and matches internally, reusing existing access/attendance/events/unlock; no video frames needed | ✅ Recognition UI wired; module-side enrolment page/voice announcements/log upload pending |
| 3 | `web_admin` bridge: push cloud person data (user_id / name) to the module, upload recognition logs | Not started |
| 4 | Encrypted communication: `MID_SET_RELEASE_ENC_KEY` + `MID_INIT_ENCRYPTION` + AES | Not started |
| 5 | Multi-biometric fusion: face + palm vein combined authentication, threshold/security-level tuning (`MID_SET_THRESHOLD_LEVEL`) | Not started |
| 6 | Extended capabilities: OTA firmware upgrade, enrolment from a pushed photo (`MID_ENROLL_FROM_IMAGE`), cross-device enrolment migration (`MID_TRANS_FILE_PACKET` / `MID_GET_LOGFILE`) | Not started |

---

## 11. Testing and acceptance

### 11.1 Driver-layer unit self-checks (no hardware)

- Frame packing/unpacking and XOR checksum correctness (`x2000.frame`).
- Exception paths: checksum failure, corrupted sync word, timeout.

### 11.2 Integration acceptance (real module required)

1. `python -m x2000 --port <port> version` returns a version number.
2. After a successful `enroll-face` / `enroll-palm`, `list` shows the user.
3. `verify` returns the correct `user_id / user_name`.
4. After `delete`, the `list` count decreases.
5. `capture` downloads and saves an image.

---

## 12. Items to verify (must be confirmed on real hardware)

1. **`s_note_data_face` byte order**: ✅ measured as **little-endian**; `parse_face_state` now uses `read_int16_le`.
2. **User name encoding**: `utf-8` by default, some firmware may need `gbk`; switch with the `name_encoding` argument.
3. **Bitmap user ID numbering start**: inferred as **1-based** from the documentation example (`0x08 0x03 → 4,9,10`).
4. **Single IMAGE chunking strategy**: downloads are chunked at ≤ 4000 bytes by default; confirm actual module behaviour.

---

## 13. Risks and caveats

- Plaintext mode provides no integrity or confidentiality protection and is for development debugging only; **production must enable the phase 3 encryption**.
- Host and module must **share ground** and use exactly the same baud rate, otherwise frame errors and timeouts are likely.
- The module does not respond to commands within about 1.1 s of power-up; use `wait_ready` or `ping` after connecting.
- Biometric data is sensitive personal information; deployment must comply with PIPL, GDPR and similar regulations (see the project's `DISCLAIMER.md`).
