<div align="center">

<img src="logo.png" alt="Caos BioGuard Logo" width="128" />

# Caos BioGuard

**Multi-Biometric Attendance & Access Control System**

[![Python](https://img.shields.io/badge/python-3.10%2B-blue?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/flask-%23000.svg?style=for-the-badge&logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![PySide6](https://img.shields.io/badge/PySide6-41CD52?style=for-the-badge&logo=qt&logoColor=white)](https://www.qt.io/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue?style=for-the-badge)](LICENSE)

[**简体中文**](README.md) | [**English**](README_en.md)

</div>

## 1. Overview

CaosBioGuard is an attendance and access control system that covers edge terminals, a web admin console, a PWA/mobile client and a WeChat Mini Program. It supports offline local recognition, centralised online management, cloud-edge sync, hardware lock control and containerised deployment, and is designed for factories, campuses, communities, laboratories and office buildings.

Nine biometric modalities are built in:

| Category | Modalities |
|---|---|
| Vision / face-related | Face, iris, retina, gait, palm print, signature |
| Voice | Voiceprint |
| External capture devices | Fingerprint, vein |

The full modality list is: face, voiceprint, fingerprint, iris, palm print, vein, gait, retina, signature. The face pipeline is based on InsightFace and ONNX Runtime; the other modalities have working offline software interfaces, template storage and synthetic-data pipeline verification, but their real accuracy can only be assessed after the corresponding hardware and vendor SDKs are integrated.

## 2. Architecture

```text
┌───────────────────────────────────┐
│ Edge kiosk: PySide6 + ONNX        │
│ Local recognition / liveness /    │
│ hardware control                  │
└─────────────────┬─────────────────┘
                  │ SQLite outbox / HMAC / idempotent sync
┌─────────────────▼─────────────────┐
│ Web service: Flask + Waitress     │
│ People / templates / attendance / │
│ device APIs                       │
└───────┬───────────────────┬───────┘
        │                   │
┌───────▼────────┐  ┌───────▼──────────────────────────┐
│ PWA / mobile   │  │ WeChat Mini Program: admin/user  │
└────────────────┘  └──────────────────────────────────┘
```

Core directories:

| Path | Description |
|---|---|
| `biometrics/` | Nine-modality recognition, fusion, liveness, template storage, sync outbox |
| `sideUI/kiosk/` | PySide6 high-tech kiosk, tab pages, thread pool and data layer |
| `sideUI/terminal/` | Production all-in-one terminal UI (the default UI) |
| `web_admin/` | Flask web backend, multi-modal APIs, mobile APIs |
| `mobile/` | PWA and WeChat Mini Program |
| `hardware/` | Abstraction for door locks, relays, door sensors, exit buttons and alarms |
| `deployment.py` | Offline/online, LAN/public network, `services` composition validation |
| `runtime_lock.py` | Single-instance lock that prevents duplicate startup on one host |
| `packaging/` | PyInstaller packaging configuration |
| `deploy/` | Unified launcher, preflight scripts, Dockerfiles, config templates and deployment notes |

## 3. Deployment Modes

Deployment is decided solely by the services enabled on a host; there is no longer a separate "all-in-one" versus "split" codebase:

```ini
[Deployment]
services = cloud,edge
```

- `cloud`: global backend, primary database, sync receiver, no terminal UI;
- `edge`: terminal UI + local backend + local database, able to run offline on its own;
- `cloud,edge`: one machine acting as both;
- there is always exactly one global cloud, and it can serve multiple edges.

Validate the configuration:

```bash
python deployment.py
```

Full walkthroughs for the four scenarios (cloud only, edge only, same host, mixed multi-edge) are in the
[From-scratch Deployment and Usage Guide](docs/beginner-deployment-and-usage-guide_en.md); file boundaries are covered in
[Deployment Services and File Layout](docs/deployment-modes_en.md), and AI/agent deployment in the
[Agent Deployment and Operations Manual](docs/agent-deployment_en.md).

## 4. Environment Requirements

Minimum and recommended tiers are given per role. See
[Deployment Hardware and Software Requirements](docs/deployment-requirements_en.md) for the complete list (software versions, ports, capacity estimates, sizing by scale).

| Role | Minimum | Recommended |
|---|---|---|
| Edge terminal | 4-core 64-bit CPU / 4 GB RAM / 32 GB disk / 720P UVC camera / 1024×600 screen | 4 cores 8 threads / 8 GB / 128 GB SSD / 1080P camera / 1280×800 touch screen |
| Cloud backend | 2 cores / 4 GB / 40 GB | 4 cores / 8 GB / 100 GB SSD |
| Same-host `cloud,edge` | 4 cores / 8 GB / 64 GB | 8 cores / 16 GB / 256 GB SSD |

ARM64 single-board computers are split into tiers A–E in section 4 of the requirements document: 2 GB is only suitable for demos or thin clients, 4 GB is the standard edge, and 8 GB is recommended for 1080P production. Raspberry Pi 4B/5 and Orange Pi 3B/5 all follow these tiers; other boards must be validated by you. MCUs such as ESP32/STM32 cannot run this system.

Software baseline:

- **OS**: Windows 10 22H2 / 11 x64, Ubuntu 22.04/24.04 LTS, Debian 12, Raspberry Pi OS Bookworm 64-bit;
- **Python**: 3.10+, 3.13 recommended (matches CI, Docker and the current development environment);
- **Database**: SQLite bundled with Python on the edge, MySQL 8.0 in the cloud;
- **Containers**: Docker 24+ with Compose v2; only the cloud container is a production path;
- **Browser**: Chrome / Edge 100+; public access requires HTTPS and a domain name;
- **Hardware platforms**: x86_64 PCs/servers, Raspberry Pi 4B/5, Orange Pi 3B/5 and other ARM64 boards (64-bit OS required; non-Raspberry Pi boards must be validated by you); MCUs such as ESP32/STM32 cannot run this system and can only serve as serial peripherals;
- **Other**: system time must be NTP-synchronised; Linux needs the Qt/xcb runtime libraries and Simplified Chinese fonts.

> 2 cores / 2 GB can only run the demo animation, simulated relays and a light admin page — it is not recommended for real face-recognition production.
> No discrete GPU is required; face inference runs on CPU by default. GPU is a non-default configuration that you must validate yourself.

## 5. Hardware Integration

`hardware/` provides:

- Simulated relay: for integration work when no hardware is available;
- Serial relay: sends hex unlock/lock commands from configuration;
- Wiegand26 encoding: adapter for external card readers;
- Health status for door sensors, exit buttons, alarms and external readers;
- Automatic unlock after the kiosk passes recognition.

Example:

```ini
[Hardware]
enabled=true
mode=simulator
serial_port=COM3
baudrate=9600
open_command=A0 01 01 A2
close_command=A0 01 00 A1
unlock_duration=3
```

See [Hardware Design Notes](docs/hardware-design_en.md).

## 6. Quick Start

First confirm the machine meets the minimum requirements in section 4, then install dependencies for its role.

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

The default configuration is `services=cloud,edge` (one host acting as both cloud and edge). For a cloud backend only, set `services=cloud` in `config.ini`; for an access-control edge only, set `services=edge`, then restart.

Production deployments must replace the default token, HMAC secret and admin PIN, and must enable HTTPS in public-network mode.

### 6.1 Migration and Backup

Migration code lives in `deploy/migrate/` and writes packages to `migrations/` by default:

```bash
python -m deploy.migrate backup
python -m deploy.migrate push user@host --apply --target-dir /home/user/CaosBioGuard
```

`push` builds the package first and then transfers it; if SSH/SCP is unavailable, the local migration package is still kept. The migration scope is `config.ini`, `dd/`, `sideUI/dd/`, `sideUI/face_images/` and `web_admin/uploads/`; source code and `.venv/` are excluded. See [deploy/migrate/README.md](deploy/migrate/README_en.md).

## 7. Packaging and Docker

Edge executable:

```powershell
.\packaging\build_windows.ps1 -Clean
```

Inno Setup installer:

```powershell
.\packaging\build_installer.ps1
```

Container deployment:

```bash
cp .env.example .env
# Fill in secrets, the MySQL password and CAOS_CLOUD_ID
docker compose up -d --build web
```

First login password:

```bash
docker compose logs web | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

The cloud container is the main path; the edge container needs a camera, X11/Wayland and a serial port, so native deployment is preferred in production. See [docs/docker-cicd_en.md](docs/docker-cicd_en.md).

Related files:

- `packaging/edge_kiosk.spec`
- `packaging/windows_installer.iss`
- `deploy/Dockerfile.web`
- `deploy/Dockerfile.edge`
- `docker-compose.yml`
- `.github/workflows/ci.yml`
- `.github/workflows/deploy.yml`

## 8. Documentation

- [Deployment Hardware and Software Requirements (minimum / recommended)](docs/deployment-requirements_en.md)
- [Environment Setup and Configuration](docs/environment-setup_en.md)
- [Run Flow and Mode Switching](docs/run-modes_en.md)
- [Application Guide](docs/application-guide_en.md)
- [Deployment Modes](docs/deployment-modes_en.md)
- [Terminal UI](docs/terminal-ui_en.md)
- [Terminal Selection Guide](docs/terminal-ui-selection_en.md)
- [Terminal Deployment Guide](docs/terminal-deployment_en.md)
- [Hardware Design](docs/hardware-design_en.md)
- [Model and Vendor SDK Backends](docs/vendor-sdk-backends_en.md)
- [Cloud-Edge Sync Protocol](docs/cloud-edge-sync_en.md)
- [Multi-Biometric API](docs/biometrics-api_en.md)
- [Web Server Docs](web_admin/README_en.md)
- [Edge Legacy Docs](sideUI/README_en.md)

## 9. Current Limitations

- Synthetic-data verification for non-face modalities only proves the software pipeline runs; it does not represent real hardware accuracy.
- Fingerprint, iris, palm print, vein and retina require real capture devices and vendor SDKs.
- Heuristic liveness cannot replace a dedicated PAD model, binocular or 3D anti-spoofing hardware.
- The simulated relay does not produce a real unlock action; acceptance on real hardware is mandatory before production.
- Publishing the Mini Program requires an AppID, an HTTPS domain and legal server-domain configuration.
- High-voltage wiring, fire-alarm interlocking and on-site installation must be carried out by qualified personnel.
