<div align="center">

<img src="logo.png" alt="Caos BioGuard" width="112" />

# Caos BioGuard

**Multi-biometric access control and attendance for on-site deployments**

9 biometric modalities · Offline edge operation · Cloud-edge sync · Web / mobile / agent management

[![CI](https://github.com/mxwz/CaosBioGuard/actions/workflows/ci.yml/badge.svg)](https://github.com/mxwz/CaosBioGuard/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/Flask-3.x-000000?logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![PySide6](https://img.shields.io/badge/PySide6-6.6%2B-41CD52?logo=qt&logoColor=white)](https://doc.qt.io/qtforpython/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

[**简体中文**](README.md) · [**English**](README_en.md) · [**Gitee mirror (China)**](https://gitee.com/hundunait/CaosBioGuard) · [Beginner deployment guide](docs/beginner-deployment-and-usage-guide_en.md) · [Agent deployment manual](docs/agent-deployment_en.md) · [Architecture](docs/architecture_en.md)

</div>

---

Caos BioGuard is an access control and attendance platform for sites such as campuses, construction sites, server rooms, and laboratories. It combines biometric capture, quality assessment, liveness detection, 1:N matching, door control, attendance rules, device management, and cloud-edge synchronization in one codebase. The edge handles real-time recognition and unlocking; the cloud maintains the global people and template view, device enrollment, record aggregation, permissions, and audit. When the network is unavailable, the edge keeps operating locally and backfills events through an outbox once connectivity returns.

The project uses a **single codebase with role-based runtime configuration**. The same source can run as cloud only, edge only, or both on one machine; the role is selected by `[Deployment] services` rather than maintained as separate branches. Face recognition runs locally with InsightFace + ONNX Runtime and does not depend on a public cloud. The other eight modalities already have engine interfaces, template storage, and sync paths; production accuracy still requires the matching capture hardware and vendor SDK, followed by on-site acceptance.

> **Project scope**: an engineering and self-hosted deployment project released under Apache License 2.0. The default configuration targets controlled networks and does not claim enterprise-grade hardening. Before using it in a real business, complete a security review, a privacy impact assessment, and on-site acceptance. See the [disclaimer](DISCLAIMER_en.md).
>
> **Deployment path**: **Source deployment is the recommended and only supported path.** Docker / Compose is not kept in sync with the codebase and has not been verified in an environment; it is **not recommended for deployment**.
>
> **China mirror and Git LFS warning**: you can pull source code from the Gitee mirror at [gitee.com/hundunait/CaosBioGuard](https://gitee.com/hundunait/CaosBioGuard). However, **Gitee free repositories do not support Git LFS downloads**: cloning directly from Gitee leaves the 6 ONNX models as ~131-byte pointer text files (verified error: `LFS only supported repository in paid or trial enterprise`). After cloning from Gitee you must fetch the models from GitHub LFS or copy `models/` from an already-deployed machine — see "Get the code" below.

## Highlights

- **Edge autonomy**: recognition, door control, and attendance run locally. An outage does not stop operations; events queue in the outbox and backfill when connectivity returns.
- **Nine modalities, one template store**: face is the current production path; the other modalities share the quality gate, feature storage, fusion policies, and sync channel, so they can be enabled site by site.
- **Cloud-edge consistency**: the cloud owns the global view and cross-device coordination while the edge keeps local decisions. Same-field conflicts go to an audit table instead of overwriting live data.
- **Multi-client management**: web console, PWA, WeChat mini program, Android APK, and MCP agents share the same service APIs.
- **Modern web console**: an Amber Guard visual system drawn from the brand logo (orange cat + shield), with "Amber · Day / Ink Night" themes; amber and deep pine brand colors on an oat-paper canvas with fine grid lines and shield watermarks, a collapsible grouped sidebar (Overview / Biometrics / Operations / Intelligence / System), and a unified header and status bar; whitespace, hairline dividers, and tabular figures keep the console readable for long shifts. The login page uses a deep-teal stage with a paper-feel sign-in card and low-key GitHub and Gitee mirror links in the footer.
- **Multimodal login and factor policies**: the web console supports **admin password** (account field "管理员账号 / 姓名" defaulting to `admin`; both built-in `admin` and role admins can sign in with password), face, voice-number-challenge (`voice_challenge`), and signature login. Voice authentication **only allows reading a random numeric challenge (`voice_challenge`)**: free-reading voiceprint templates (`voiceprint`) may be enrolled, but are **forbidden as a login or access-control factor**. NFC can only be an auxiliary possession factor in an `all` policy (never standalone or inside `any`). Signature login needs neither a digitizer nor a touchscreen and works in a rice-grid (米字格) box with separate channels for mouse, trackpad, touch, and stylus.
- **Built-in AI assistant**: the console includes a chat interface wired to system tools, skills, MCP, and web search; it can inspect data and, after confirmation, change configuration, faces, or sync settings. Model providers, external services, web search, and Dify instances are configured by the deployer under the dedicated Model Services menu; no keys ship with the repository. It supports session search and context management, stop / interrupt, and resuming from an interrupted message, with a carousel thumb navigation rail for long conversations.
- **Agent Hub (multi-agent)**: the main agent can split a task into subtasks and aggregate results, while general sub-agents support multi-turn reasoning and consecutive tool calls. Turn counts, call limits, timeouts, context budgets, split limits, concurrency, and conversation length are defined and persisted by administrators under runtime settings. Heartbeats are written during tool execution, and agents can wait with `wait_for` and inspect progress with `tool_logs`. Runs are asynchronous and can be stopped / interrupted at any time. Inspection, log analysis, device, face library, configuration, and operations sub-agents have dedicated roles; inspection reports can be scheduled and pushed, logs can be analyzed in one click, and every run is recorded.
- **Inspection reports**: daily summaries across device online status, access anomalies, attendance, and runtime logs, grouped by severity and category (such as unregistered visitors at access points, late attendance, or offline devices) with conclusions, reasons, and suggested actions. Supports scheduled push and a structured historical report view.
- **Run statistics**: the top-level Statistics section provides read-only Token usage and tool-call pages grouped by day / provider / model / tool, retaining latency, status, heartbeat, and events per call in a separate `telemetry.db`.

## Contents

- [Highlights](#highlights)
- [Screens](#screens)
- [Capabilities](#capabilities)
- [Biometric modalities](#biometric-modalities)
- [Architecture](#architecture)
- [Deployment topologies](#deployment-topologies)
- [Quick start (source deployment recommended)](#quick-start-source-deployment-recommended)
- [Configuration](#configuration)
- [Project layout](#project-layout)
- [Hardware and terminal](#hardware-and-terminal)
- [APIs and integrations](#apis-and-integrations)
- [Security and compliance](#security-and-compliance)
- [Production checklist](#production-checklist)
- [Documentation](#documentation)
- [Contributing](#contributing)
- [License](#license)
- [Acknowledgements](#acknowledgements)

## Screens

The web console uses the Amber Guard brand system by default ("Amber · Day", switchable to "Ink Night"): derived from the logo's orange cat and shield, amber is the accent, deep pine is the security base, and oat paper carries the field ledger, layered with a fine grid canvas, shield watermarks, tiered surfaces, and tabular figures. It keeps strong brand recognition without high-saturation gradients, glass blur, or glowing borders, so long sessions stay readable. The grouped sidebar covers Overview (dashboard), Biometrics (multimodal management: feature management / feature comparison / model availability), Operations (record search, device management, data statistics), Intelligence (run logs, AI assistant, model services, Agent Hub, inspection reports, statistics), and System (general settings, enums, business templates, database, R2 object storage, security, notifications, and about). The login page offers password and multimodal authentication with GitHub and Gitee mirror links in the footer.

The screenshots below use demo data; people, devices, records, and chat messages are examples, and machine codes, UIDs, and key fingerprints are redacted.

| Login | Dashboard |
| :---: | :---: |
| <img src="docs/screenshots/readme/web-login.png" alt="Multimodal login page" width="100%" /> | <img src="docs/screenshots/readme/web-dashboard.png" alt="Admin dashboard" width="100%" /> |

| Record search | Device management |
| :---: | :---: |
| <img src="docs/screenshots/readme/web-records.png" alt="Record search" width="100%" /> | <img src="docs/screenshots/readme/web-devices.png" alt="Device management" width="100%" /> |

| Biometrics · Model availability | AI assistant |
| :---: | :---: |
| <img src="docs/screenshots/readme/web-modality.png" alt="Modality availability" width="100%" /> | <img src="docs/screenshots/readme/web-ai-assistant.png" alt="AI assistant" width="100%" /> |

| Agent Hub | Inspection reports |
| :---: | :---: |
| <img src="docs/screenshots/readme/web-agents.png" alt="Agent Hub" width="100%" /> | <img src="docs/screenshots/readme/web-agent-reports.png" alt="Inspection reports" width="100%" /> |

| Terminal standby (landscape) | Attendance check-in (landscape) |
| :---: | :---: |
| <img src="docs/screenshots/terminal/02-stage-pure-idle.png" alt="Terminal standby" width="100%" /> | <img src="docs/screenshots/terminal/10-attendance-stage-checkin.png" alt="Attendance check-in" width="100%" /> |

<p align="center">
  <img src="docs/screenshots/terminal/03-portrait-hidden-pass.png" alt="Access granted on a portrait terminal" width="42%" />
</p>

The terminal UI is built with PySide6 and adapts to both landscape displays and portrait panels: landscape for gatehouses, reception desks, and desktop terminals; portrait for narrow lanes, 7-inch access terminals, and floor-standing turnstiles. It follows a standby → recognition → result → reset flow, with explicit states for granted, denied, liveness failure, and unregistered users. Attendance check-in and check-out reuse the same recognition pipeline as access control.

## Capabilities

| Capability | Description |
|---|---|
| Multi-modal recognition | Nine modalities, alone or combined; shared quality gate, multi-frame aggregation, score fusion, and engine fault tolerance; weighted, any-pass, and all-pass policies |
| Access control | White / black / group / time-window / multi-factor rules; relay unlock or Wiegand26 controller output on match; event and rejection reasons recorded |
| Attendance | Check-in, check-out, late/early rules, worked hours, and shifts; decided on the edge, so a backend outage does not block clock-in |
| Devices and edge | Enrollment approval, white / black / silent lists, device aliases, per-device modality configuration, remote settings, and online status |
| Cloud-edge sync | Transactional outbox, HMAC-SHA256 V2 signatures (nonce replay protection, V1 rejected by default) with approved-device Ed25519 headers, idempotency keys, exponential backoff, dead-letter replay, and a separate encrypted template channel |
| AI assistant and model services | Built-in chat wired to system tools, skills, MCP, and web search; session and context management, stop / resume; Model Services centralizes providers, external services, web search, Dify, and the capability list |
| Agent Hub and inspection reports | Main-agent dispatch and multi-turn tool loops for sub-agents with persisted runtime settings and asynchronous stop / interrupt; inspection reports rendered by severity and category (access, attendance, devices, logs) with scheduled push |
| Run statistics | Read-only Token usage and tool-call pages grouped by day / provider / model / tool, retaining latency, status, heartbeat, and events per call |
| Management and audit | Web console for people, features, records, devices, lists, roles, and settings; unified search across attendance, access, operation, and system logs |
| Clients | Mobile PWA, WeChat mini program, Capacitor Android APK, and AI agents over MCP |
| Extensibility | Plugin registry for notification channels, face storage backends, and agent tools; vendor SDKs normalized through adapters |

A pass is organized into five stages: capture, recognition, decision, action, and audit. The edge owns capture and local decisions; the cloud owns the global view and cross-device coordination. Both sides can write; non-conflicting fields merge automatically, and same-field conflicts go to `conflict_audit` for administrator review.

## Biometric modalities

All nine modalities share one template store, quality assessment, comparison interface, and sync path. Face is the default path; the others can be enabled per terminal or combined into a multi-factor policy such as face + fingerprint or face + voice-challenge. **Policy invariants** (enforced server-side, frontend bypasses rejected): voice authentication requires `voice_challenge` (numeric challenge), never standalone `voiceprint`; NFC cannot be a standalone factor or appear in an `any` rule and must be combined in `all`; edge voice enrollment/verification must use live microphone capture and **cannot import WAV files** (WAV import is allowed only on Web cloud enrollment).

| Modality | Features / engine | Capture input | Typical use | Status |
|---|---|---|---|---|
| Face `face` | InsightFace 512-d embedding, quality adaptation + multi-frame aggregation | UVC camera | Primary access and attendance | Production path |
| Voice template `voiceprint` (template store only) | MFCC statistics pooling, optional ECAPA-TDNN embeddings | Microphone capture (Web enrollment may import WAV) | Speaker templates for numeric challenge `voice_challenge` | Template store only; not a standalone auth factor |
| Fingerprint `fingerprint` | Orientation-field enhancement + minutiae matching, 500 dpi | Fingerprint reader image | Fingerprint access | Software path ready |
| Iris `iris` | Daugman localization + Log-Gabor phase coding, rotation tolerant | NIR iris image | High-security areas | Software path ready |
| Palmprint `palmprint` | Gabor competitive coding, ±4 px shift tolerant | Palmprint / palm-vein image | Contactless palm access | Software path ready |
| Vein `vein` | Frangi vessel enhancement + multi-view texture | NIR finger / palm vein | Finger-vein and palm-vein access | Software path ready |
| Gait `gait` | GEI + HOG gait features | Gait video | Long-range, non-cooperative passage | Software path ready |
| Retina `retina` | Vessel segmentation + density / orientation / bifurcation / box-counting | Fundus image | Highest security tier | Software path ready |
| Signature `signature` | Rice-grid handwriting: ink static features + resampled trajectory dynamics (shape / stroke order / rhythm / optional pressure) + per-channel exemplar bank | Mouse / touchscreen / trackpad / stylus (digitizer optional) / scanned image | Login verification, sign-off, approval trails, and personal style check | Software path ready |

> “Software path ready” means the engine interface, template storage, quality assessment, and sync path are implemented. Synthetic-data validation proves the software path, not real hardware accuracy. Fingerprint, iris, palmprint, vein, and retina require real capture devices and vendor SDKs, followed by on-site calibration and acceptance.

## Architecture

<img src="docs/architecture-diagram_en.svg" alt="Caos BioGuard architecture" width="100%" />

The system is organized into four layers. Every client ultimately calls the same biometric service layer, so the kiosk, web console, and mobile clients do not reimplement quality gates or matching logic.

| Layer | Main components | Responsibility |
|---|---|---|
| Edge | PySide6 terminal, ONNX Runtime, SQLite, local outbox | Capture, quality assessment, liveness, recognition, door control, offline attendance |
| Service | Flask + Waitress, SQLite / MySQL, sync receiver | Templates and records, device approval, lists, permissions, cloud-edge sync, mobile API |
| Clients | Web console, PWA, WeChat mini program, APK, Agent (MCP) | Queries, enrollment, remote management, automation |
| Hardware | Serial relay, Wiegand26, door sensor, exit button, alarm | Unlock actions, door-state feedback, alerts |

A typical face access flow:

1. The edge camera captures a frame; face detection and quality assessment run locally. Low-quality frames are rejected before matching.
2. Liveness detection and feature extraction produce a 512-d embedding on the edge.
3. The biometric service performs 1:N matching against the local template store and applies the threshold and fusion policy.
4. On success, the business record and `sync_outbox` entry are committed in one local transaction, so an unlock cannot happen without a record.
5. The edge calls the hardware abstraction to unlock; a background thread pushes events to the cloud when connectivity is available.
6. The cloud verifies the signature, deduplicates by idempotency key, and stores the event. Conflicting fields go to the audit table instead of overwriting local data.

Key cloud-edge mechanisms:

- **Outbox**: the business write and event enqueue share one SQLite transaction; offline mode accumulates events without blocking the UI.
- **Integrity (V2, default since v0.10.38-dev)**: requests carry `X-Caos-Device` (or `X-Device-Id`), timestamp and version `2` headers (`X-Caos-*` or `X-Sync-*` styles), a one-time `Nonce`, and an HMAC-SHA256 `Signature` over a canonical 5-line material (`CAOS-SYNC-V2`, method, normalized path+sorted query, timestamp, body sha256). The timestamp window is ±300 seconds, nonces are atomically claimed in SQLite to prevent replay, V1 body-only signatures are rejected unless `allow_legacy` is explicitly enabled for migration, and command pull/ack additionally require approved Ed25519 device signatures. See [Cloud-Edge Sync Protocol](docs/cloud-edge-sync_en.md).
- **Idempotency**: each event has an `idempotency_key` with a unique index in the cloud, so retries do not duplicate attendance.
- **Backoff and dead letters**: exponential backoff with jitter; events beyond the retry limit are marked `dead` and kept for manual replay.
- **Template boundary**: event payloads do not contain raw biometric templates; template sync uses a separate Fernet + device-public-key channel.

## Deployment topologies

Deployment is defined by the services enabled on the machine, in one config block:

```ini
[Deployment]
services = cloud,edge
```

| Topology | `services` | What runs | Typical use |
|---|---|---|---|
| Cloud only | `cloud` | Flask + Waitress, global database, sync receiver, mobile API; no terminal UI | Server or cloud host receiving multiple edges |
| Edge only | `edge` | PySide6 terminal + local backend + local SQLite | Single-door access, temporary sites, offline sites |
| All-in-one | `cloud,edge` | Both roles on one machine, cloud calls over loopback | Single-box appliance, PoC, small site |
| Hybrid | Main machine `cloud,edge`; additional `edge` nodes | One cloud + multiple autonomous edges | Campus, multiple entrances, multiple buildings |

There is always exactly one cloud, and it can serve multiple edges. Do not set `services=cloud` on multiple machines. An edge configured with a remote cloud still runs from its local database when the network is down; events queue in the outbox and backfill later.

Common ports:

| Port | Purpose |
|---|---|
| `6100` | Web console, `/api/health`, sync receiver, mobile API |
| `6101` | Only referenced by the legacy Compose edge mapping (Docker unverified / not recommended) |
| `3306` | MySQL (only when MySQL is enabled on the cloud; keep it on loopback/LAN, never public) |

Validate the configuration before starting:

```bash
python deployment.py
```

The output reports `services`, `cloud_enabled`, `sync_endpoint`, and the enabled capability set. Cross-check the running process with `GET /api/health`.

## Quick start (source deployment recommended)

> **Deployment principle**: **Use source deployment.** Docker / Compose has not been updated alongside the codebase and cannot be verified in an environment here, so it is **not recommended**. Beginner step-by-step instructions are in the [From-scratch Deployment and Usage Guide](docs/beginner-deployment-and-usage-guide_en.md); when delegating deployment to an AI Agent, give it [Agent Deployment and Operations Manual](docs/agent-deployment_en.md).

### 0. Prerequisites

- **Git and Git LFS (required)**: face models are ~333 MB in Git LFS. Install [Git](https://git-scm.com/) and [Git LFS](https://git-lfs.com/) first (Debian/Ubuntu/RPi: `sudo apt install -y git git-lfs`). Without LFS you get ~131-byte pointer text files instead of models and face recognition will fail.
- Python 3.10+ (3.11–3.13 recommended, 64-bit); Windows 10/11, Linux x86_64, or ARM64 boards (Raspberry Pi 5).
- Edge: 4 cores / 4 GB minimum, 8 GB recommended for face + terminal UI + local backend. Needs a UVC camera or Pi CSI camera for production terminal UI. Pure cloud: 2 cores / 4 GB to start, 4 cores / 8 GB for multiple edges/users.
- Edge voice verification requires a physical microphone; speaker is optional for challenge prompts on screen. Microphones and speakers are external accessories — verify them on your target hardware before relying on voice factors.

### 1. Get the code (mind the Gitee LFS limitation)

**Option A: clone from GitHub (preferred, LFS pulls models directly)**

```bash
git lfs install
git clone https://github.com/mxwz/CaosBioGuard.git
cd CaosBioGuard
git lfs pull
```

**Option B: clone code from the Gitee mirror (when GitHub is unreachable from China) — fetch models separately**

Gitee free repositories **do not allow LFS downloads**. A plain Gitee clone leaves 131-byte pointers. Do this instead:

```bash
# 1) Clone source without smudging LFS pointers
git lfs install
GIT_LFS_SKIP_SMUDGE=1 git clone https://gitee.com/hundunait/CaosBioGuard.git CaosBioGuard
# PowerShell: $env:GIT_LFS_SKIP_SMUDGE="1"; git clone ...; then Remove-Item Env:GIT_LFS_SKIP_SMUDGE
cd CaosBioGuard

# 2) Supply the models (choose ONE):
#    A) With GitHub connectivity or a proxy (~333 MB from GitHub LFS):
git lfs pull https://github.com/mxwz/CaosBioGuard.git main

#    B) Most reliable on slow direct GitHub LFS links in China:
#    Copy the entire models/ directory from an already-deployed machine, e.g.:
#    scp -r hakan@<deployed-host>:/home/hakan/venvs/models ./models
#    (Or copy models/ over USB / WinSCP.)
```

Model check (mandatory): `models/insightface/buffalo_l/` must contain 5 real `.onnx` files totalling ~333 MB, each larger than 1 MB. `deploy/install.py` verifies this automatically and fails (non-zero exit) on LFS pointers — it never reports false "models ready" for 131-byte pointers.

### 2. Install dependencies and run self-check

Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python deploy\install.py --install-deps
python deploy\install.py        # self-check: creates edge.ini/cloud.ini, checks deps & models
```

Linux desktop / server with `edge` role:

```bash
bash deploy/install.sh --deps    # installs apt system libs (libgl1, etc.) + Python deps + self-check
# Pure cloud headless server (services=cloud, no PySide6 required):
# sudo apt-get update && sudo apt-get install -y python3-venv libgl1 libglib2.0-0
# python3 -m venv .venv && .venv/bin/pip install -U pip
# .venv/bin/pip install -r requirements/requirements-web.txt
```

Raspberry Pi (Raspberry Pi OS 64-bit; aarch64 has no PySide6 pip wheel — `--deps` creates the venv with `--system-site-packages` and apt PySide6):

```bash
# Optional if picamera2 is not preinstalled: sudo apt install -y python3-picamera2
bash deploy/install.sh --deps
bash deploy/install.sh --autostart   # optional: enable boot autostart via official autostart.py
```

What `deploy/install.py` actually does (matches source code):
- Generates/completes `edge.ini` and `cloud.ini` (**never creates or reads legacy `config.ini`**).
- Checks dependencies and models: pure `services=cloud` does not require `PySide6`; LFS pointer `.onnx` files cause a clear `[!!]` message and exit code 1.
- Without `--autostart` it only prints autostart status. Official autostart control is `python autostart.py enable|status|disable` (writes current-user startup entries only, no sudo required).

### 3. Configure roles

Edit only `edge.ini` and/or `cloud.ini` in the repository root (**do not edit the deprecated `config.ini`**):

- `cloud.ini`: cloud `services`, `[WebAdmin]` port, optional `[MySQL]` / `[S3]` (without a MySQL password it uses local SQLite out of the box).
- `edge.ini`: edge `services`, `[UI] app = terminal` (production default), `[Camera]`, `[Sync]` endpoint/secret/device ID.
- Role lookup (`deployment.py`, `launch.py`, `start.py` via `node_config_path()`): reads `edge.ini` if present, otherwise `cloud.ini`. On one machine keep `services` and `[Security] encryptionkey` aligned across both files (`ensure_runtime_configs` aligns `encryptionkey` and missing token on shared-host pairs and never overwrites non-empty tokens). **Important**: on first run `install.py`/`start.py` creates **both** `edge.ini` and `cloud.ini` with default `services = cloud,edge` — so on a **pure cloud host** set `cloud.ini` to `services = cloud` and **back up and remove the auto-generated `edge.ini`**, otherwise the launcher still starts the edge terminal UI. When changing an edge device ID, set **both `[Kiosk] device_id` and `[Sync] device_id`** in `edge.ini` to the same new value (Qt reads `Kiosk`, sync reads `Sync`).
- Cross-machine: cloud and edges must share the exact same `Sync.secret`; every edge needs a unique `Sync.device_id`. **`Security.encryptionkey` may differ across machines** (templates are sent as base64 of locally-decrypted float32 embeddings over signed/HTTPS transport and re-encrypted by the receiver with its own key).

Typical roles:

| Scenario | `[Deployment] services` | Key settings | Start command |
|---|---|---|---|
| Cloud only (no camera) | `cloud` | `Cloud.enabled = false` if this is the global cloud | `python deploy/start.py` or `python deploy/launch.py --ui web` |
| Cloud + edge on one host (default) | `cloud,edge` | Built-in cloud authority and terminal UI | `python deploy/start.py` (RPi: `bash deploy/pi/run_all.sh`) |
| Offline edge (no remote cloud) | `edge` | `[Cloud] enabled = false` | `python deploy/start.py` or `python deploy/launch.py` |
| Edge connected to a remote cloud | `edge` | `[Cloud] enabled = true`, `Sync.endpoint=https://<cloud>/api/sync/events`, matching `Sync.secret`, unique `Sync.device_id` | `python deploy/start.py` |

> **Topology rule**: exactly **one global cloud authority** (`services` containing `cloud`) in the system. Cross-linked dual-cloud setups (A's cloud talks to B's edge while B also acts as a cloud talking to A's edge) are not supported and cause identity/template loops.

Validate configuration and start:

```bash
python deploy/start.py --check   # config consistency check: exit 0 = ok, 2 = blocking error (does NOT probe ports)
python deployment.py             # prints node profile JSON (exit 0 = ok, 1 = has errors)
# Check port occupancy separately when needed:
# Linux: ss -lntp | grep 6100     Windows: netstat -ano | findstr :6100

python deploy/start.py           # preflight + launch per services (recommended unified entry)
# Raspberry Pi scripts: bash deploy/pi/run_all.sh | bash deploy/pi/stop_all.sh

python autostart.py enable       # official per-user boot autostart (no sudo)
```

Edge onboarding: after an edge first contacts the cloud, an administrator must approve it under **Device Management** (`/device_management`) in the Web console. Approved edges sign command pull/ack requests with their Ed25519 private key (`dd/identity/edge_key.pem`); unapproved devices cannot pull command queues.

### First login and verification

On first start with empty `[WebAdmin]` `Token` / `Salt`, a random 24-hex-character admin password is generated and logged once:

```text
WEB ADMIN INITIAL PASSWORD: <generated-password>
```

Only a hash is stored; the plaintext cannot be read back from `cloud.ini`. Save it immediately and change default `Token`, HMAC `Sync.secret` and terminal admin PIN before production. Use HTTPS for public/cross-network access. When a machine is migrated, `Token` / `Salt` move with it and no new password is generated.

```bash
curl http://127.0.0.1:6100/api/health
python deployment.py
```

`/api/health` is login-free and returns the live process `version`, `services` and `cloud_id`; `deployment.py` only reads configuration. Their `services` must match. See [Agent deployment manual](docs/agent-deployment_en.md) section 9 for full acceptance checks.

### Docker / Compose (unverified · not recommended)

Docker files (`docker-compose.yml`, `deploy/Dockerfile.*`, `deploy/docker_entrypoint.py`) are kept for historical reference only; **source deployment is the only recommended path**:

- Container config and entrypoints have not kept pace with split `edge.ini`/`cloud.ini` and `launch.py` (`CAOS_NODE_SERVICES`); `Dockerfile.edge` still defaults to the legacy demo `sideUI.kiosk.app`.
- CI has been locked down (since v0.10.40-dev): `.github/workflows/ci.yml` only runs unit tests and compile checks and **no longer builds or pushes** `caos-web:latest` (`packages: write` permission removed). The `Deploy Cloud` workflow has also been removed from `.github/workflows/` and disabled. Docker is unverified — use source deployment only.

Details in [Docker and CI status notes](docs/docker-cicd_en.md).

## Configuration

| File | Purpose |
|---|---|
| `cloud.ini` | Cloud role: MySQL / S3, WebAdmin, sync receiver, listening ports |
| `edge.ini` | Edge role: device ID, camera, hardware, local database, sync endpoint |

Both files are generated on first start and are listed in `.gitignore`; never commit real secrets. Common sections:

| Section | Purpose |
|---|---|
| `[Deployment]` | `services=cloud/edge/cloud,edge`, `cloud_id`, network scope |
| `[Cloud]` | Whether to connect to a remote cloud; MySQL / S3 enablement |
| `[Sync]` | `endpoint`, `secret`, `device_id`, batch size, retry parameters |
| `[Hardware]` | `simulator` / `serial` mode, relay commands, Wiegand26, unlock duration |
| `[WebAdmin]` | Listen address and port, API token, CORS allowlist |
| `[Security]` | Fernet template key, Flask secret |
| `[MySQL]` / `[S3]` | Cloud database and object storage |
| `[Kiosk]` / `[Terminal]` | Camera, thresholds, liveness mode, terminal admin PIN |
| `[Biometrics]` | Optional signature calibration policy and thresholds (see below) |

Optional `[Biometrics]` signature settings (all have defaults):

| Key | Default | Meaning |
|---|---|---|
| `signature_policy` | `smart` | `smart` or `strict` (strict requires 3 per channel); can also be switched on the enrollment UI |
| `signature_min_samples` | smart `1` / strict `3` | Minimum exemplars per channel (1–3). In smart mode, one high-quality sample allows finishing early, and two consistent samples waive the third |
| `signature_stable_score` | `0.68` | Two-sample consistency floor (`min_pairwise`) above which a third sample is not recommended |
| `signature_single_quality` | `0.68` | Minimum quality score to finish after a single sample; with one sample the UI explicitly warns that cross-session variation has not been measured yet |
| `signature_threshold` | `0.60` | Default pass threshold for signature login and matching |

Signature calibration models each input channel independently: `mouse` (mouse/trackpad), `touch` (touchscreen), and `pen` (digitizer/stylus) are collected and scored separately and never mixed into one exemplar pool. Calibrate every input method the device actually offers (targeting 3 samples each, while smart mode allows finishing with 1 high-quality or 2 consistent samples). Each channel keeps up to 3 exemplars selected by quality; verification and login prefer same-channel exemplars and only fall back to cross-channel reference comparison (flagged as cross-channel with a hint to enrol that input method) when the current input method has no dedicated template. On the Biometrics page, the logged-in **Signature Style Check (overlay)** panel overlays reference strokes (grey dashed lines reconstructed from the encrypted templates) and shows static, trajectory, and rhythm sub-scores plus improvement hints — it measures consistency with one's own enrolled signature, not OCR or calligraphy aesthetics, and is not forensic handwriting examination. Stroke liveness checks are heuristic plausibility checks (duration, pauses, velocity variation, non-mechanical paths), not hardware-grade anti-spoofing.

Source deployments can also override sensitive keys through environment variables: `CAOS_ENCRYPTION_KEY`, `CAOS_SYNC_TOKEN` / `CAOS_HMAC_SECRET`, `CAOS_FLASK_SECRET_KEY`, and `CAOS_NODE_SERVICES` (role override injected by the launcher). Container-specific `.env.example` and `deploy/config.docker.ini.example` are kept only for unverified Docker reference.

## Project layout

```text
CaosBioGuard/
├─ sideUI/
│  ├─ terminal/          # Production edge UI (PySide6)
│  └─ kiosk/             # Demo / integration UI
├─ web_admin/            # Flask console, Biometrics / Mobile / Agent APIs, AI assistant and model service pages
├─ agent_tools/
│  ├─ assistant/         # AI assistant: sessions and context, providers, Dify, stop / resume
│  ├─ agency/            # Agent Hub: main-agent orchestration, sub-agent runs, inspection reports
│  ├─ stats/             # Token usage and tool-call statistics
│  └─ mcp.py             # MCP adapter and agent tool layer
├─ biometrics/
│  ├─ engines/           # Recognition engines for nine modalities
│  ├─ adapters/          # Vendor SDK adapters
│  ├─ plugins/           # Engine plugin loading and manifests
│  ├─ service.py         # Enrollment, verification, multi-factor auth
│  ├─ fusion.py          # Score fusion (weighted / any / all)
│  ├─ liveness.py        # Liveness detection
│  ├─ store.py           # Encrypted template store
│  └─ sync.py            # Outbox, HMAC, retry, dead letters
├─ hardware/             # Relay, Wiegand26, door sensor, exit button, alarm
├─ x2000/                # X2000 face / palm-vein serial protocol
├─ mobile/               # PWA, mini program, Capacitor Android
├─ deploy/               # install / start / launch, Dockerfiles, systemd
├─ models/               # InsightFace / YuNet ONNX models
├─ requirements/         # edge / web / build / vendor dependency sets
├─ docs/                 # Architecture, deployment, sync, API, hardware docs
├─ tests/                # pytest suite
├─ cloud.ini / edge.ini  # Local config (generated on first start, gitignored)
└─ dd/ logs/             # Runtime data and logs (per machine)
```

The code does not fork by role: every machine clones the same repository, and `services` decides which processes start. `dd/`, `logs/`, `cloud.ini`, and `edge.ini` are machine-local state; do not share them over a network drive.

## Hardware and terminal

`hardware/` provides a common abstraction for simulator and serial / USB relays, Wiegand26 encoding, door sensors, exit buttons, and alarms. Without a physical lock, set `[Hardware] mode=simulator` for end-to-end integration; a successful match triggers the unlock command and records the event, but no electrical action occurs.

The edge terminal is built with PySide6 and supports:

- Landscape displays, portrait panels, 7-inch screens, and compact layouts, with information density adapted to the screen.
- Standby, recognition, access result, attendance check-in / check-out, admin pages, and authorization dialogs.
- Local SQLite, local templates, offline attendance, and sync-status indicators.
- Optional X2000 face / palm-vein module over UART; the camera, relay, and door sensor remain local.

Wiring, serial parameters, Wiegand26 timing, and installation requirements are covered in the [hardware design](docs/hardware-design_en.md) and [terminal deployment](docs/terminal-deployment_en.md) guides.

## APIs and integrations

| API | Path | Description |
|---|---|---|
| Health | `GET /api/health` | Running service, version, and `services`; no login required |
| Biometrics | `/api/biometrics/*` | Modality specs, subjects, quality, enrollment, 1:N verification |
| Cloud-edge sync | `POST /api/sync/events` | HMAC verification and idempotent ingestion; `GET /api/sync/stats` for metrics (login session required) |
| Mobile | `/api/mobile/*` | People, records, and capture endpoints for PWA, mini program, and APK |
| Agent MCP | `POST /api/agent/mcp` | Stateless JSON; works with Claude Desktop, Cursor, Dify, and other MCP clients |
| AI assistant | `/api/assistant/*` | Conversations, context management, model settings, chat, stop / resume, and file upload |
| Agent Hub | `/api/agents/*` | Agent registry, runtime settings, dispatch, async run history, and stop |
| Run statistics | `/api/stats/*` | Token usage, tool-call summaries, and per-call event details |
| Devices and cameras | `/api/device_*`, `/api/edge/*` | Device details, remote settings, edge camera preview and configuration |

The biometrics API accepts an administrator session or `Authorization: Bearer <[WebAdmin] token>`; `X-Auth-Token` is also accepted. Face continues to use `/faces` and `/api/face_compare` to avoid double-writing through the generic `/api/biometrics/enroll|verify` endpoints. See the [biometrics API](docs/biometrics-api_en.md) for request formats.

The mobile clients include a PWA, a WeChat mini program, and a Capacitor Android project; a production mini program needs an AppID, an HTTPS domain, and allow-listed server domains. The agent tool layer exposes both a JSON Schema tool list and an MCP adapter. Plugins can register notification channels, face storage backends, and agent tools.

## Security and compliance

Biometric data is sensitive personal information. The system follows a default of encryption at rest, minimal exposure, and auditability:

- **Template encryption**: `biometrics/store.py` requires encrypted writes and refuses plaintext when no Fernet key is configured. Capture samples are encrypted too, with current and previous versions retained.
- **Transport integrity**: cloud-edge sync uses HMAC-SHA256, a timestamp window, and idempotency keys. Use HTTPS end to end in production; do not disable signatures just because traffic is on a LAN.
- **Identity and permissions**: the console supports admin password login and multimodal biometric login (face / voice numeric challenge (`voice_challenge`) / signature; the modality must be enrolled, enabled in role `login_modalities`, and scoped for the login device — `WEB` for web login; signature accepts mouse/touch/stylus with `[Biometrics] signature_threshold` as its default pass threshold). Both built-in `admin` and role admins can sign in with username + password. The terminal has an admin PIN; the initial administrator password is random and only its PBKDF2 hash is stored. Face and voiceprint entries are automatically disabled with a reason when local hardware, secure context, or enrollment is unavailable (not enrolled / unsupported hardware / HTTPS required); signature works in any browser with Canvas.
- **Fine-grained feature ops, batch selection and password lifecycle (v0.10.45-dev)**: the Features page supports per-person checkboxes and batch delete modality/signature channel, batch purge, batch group / list-type / device-scope changes, and batch ZIP export. The detail dialog supports deleting by exact source `device_id`, deleting individual signature channels (`mouse/touchpad/touch/pen`) independently, rolling back a capture version **and writing it back to the live template store** (or deleting a version; last remaining version returns 409), NFC bind/unbind/scope, password set/clear and `login_modalities`. All mutations **refresh the table in place** (preserving filters, search keywords, scroll position and still-valid selections — never `location.reload()`). Hard rules: (1) after deleting an admin's modality at least one verifiable login method must remain (an enrolled in-scope biometric login key or a set admin password), otherwise **409**; deleting a modality prunes `login_modalities`; self deletion of individual modalities/channels/NFC is allowed, but **purging oneself or built-in `admin` is forbidden**. (2) **Revoking admin or blacklisting physically deletes the password hash and bumps `auth_epoch`, evicting active sessions on their next request; re-granting admin never restores the old password.** (3) **NFC is strictly one-card-per-person and bound to a person**: in-place re-enrollment of the same card keeps the slot (`replaced_count=0`); binding a new card UID atomically revokes the person's old cards; cross-person stealing of a bound card is rejected (409 `card_owner_conflict`); NFC scope can be `global` or specific devices and is judged at the verifying device — NFC is an `all` auxiliary factor only and **never a web login key**. (4) **Exports never contain full NFC UIDs, sector keys or password hashes**; re-import never restores NFC bindings or passwords and never implicitly grants admin. (5) Feature-management (`/api/features/*`) writes are **cloud-authoritative with outbox sync** (edge writes proxy to cloud and fail with 503 and zero local writes when cloud is unreachable; LWW monotonic `origin_seq`, exact-row tombstones, anti-echo, 3s background pull on edges). See [Agent Deployment Manual](docs/agent-deployment_en.md) and [Beginner Guide](docs/beginner-deployment-and-usage-guide_en.md) for full boundaries.
- **Device boundary**: edge enrollment requires approval, with white / black / silent lists. The cloud does not edit edge files directly; cross-device actions use `sync_commands` and wait for an ack.
- **Consent and audit**: `biometrics/consent.py` records separate consent and withdrawal for biometric processing; operation logs, access records, and dead letters are traceable.
- **Secret management**: `cloud.ini`, `edge.ini`, and `.env` must not be committed. Prefer environment variables, OS key stores, or container secrets in production.

Deployers are responsible for notice, separate consent, data minimization, retention, access control, and cross-border transfer requirements. See [consent and PIA](docs/consent-and-pia_en.md) and the [disclaimer](DISCLAIMER_en.md).

## Production checklist

- [ ] Replace the default `[WebAdmin]` token / salt, HMAC secret, and terminal admin PIN.
- [ ] Configure a dedicated Fernet key and verify that templates and capture samples are encrypted.
- [ ] Put HTTPS, a reverse proxy, and access control in front of any public or cross-network endpoint; never expose the console directly to the internet.
- [ ] Configure MySQL backups, log rotation, disk monitoring, and NTP; run a restore drill.
- [ ] Run real-device acceptance for every enabled modality; do not ship non-face modalities based only on synthetic data.
- [ ] Evaluate liveness performance; add dedicated PAD, stereo, or 3D anti-spoofing hardware for high-risk sites.
- [ ] Test relay, door sensor, exit button, and power/network failure behavior on site.
- [ ] Prepare the mini-program AppID, HTTPS domain, and allow-listed server domains; set the correct API address in the APK.
- [ ] Implement privacy notice, separate consent, retention, and deletion; conduct a PIA where required.
- [ ] Mains wiring, fire-alarm integration, and on-site installation must be performed by qualified personnel.

## Documentation

| Topic | Entry points |
|---|---|
| Deployment and usage | [Deployment guide](docs/beginner-deployment-and-usage-guide_en.md) · [Environment setup](docs/environment-setup_en.md) · [Requirements](docs/deployment-requirements_en.md) · [Deployment modes](docs/deployment-modes_en.md) |
| Architecture and sync | [Architecture](docs/architecture_en.md) · [Cloud-edge sync](docs/cloud-edge-sync_en.md) · [Sync architecture](docs/sync-architecture_en.md) |
| Edge and hardware | [Terminal UI](docs/terminal-ui_en.md) · [Terminal selection](docs/terminal-ui-selection_en.md) · [Terminal deployment](docs/terminal-deployment_en.md) · [Hardware design](docs/hardware-design_en.md) |
| APIs and extensions | [Biometrics API](docs/biometrics-api_en.md) · [Agent deployment manual (for AI Agents)](docs/agent-deployment_en.md) · [Agent Center](docs/agent-center_en.md) · [Plugin SDK](docs/plugin-sdk_en.md) |
| Operations and release | [Docker and CI (unverified, not recommended)](docs/docker-cicd_en.md) · [Release guide](docs/release-guide_en.md) · [Web service](web_admin/README_en.md) |
| Security and compliance | [Consent and PIA](docs/consent-and-pia_en.md) · [Security policy](.github/SECURITY_en.md) · [Disclaimer](DISCLAIMER_en.md) |

## Contributing

Issues and pull requests are welcome. For new features, open an issue first to align on scope and interfaces before investing in a large implementation.

- Run `pytest -q` before submitting; add tests or acceptance notes for deployment, sync, or hardware-abstraction changes.
- Submitting a pull request means you agree to the [CLA](CLA.md). Please comment: `I have read the CLA Document and I hereby sign the CLA`.
- Do not report security vulnerabilities in a public issue; follow the [security policy](.github/SECURITY_en.md).
- Documentation, wiring notes, and field acceptance records are welcome as contributions too.

## License

Released under the [Apache License 2.0](LICENSE). When redistributing or modifying, retain the copyright and trademark notices in [NOTICE](NOTICE), and read the [disclaimer](DISCLAIMER_en.md) before use. The "Caos BioGuard" name and logo may not be used for commercial promotion or to imply official endorsement without written permission.

## Acknowledgements

Thanks to InsightFace, ONNX Runtime, PySide6 / Qt, Flask / Waitress, Capacitor, and the other open-source projects that make this system possible, as well as everyone who contributed testing, deployments, and issue reports.
