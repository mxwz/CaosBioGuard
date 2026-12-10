<div align="center">

<img src="logo.png" alt="Caos BioGuard" width="120" />

# Caos BioGuard

**Multi-Biometric Access Control & Attendance**

9 biometric modalities · Offline edge recognition · Cloud-edge sync · Web / mobile / agent management

[![Python](https://img.shields.io/badge/python-3.10%2B-blue?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/flask-%23000.svg?style=for-the-badge&logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![PySide6](https://img.shields.io/badge/PySide6-41CD52?style=for-the-badge&logo=qt&logoColor=white)](https://www.qt.io/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue?style=for-the-badge)](LICENSE)

[**简体中文**](README.md) | [**English**](README_en.md)

</div>

## Screens

**Admin console**: template gallery, today's attendance, access events, and terminal status at a glance.

<img src="docs/screenshots/readme/web-dashboard.png" alt="Admin dashboard" width="100%" />

**Device management**: edge enrollment approval, white / black / silent lists, per-terminal online status and settings.

<img src="docs/screenshots/readme/web-devices.png" alt="Device management" width="100%" />

**Edge terminal**: standby and access result on one screen; attendance reuses the same layout, and the UI scales from landscape displays to 7-inch portrait panels.

<p>
<img src="docs/screenshots/terminal/02-stage-pure-idle.png" alt="Terminal standby" width="49%" />
<img src="docs/screenshots/terminal/01-stage-hidden-pass.png" alt="Access granted" width="49%" />
</p>

**Nine modalities**: engine availability for every modality, with per-device capture hardware configuration.

<img src="docs/screenshots/readme/web-modality.png" alt="Modality availability" width="100%" />

**Record search**: attendance, access, operation, and system logs in one place, filtered by person, time, or device.

<img src="docs/screenshots/readme/web-records.png" alt="Record search" width="100%" />

> Screenshots use demo data. People, devices, and records are examples, and device identifiers are redacted.

## What it is

Caos BioGuard brings access control and attendance into one system. The edge handles capture, recognition, liveness, and door control; the backend manages people, biometric templates, records, devices, and permissions. When the network is down the edge keeps recognizing and unlocking, then backfills events once connectivity returns. Multiple edge terminals can report to a single cloud.

Face recognition runs local inference and does not depend on a cloud service. The other modalities ship with working interfaces, template storage, and sync paths; production accuracy requires the matching capture hardware and vendor SDK.

## Capabilities

A pass is organized as five steps: capture, recognition, decision, action, and audit. The edge captures the image or feature, checks quality and liveness, then applies the device's lists, time windows, and multi-factor policy to decide whether to unlock. The result is written to the local database and synced to the cloud when connectivity is available. Attendance reuses the same recognition result and is decided on the edge against shifts and check-in rules, so a backend outage does not block clock-in.

| Capability | Description |
|---|---|
| Recognition | Nine modalities used alone or combined, with quality adaptation, multi-frame aggregation, and fusion |
| Access | White / black / group / time-window / multi-factor rules, door unlock on match, event logging |
| Attendance | Check-in and check-out, late/early rules, worked hours, shifts, decided offline on the edge |
| Management | Web console for people, templates, records, devices, lists, permissions, and system settings |
| Cloud-edge | Many terminals to one cloud, event outbox backfill, bidirectional template sync |
| Clients | Mobile PWA, WeChat mini program, APK, and an AI agent over MCP |

## Nine modalities

All nine modalities share one template store, quality assessment, and comparison interface; they differ in capture method, feature extractor, and suitable scene. Face is the default path. Voiceprint, fingerprint, iris, palmprint, vein, gait, retina, and signature can be enabled per terminal, or combined into a multi-factor policy such as face plus fingerprint or face plus voiceprint. More modalities mean stricter capture conditions and on-site calibration; real accuracy should be confirmed on the target hardware.

| Modality | Features / engine | Typical use |
|---|---|---|
| Face `face` | InsightFace 512-d embedding, quality adaptation + multi-frame aggregation | Primary access and attendance |
| Voiceprint `voiceprint` | MFCC statistics pooling, optional ECAPA-TDNN embeddings | Intercom and phone re-verification |
| Fingerprint `fingerprint` | Orientation-field enhancement + minutiae matching, 500 dpi | Fingerprint reader access |
| Iris `iris` | Daugman localization + Log-Gabor phase coding, rotation tolerant | High-security areas |
| Palmprint `palmprint` | Gabor competitive coding, ±4 px shift tolerant | Contactless palmprint / palm vein |
| Vein `vein` | Frangi vessel enhancement + multi-view texture | Finger and palm vein under NIR |
| Gait `gait` | GEI + HOG gait features | Long-range, non-cooperative passage |
| Retina `retina` | Vessel segmentation + density / orientation / bifurcation / box-counting | Highest security tier |
| Signature `signature` | Static handwriting + dynamic process (speed / pressure / DTW) | Signature pads and paper scans |

> Face runs on InsightFace + ONNX Runtime locally. The other modalities have working offline interfaces, template storage, and synthetic-data pipelines; real-world accuracy must be evaluated after connecting the matching hardware and vendor SDK.

## Architecture

The runtime has four layers: edge, service, clients, and hardware. The edge is a PySide6 kiosk process with a local SQLite database and recognition engines; it keeps recognizing, unlocking, and recording attendance when the network is down. The service layer runs Flask + Waitress; the cloud aggregates multiple edge terminals in MySQL, while a single-machine deployment can stay on SQLite. Sync uses an event outbox: the edge writes each event locally first and backfills in order, so a flaky network does not silently drop records.

<img src="docs/architecture-diagram_en.svg" alt="System architecture" width="100%" />

| Layer | Main components | Responsibility |
|---|---|---|
| Edge | PySide6 kiosk, ONNX Runtime, SQLite | Capture, recognition, liveness, door control, offline attendance |
| Service | Flask + Waitress, SQLite / MySQL | Templates and records, device approval, lists, cloud-edge sync |
| Clients | PWA, WeChat mini program, APK, Agent (MCP) | Record lookup, biometric capture, remote management |
| Hardware | Serial relay, Wiegand26, door sensor, exit button | Unlock actions and door-state feedback |

## Deployment

Deployment is defined by the services enabled on the machine, in one config block:

```ini
[Deployment]
services = cloud,edge
```

The three values map to three common layouts: `cloud` only puts the backend on a server or cloud host and runs edge terminals elsewhere; `edge` only runs a standalone terminal, which is convenient for a pilot; `cloud,edge` makes one machine play both roles, suitable for a demo or a small site. In every layout there is exactly one cloud, and it can serve multiple edge terminals.

| Value | Role |
|---|---|
| `cloud` | Cloud backend: primary database, record aggregation, sync intake, multi-terminal management, no terminal UI |
| `edge` | Edge: terminal UI + local database + local backend, offline access and attendance |
| `cloud,edge` | Single machine acting as both cloud and edge |

There is always exactly one cloud, and it can serve many edge terminals. Run `python deployment.py` to validate the configuration. See the [deployment guide](docs/beginner-deployment-and-usage-guide_en.md) for full steps and [deployment modes](docs/deployment-modes_en.md) for file and port boundaries.

## Quick start

Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python deploy\install.py --install-deps
python deploy\start.py --check
python deploy\start.py
```

Linux / Raspberry Pi:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python deploy/install.py --install-deps
python deploy/start.py --check
python deploy/start.py
```

The first start creates `cloud.ini` and `edge.ini`; the default is `services=cloud,edge`. `install.py` installs the project dependencies, `start.py --check` validates configuration and ports, and `start.py` starts the services; startup reads both local config files and uses `services` to decide which role to run. Replace the default tokens, HMAC secret, and admin PIN before production, and enable HTTPS for public access.

**Containers and packaging**: start the cloud with `docker compose up -d --build web`; build the Windows edge executable with `packaging/build_windows.ps1` and the installer with `packaging/build_installer.ps1`. See [Docker and CI](docs/docker-cicd_en.md).

## Hardware

`hardware/` provides simulator and serial relays, Wiegand26 encoding, door sensors, exit buttons, and alarm abstractions. The simulator lets you integrate without hardware; a successful match triggers the unlock command. Wiring and configuration are covered in the [hardware design](docs/hardware-design_en.md).

## Documentation

| Topic | Entry points |
|---|---|
| Deployment and usage | [Deployment guide](docs/beginner-deployment-and-usage-guide_en.md) · [Environment setup](docs/environment-setup_en.md) · [Run modes](docs/run-modes_en.md) · [Application guide](docs/application-guide_en.md) |
| Edge terminal | [Terminal UI](docs/terminal-ui_en.md) · [Terminal selection](docs/terminal-ui-selection_en.md) · [Terminal deployment](docs/terminal-deployment_en.md) · [Hardware design](docs/hardware-design_en.md) |
| Cloud and service | [Cloud-edge sync](docs/cloud-edge-sync_en.md) · [Deployment modes](docs/deployment-modes_en.md) · [Web service](web_admin/README.md) |
| Development | [Architecture](docs/architecture_en.md) · [Biometrics API](docs/biometrics-api_en.md) · [Agent deployment](docs/agent-deployment_en.md) · [Plugin SDK](docs/plugin-sdk_en.md) |

## Boundaries

- Synthetic-data validation for non-face modalities proves the software path, not real hardware accuracy; fingerprints, iris, palmprint, vein, and retina need real capture devices and vendor SDKs.
- Heuristic liveness is not a substitute for a dedicated PAD model, stereo cameras, or 3D anti-spoofing hardware.
- The simulator relay does not physically unlock a door; a real-device acceptance test is required before production.
- A production mini program needs an AppID, an HTTPS domain, and allow-listed server domains. Mains wiring, fire-alarm integration, and on-site installation must be handled by qualified personnel.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE), and read the [disclaimer](DISCLAIMER_en.md) before use.
