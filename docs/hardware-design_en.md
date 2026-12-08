# Hardware Design Notes

[**简体中文**](hardware-design.md) | [**English**](hardware-design_en.md)

## 1. Overall structure

```text
┌──────────────────────────────────────────────────────────────┐
│                    Edge host                                 │
│  PySide6 kiosk + biometrics + local DB + sync outbox         │
└───────────┬───────────────┬────────────────┬─────────────────┘
            │ USB/CSI       │ USB/UART       │ TCP/HTTPS
            ▼               ▼                ▼
      Face camera      Multi-modal         Central service / mobile
      Microphone       capture units       Web/PWA/Mini Program
            │
            │ Isolated I/O / relay board
            ▼
┌──────────────┬──────────────┬──────────────┬─────────────────┐
│ Lock/barrier │ Door sensor  │ Exit button  │ Sound-light alarm│
└──────────────┴──────────────┴──────────────┴─────────────────┘
            ▲
            │ External reader: Wiegand26 / RS485 / vendor SDK
```

The software entry point is `hardware/`:

| Module | Responsibility |
|---|---|
| `hardware/types.py` | Device status and hardware event data structures |
| `hardware/controllers.py` | Relay abstraction, simulator, serial relay, Wiegand encoding |
| `hardware/manager.py` | Unified management of locks, door sensors, exit buttons, alarms and external readers |
| `sideUI/kiosk/app.py` | Calls hardware unlock after face or multi-modal recognition passes |

## 2. Typical device list

| Category | Recommendation | Notes |
|---|---|---|
| Edge host | x86 mini PC, RK3588, Jetson Orin Nano, etc. | Keep at least 2 CPU cores, 4 GB RAM and 8 GB local storage |
| Face camera | 1080P, wide dynamic range, low light | For access control prefer IR fill light or a binocular structured-light module |
| Microphone | Omnidirectional/directional | For voiceprint; noisy sites need noise reduction and echo handling |
| Fingerprint module | USB/UART fingerprint reader | Real accuracy must be evaluated with the vendor SDK and real personnel data |
| Iris/retina | Dedicated infrared capture unit | The software currently only provides the interface and offline pipeline; this is not real-device acceptance |
| Palm print/vein | Palm-vein/palm-print module | Usually needs a vendor SDK, licensing and a fixed mounting distance |
| Electric lock | Magnetic lock, electric bolt, electric strike | Choose fail-safe or fail-secure unlock according to fire-code requirements |
| Relay | Serial/USB relay with optocoupler isolation | Never wire the lock directly to host GPIO |
| Door sensor | Normally-open/normally-closed dry contact | Used to confirm the door is actually closed |
| Exit button | Dry-contact button | Lets staff leave and triggers unlock |
| Alarm | Sound-light alarm | Triggered by strangers, forced entry or a door left open too long |
| Power supply | Dedicated 12V/24V supply | Design host and lock-control power separately; handle common ground per site standards |

## 3. Configuration example

```ini
[Hardware]
enabled=true
mode=simulator
serial_port=COM3
baudrate=9600
open_command=A0 01 01 A2
close_command=A0 01 00 A1
unlock_duration=3
alarm_duration=30
reader_protocol=wiegand26
lock_name=door-lock
```

- `mode=simulator`: in-memory simulator when no hardware exists, good for development, testing and demos.
- `mode=serial`: sends configured bytes to the relay over `pyserial`, not tied to a specific vendor.
- Commands accept the three common forms `A0 01 02`, `A00102` and `0xA0,0x01`.
- After a successful recognition the kiosk calls `HardwareManager.unlock()` subject to the cooldown, so consecutive frames do not retrigger it.

## 4. Serial relay integration

Relay protocols differ between vendors. When integrating, confirm:

1. The serial port and baud rate, e.g. `COM3`, `/dev/ttyUSB0`, `9600`;
2. The hex commands that open and close the relay;
3. Whether the relay expects a high-level or low-level pulse;
4. Whether the pulse width is maintained by the relay board itself;
5. Whether the board has optocoupler isolation and surge protection.

The current `SerialRelay` only opens the port and sends bytes; it does not assume a checksum, channel number or vendor-private protocol. When swapping in a real board, verify commands in a test environment with an oscilloscope or the relay indicator LEDs first.

## 5. Wiegand and external readers

`WiegandEncoder` provides 26-bit Wiegand encoding:

- 1 even parity bit;
- 8-bit facility code;
- 16-bit card number;
- 1 odd parity bit.

The encoder only produces data bits and pulse intervals; driving D0/D1 GPIO depends on the edge platform, via `libgpiod`, a vendor SDK or a standalone Wiegand converter. When an external reader reports a card number, it must be checked again against local/central permissions — a card number alone must never unlock a door.

## 6. Safety and wiring requirements

- Locks, alarms and hosts must use power supplies and protective components certified for the site.
- Use optocoupler isolation between relay and controller; inductive loads need flyback protection.
- Route high-voltage, low-voltage and lock-control cables in separate conduits so cameras and capture units are not disturbed.
- Fire escape routes must satisfy local fire codes; software must never block emergency evacuation.
- On public networks, hardware control interfaces are never exposed directly and may only be called by the local edge service.
- Every unlock, rejection, alarm, exit-button press and door-sensor state change must be written to the event store.
- Default admin tokens, default HMAC secrets and empty serial commands must not be used in production.

## 7. Health checks and fault handling

`HardwareManager.health()` reports the status of locks, door sensors, exit buttons, alarms and external readers. Recommended handling:

| Event | Recommended action |
|---|---|
| Recognition passed | Relay pulse unlocks, auto re-lock when the duration expires |
| Exit button pressed | Trigger unlock locally and record the event |
| Door left open too long | Prompt and trigger the sound-light alarm |
| Relay serial port unavailable | Degrade to read-only recognition and record a hardware error |
| External reader fault | Keep face/other modalities; never allow anonymous unlock |
| Tamper/forced entry | Trigger the alarm and upload a high-priority event |

## 8. Current boundaries

The repository already provides the hardware abstraction, simulator, generic serial output, kiosk unlock call and health data structures, but no specific vendor board has been accepted on real hardware yet. Before a real deployment you need to add:

- Device models, wiring diagrams, serial protocols and relay commands;
- Real personnel samples and FAR/FRR/EER metrics;
- Long-duration stress tests, power-loss recovery tests and fire-linkage tests;
- On-site lightning protection, surge protection, backup power and installation/maintenance standards.
