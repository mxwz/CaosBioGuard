# X2000 Face / Palm Vein Module Integration (standalone module)

> Applies to: Raspberry Pi / industrial PC connecting a Xitu Zhiguang (西图之光) X2000 module over UART
> Code: `x2000/` | Plugin manifest: `plugins/available/x2000_face_palm/`
> Protocol basis: X2000 Face Recognition Module Communication Protocol V1.0

[**简体中文**](x2000-module.md) | [**English**](x2000-module_en.md)

## 1. Module boundary

The X2000 **runs its own algorithm and performs 1:N matching inside the module**; it never exports feature templates to the host.
So it is not integrated as a "template-based SDK" in `biometrics` but as a standalone **device-level recognition module**:

- When disabled, nothing else in the project (camera face, attendance, sync) is affected;
- When enabled, `X2000Service` provides authentication, enrolment, user management, capture and event callbacks;
- After a successful match it can call `HardwareManager.unlock()` to open the door, or only notify the upper layer for attendance.

```
┌────────────────────────────────────────────┐
│ sideUI / scripts / third-party processes    │
└───────────────┬────────────────────────────┘
                │ X2000Service (business: auth/enrol/users/events)
┌───────────────▼────────────────────────────┐
│ X2000Device (resident frame reader, serial  │
│ commands, auto reconnect)                   │
├────────────────────────────────────────────┤
│ x2000.transport / frame / constants         │
└───────────────┬────────────────────────────┘
                │ pyserial 115200 8N1
            X2000 module
```

## 2. Directory

```text
x2000/
  config.py     # [X2000] configuration parsing (X2000Settings)
  events.py     # event and result structures (X2000Event / VerifyOutcome / EnrollOutcome)
  device.py     # resident device session: frame thread, NOTE/IMAGE dispatch, serialised commands, reconnect
  service.py    # business service: auth, enrolment, user management, capture, unlock linkage
  ui_bridge.py  # terminal bridge: face_state → guidance text, VerifyOutcome → standard result (no Qt)
  adapter.py    # plugin adapter (VendorAdapter, capabilities identify / user_manage)
  client.py     # original script-style client, still used for CLI debugging
  transport.py  # serial frame transport
  frame.py      # packing / unpacking / XOR checksum
  constants.py  # protocol constants
  __main__.py   # python -m x2000 debugging tool

sideUI/terminal/
  x2000_source.py  # QThread recognition source: resident VERIFY, emits guidance/state/FaceResult

plugins/available/x2000_face_palm/
  plugin.toml   # plugin manifest: modalities=face,palmprint; permissions=serial
  adapter.py    # plugin entry Plugin(X2000DeviceAdapter)
```

## 3. Configuration

Add a `[X2000]` section to the active edge config `edge.ini` (legacy `config.ini` is never read):

| Key | Default | Description |
|---|---|---|
| `enabled` | `false` | Whether this module is enabled (read by the upper layer; the module itself does not hard-bind to it) |
| `port` | empty | Serial port, e.g. `/dev/serial0`, `/dev/ttyUSB0`, `COM3`; empty uses the platform default |
| `baudrate` | `115200` | Baud rate, must match the module |
| `encoding` | `utf-8` | User name encoding; old firmware may need `gbk` |
| `verify_mode` | `0` | 0 face; 1 palm vein; 2 iris; 4 QR code; 8 face + palm vein |
| `verify_timeout` | `10` | Verification timeout (seconds, 1–255) |
| `enroll_timeout` | `30` | Single enrolment timeout (seconds) |
| `auto_unlock` | `0` | Whether to call hardware unlock automatically after a successful match |
| `unlock_seconds` | `3` | Unlock pulse duration |
| `reconnect_interval` | `5` | Reconnect interval (seconds) |
| `auto_reconnect` | `1` | Whether to reconnect after serial link loss |
| `serial_timeout` | `1.0` | Per read/write serial timeout |
| `ready_timeout` | `3.0` | Wait time for READY after power-up |
| `log_events` | `1` | Whether to write device events to the debug log |

`X2000Settings` also accepts spellings such as `SerialPort`, `Baud` and `reconnect_seconds`; key names are case- and hyphen-insensitive.

## 4. Standalone verification (no UI changes needed)

```bash
# Self-check: serial port, module state, firmware version, registered user count
python -m x2000 --port /dev/serial0 doctor

# Resident watch: print face position/pose and connection state live, to tune the mounting angle
python -m x2000 --port /dev/serial0 watch --seconds 60

# The original script commands still work
python -m x2000 --port /dev/serial0 version
python -m x2000 --port /dev/serial0 enroll-palm --name "Zhang San"
python -m x2000 --port /dev/serial0 verify --timeout 10
python -m x2000 --port /dev/serial0 list
```

On a Raspberry Pi 5 using the on-board UART: add `enable_uart=1` to `/boot/firmware/config.txt`, use `raspi-config` to disable the serial login shell and enable serial hardware (device `/dev/serial0`), and add the current user to the `dialout` group. Wiring notes:

- The module is powered from 5–9 V (typically 5 V / 316 mA); its UART is 3.3 V TTL and can connect directly to Pi GPIO14/15;
- X2000 and the Pi must share a ground, with TX/RX crossed (module TX → Pi RX, module RX → Pi TX);
- 5 V TTL or RS232 requires level conversion; never connect those to the Pi's 3.3 V GPIO directly.

### 4.1 Door-viewer USB (UVC) note

The X2000 is a three-in-one "face + palm vein + door viewer" module:

- **UART**: the recognition and control channel, carrying every capability of this module;
- **USB (UVC)**: the door-viewer video channel, independent of the recognition protocol.

Leaving the door-viewer USB unconnected does not affect face/palm enrolment and unlocking. Once connected it can be used as one more UVC camera via `sideUI`'s `[Camera]` configuration (OpenCV / V4L2), and video intercom can be considered later; it is not part of this module's authentication protocol and needs no new serial configuration.

## 5. Code integration

### 5.1 Minimal integration (standalone process or sideUI)

```python
from x2000 import X2000Service
from x2000.config import X2000Settings

service = X2000Service(
    X2000Settings.from_config(config),      # reads [X2000]
    hardware=self.hardware,                 # optional: HardwareManager
    on_granted=lambda outcome: print('granted', outcome.user_name),
)
service.add_listener(lambda ev: print(ev.kind, ev.data))
service.start(wait_ready=True)

outcome = service.authenticate(timeout=10, mode=0)
if outcome.success:
    ...  # record attendance / announce / write the event store

service.stop()
```

`X2000Service` depends only on configuration, the serial port and an optional `hardware.unlock()`; it imports neither the project database nor the UI, so it can be reused directly in `sideUI/terminal`, `sideUI/kiosk`, standalone scripts or even other projects.

### 5.2 Events

| Event | Description |
|---|---|
| `device.connected` / `device.disconnected` | Serial connection state changes |
| `device.ready` | Module finished power-on initialisation |
| `device.face_state` | Face position, pose and state during verification/enrolment (guides the user) |
| `device.eye_state` | Eye open/closed state in eye-closure mode |
| `verify.result` | One authentication result (success/failure reason/user/duration) |
| `enroll.result` | One enrolment result (direction, user_id, failure reason) |
| `access.granted` | Match succeeded and access is about to be granted |

Example `face_state.data`:

```json
{"state": 0, "state_name": "face ok", "left": 120, "top": 80,
 "right": 340, "bottom": 300, "yaw": 2, "pitch": -1, "roll": 0}
```

### 5.3 Plugin form

The plugin system accepts only `VendorAdapter` subclasses. The X2000 plugin declares:

- `modalities = ["face", "palmprint"]`
- `capabilities = ["detect", "identify", "user_manage"]`
- `permissions = ["serial"]`
- `template_export = False`

On enabling, `PluginManager` calls `check_available()` (actually opening the serial port and querying state and version); if the port is unavailable the plugin stays disabled with a recorded reason. To use it:

```python
adapter = plugin_manager.load_adapter('xitu3d.x2000.facepalm')
print(adapter.identify(timeout=10))
```

`extract()` raises `NotImplementedError` deliberately, to prevent the X2000 from being wired into a "extract template → compare locally" chain.

### 5.4 Relationship to camera face recognition

- The two recognition paths can coexist: the camera path handles continuous video and face boxes, while the X2000 handles hardware-level face/palm confirmation;
- The terminal still uses camera recognition by default; setting `[Terminal] recognize_source` to `x2000` makes the module the only recognition source and stops starting `CameraWorker` / `InferenceWorker`;
- For two-factor, validate subject consistency between the X2000 `user_name` and the camera result, or use `biometrics.fusion` to fuse both results by policy;
- The X2000 `user_id` is a module-internal number; keep a "module user_id ↔ project subject" mapping on the business side rather than using it as a project primary key.

### 5.5 Terminal / kiosk UI (no video frames)

The X2000 captures and compares entirely inside the module, so **the host has no BGR frames**. The terminal therefore gained a recognition-source switch instead of forcing the module into `CameraWorker`:

```ini
[Terminal]
recognize_source = x2000   ; camera (default) | x2000
```

```ini
[X2000]
enabled = true
port = /dev/serial0
verify_mode = 0            ; 0 face; 1 palm vein; 8 face + palm vein
```

After startup the terminal keeps its usual recognition UI, except:

- No USB/CSI camera is opened and there is no fallback to the demo stream;
- The picture area shows module state (offline / online) and distance/position guidance;
- `device.face_state` is turned into prompts such as "step a little closer" or "palm in position";
- `verify.result` becomes a `FaceResult`, reusing the existing access/attendance, event storage, unlock and cooldown;
- A palm vein success records `modality='palmprint'`, a face success records `face`;
- The console can still be entered to change configuration, but the "Camera" page never starts a camera; use `python -m x2000 enroll-face/enroll-palm` for X2000 enrolment, or the module page planned for the console.

Implementation: `sideUI/terminal/x2000_source.py` (QThread recognition source) and `x2000/ui_bridge.py` (pure data/text mapping, testable offline).

UI preview (no video frames, module online, verification passed):

![X2000 terminal idle](screenshots/terminal/21-x2000-stage-idle.png)

![X2000 terminal pass](screenshots/terminal/22-x2000-stage-pass.png)

Note: the terminal never calls `service.capture()` to fetch module snapshots. With no door-viewer USB (UVC) connected there is no video stream, and the UI must not show misleading text such as "video stream disconnected · check the camera".

## 6. Failures and degradation

| Symptom | Handling |
|---|---|
| Serial port cannot open / permission denied | Check the port, the `dialout` group, and whether another process holds it; `doctor` reports the reason |
| Never connects | `auto_reconnect=1` retries at `reconnect_interval`; the UI should show "module offline" |
| Verification timeout | Returns `MR_FAILED4_TIMEOUT`; guide the user to re-align and check `verify_timeout` |
| Liveness or palm vein failure | Returns the corresponding result code; the UI prompts for a pose change or another modality |
| Frame checksum error | Usually level/cable interference; the device layer resynchronises and continues without dropping the connection |
| Unlock linkage failure | `service` emits `device.error`; the business side records it and degrades to recognition only |

## 7. Tests

```bash
pytest tests/test_x2000_device.py -q
```

Tests need no real hardware: a scripted serial stub verifies packing, request/response, NOTE dispatch, timeouts, reconnect after link loss, authentication parsing, hardware linkage and plugin boundaries.
