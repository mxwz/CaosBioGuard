# Deployment Hardware and Software Requirements (Minimum / Recommended)

This document gives the **minimum requirements** and **recommended configuration** for deploying CaosBioGuard on real machines, covering hardware performance, operating system, runtime dependencies, network ports and storage capacity. For installation steps, secret configuration and HTTPS access see [Environment Setup and Configuration](environment-setup_en.md); for deployment roles and file boundaries see [Deployment Services and File Layout](deployment-modes_en.md).

[**简体中文**](deployment-requirements.md) | [**English**](deployment-requirements_en.md)

> Applies to v0.4.x (currently `version.py` reports `v0.4.37-dev`).
> "Minimum" here means **it starts and performs basic functions**; "recommended" means **it can run unattended for long periods**. The gap comes mainly from the resident face model, the Qt GUI and the database.

---

## 1. Decide the deployment role first

What a machine installs is decided by `[Deployment] services`, not by labels such as "integrated / split":

| Role | `services` | What runs | Typical machine |
|---|---|---|---|
| Cloud backend | `cloud` | Flask + Waitress, global database, sync receiver, mobile API, no terminal UI | Server, cloud host, industrial PC |
| Edge terminal | `edge` | Qt terminal UI + local backend + local SQLite, self-sufficient offline | Access-control all-in-one, Raspberry Pi, small host with a screen |
| Same-host dual role | `cloud,edge` | Both of the above on one machine, cloud calls over loopback | Single-door pilot, small campus |

The same codebase is installed once, but **cloud and edge have very different resource profiles**, so the baselines below are given per role.

---

## 2. Quick reference table

| Role / scenario | CPU | RAM | Disk | Display | Camera | Network |
|---|---|---|---|---|---|---|
| Edge terminal · minimum (real face) | 4-core 64-bit | 4 GB | 32 GB | 1024×600 | 720P UVC | 100 Mbps LAN |
| Edge terminal · recommended | 4 cores 8 threads | 8 GB | 128 GB SSD | 1280×800 touch | 1080P UVC | 1 Gbps LAN |
| Edge terminal · demo/simulation only | 2-core 64-bit | 2 GB | 10 GB | 800×480 | Optional | Offline OK |
| Cloud backend · minimum (native) | 2 cores | 4 GB | 40 GB | Not needed | Not needed | 100 Mbps |
| Cloud backend · recommended | 4 cores | 8 GB | 100 GB SSD | Not needed | Not needed | 1 Gbps / cloud VPC |
| Cloud backend · minimum (Docker) | 2 cores | 4 GB | 40 GB | Not needed | Not needed | 100 Mbps |
| Same-host `cloud,edge` · minimum | 4 cores | 8 GB | 64 GB | 1024×600 | 720P UVC | 100 Mbps |
| Same-host `cloud,edge` · recommended | 8 cores | 16 GB | 256 GB SSD | 1280×800 touch | 1080P UVC | 1 Gbps |

Notes:

- Memory figures are **whole-machine usable memory**, excluding what other programs already hold; Docker deployments need another 1–2 GB for the host.
- 2 cores / 2 GB only runs the demo animation, simulated relays and a light backend — **do not use it for real face-recognition production**.
- No discrete GPU is required; face inference runs on CPU by default.
- ARM64 single-board computers (Raspberry Pi, Orange Pi, Banana Pi, Radxa, etc.) cannot be judged by model name alone; use the performance tiers and acceptance checklist in section 4.

---

## 3. Hardware requirements

### 3.1 CPU and architecture

- Only **64-bit** systems are supported: `x86_64` or `ARM64`. 32-bit systems and Windows 7/8 are out of scope.
- Edge CPU load is dominated by face detection and feature extraction (InsightFace + ONNX Runtime, 640×640 detection), with short spikes during recognition, so at least 4 physical cores are recommended.
- The cloud web service runs Waitress with a fixed 4 worker threads; 2 cores works, but multiple edges plus several admin sessions will queue, so 4 cores is the production starting point.
- Raspberry Pi: 4B (4 GB) is the minimum tier, 5 (8 GB) is steadier; you must use a **64-bit OS** with cooling, since sustained full load throttles. Other ARM64 boards see section 4.

### 3.2 Memory

Resident cost per process (rule-of-thumb estimates; actual figures vary with concurrency and resolution):

| Process / component | Typical usage | Notes |
|---|---|---|
| Terminal UI + camera capture | 300–500 MB | Single 720P stream; 1080P or multiple streams higher |
| InsightFace `buffalo_l` model | 800 MB–1.5 GB | Peaks on first load, settles afterwards |
| Web backend (Flask + Waitress) | 200–400 MB | Includes numpy/opencv imports |
| MySQL 8.0 | 400 MB–1 GB | Grows with connections and data |
| Docker runtime | 300–600 MB | Container deployments only |

So: 4 GB on the edge is the floor for single-modality real recognition, and 8 GB is needed to run the terminal UI, backend and a troubleshooting browser at once; the cloud starts at 4 GB, and 8 GB is needed to host MySQL plus several admin sessions.

### 3.3 Disk

Measured usage (source deployment):

| Item | Size | Notes |
|---|---|---|
| Code + `.venv` | About 1.2 GB | 1,177 MB measured in the current development environment |
| Face models `models/` | About 326 MB | Five ONNX files of `buffalo_l` plus YuNet |
| Dependency wheels/cache | 0.3–1 GB | pip cache, can be cleaned after deployment |
| Database, images, logs | Grows with scale | See section 7 |

- A source deployment should have at least **10 GB free**; production starts at 32 GB (edge) / 40 GB (cloud).
- Prefer SSD. On Raspberry Pi, SD cards must be A2 or industrial grade with limited log writes; for long-running use boot from a USB SSD.
- Reserve **twice the data volume** for backups, or store backups in external object storage or on another machine.

### 3.4 Display and touch

The terminal UI picks its layout from the screen's **available area**, so no per-size build is needed:

| Available area (short side / width × height) | Layout | Typical screen |
|---|---|---|
| Short side ≥ 650, width ≥ 1100, landscape | `stage` | 15.6–21.5" landscape |
| Portrait, width ≥ 480, height ≥ 720 | `portrait` | 7" 600×1024, 8–10.1" portrait |
| Width ≥ 760, height ≥ 440, landscape | `compact` | 7–10.1" landscape 1024×600 |
| Width ≥ 480, height ≥ 320 | `minimal` | 4–5" embedded 800×480 |
| Smaller | `minimal` | Face capture and result only |

- The default window is designed for 1280×800; 10.1" 1280×800 or 15.6" 1920×1080 is recommended.
- **A touch screen is not mandatory**: the full build can use a mouse and keyboard for the admin console; the pure recognition build (`pure`) has no admin console and only needs to show results, so it can even run without touch.
- Industrial panels sometimes misreport their EDID; trust the available area the OS reports and check that the first-run layout selection page looks right.

### 3.5 Cameras

- Minimum: 720P (1280×720) UVC camera with MJPG support; the default configuration is 1280×720.
- Capture resolution can be changed in the web console under "General Settings → Camera Capture" or "Device Details → Camera": 1280×720 (default) / 960×540 / 640×480. Saving hot-restarts the capture thread (recognition pauses for about 1–2 seconds) and writes `config.ini [Camera] width/height` on the edge. Note: measured on Raspberry Pi, going from 720p to 960×540 barely changes overall CPU (about 340%; the bottleneck is face inference, not capture), so lowering it mainly reduces capture and remote-preview overhead — do not expect it to fix CPU load.
- Recognition frame rate: `[Kiosk] infer_fps`, where `0` (default) means every frame. The terminal admin console exposes "Parameters → Recognition frame rate" with every frame / 15 / 10 / 5 / 3 fps; saving takes effect immediately without a restart. Prefer this over lowering capture resolution when you need to cut CPU: on a Raspberry Pi 5, every-frame inference costs about 320–370% CPU (four cores), and 10 or 5 fps drops it noticeably at the cost of slower response.
- Recommended: 1080P, stable auto-exposure, fixed focal length, good low-light behaviour; USB 2.0 with MJPG is fine, USB 3.0 is not required.
- Raspberry Pi CSI ribbon cameras go through picamera2, preferring `BGR888`; other platforms use OpenCV to enumerate `/dev/video*` or DirectShow.
- Add fill light or near-infrared for night and backlit scenes; use a binocular/3D camera when stronger anti-spoofing is needed. The built-in PAD loads the bundled FLRGB ONNX model (`iic/model.onnx`; see `docs/biometrics-api.md`) and only falls back to heuristics when the model is missing; it is still not a replacement for dedicated binocular/3D liveness hardware.
- Mount at about 1.4–1.5 m with the lens tilted slightly down, avoiding overhead light and strong backlight.

### 3.6 Access-control peripherals

| Peripheral | Requirement | Notes |
|---|---|---|
| Relay | USB serial relay (CH340/CP210x etc.), 9600 8N1 | Configure hex open/close commands; use `simulator` without hardware |
| Card reader | Wiegand26 output | Adapted by `hardware/` encoding |
| Door sensor / exit button | Dry-contact inputs | For door state and normal exit |
| Alarm | Optional | Abnormal entry, duress and similar cases |
| X2000 module | Optional, serial 115200 | Defaults to `[X2000] enabled=false`; not connecting it does not affect startup |

High-voltage wiring, lock power and fire linkage must be installed by qualified personnel; power the controller and lock separately and add a UPS or backup supply.

### 3.7 Power and environment

- Use a dedicated 12 V / 2 A or better supply per terminal and power locks separately, so an unlock pulse does not brown out the host.
- Operating temperature 0–40 °C, out of direct sunlight and dust; leave cooling space inside the enclosure.
- A power cut rolls back any in-flight SQLite transaction (data is not corrupted), but attendance sites should have a UPS that at least outlasts a normal shutdown.

### 3.8 GPU / NPU

- **Not required.** The default dependency is CPU `onnxruntime`, and everything runs without a GPU.
- The code probes for `CUDAExecutionProvider`, so if you install `onnxruntime-gpu` with CUDA/cuDNN yourself it can use the GPU automatically; that is a **non-default combination not covered by dependencies or CI**, and must be stress-tested by you before going live.
- The repository has no NPU adaptation layer (Ascend, Rockchip RKNN, Amlogic, Cambricon, etc.); on-board NPUs sit idle today, so do not buy on the strength of "NPU support". The 6 TOPS of RK3588 or 0.8 TOPS of RK3566 are never invoked automatically — inference still runs on CPU.

---

## 4. Single-board computers and embedded devices

This project is a Python + Qt + ONNX Runtime Linux/Windows application, **not MCU firmware**. ESP32, STM32, Arduino and Raspberry Pi Pico class MCUs cannot run face models or a GUI; they can only act as relays, card readers, door sensors and other peripherals connected over serial/USB. Android tablets can only be PWA/Mini Program clients, never an edge terminal.

The officially fully validated platforms are x86_64 (Windows/Linux) and Raspberry Pi; other ARM64 boards use the same Python dependencies and should work in theory, but **you must validate them yourself per 4.3** rather than copying Raspberry Pi conclusions.

### 4.1 Tiers by performance

Look at memory and SoC first, brand second:

| Tier | Typical spec | Can handle | Do not use for |
|---|---|---|---|
| A Demo / thin client | 4×A53, 1–2 GB | Demo animation, result display only, browser thin client to the cloud | Real 1:N face, liveness, multi-modal |
| B Standard edge | 4×A55/A76, 4 GB | Single 720P face + attendance + local backend | 1080P, snapshot retention, browser troubleshooting at the same time |
| C Recommended edge | 4×A76 + 4×A55, 8 GB | 1080P, liveness, touch screen, local backend | Multiple video streams, NPU-dependent algorithms |
| D High-end / same-host | 8-core x86 or RK3588 16 GB | `cloud,edge` on one host, multi-user concurrency, short-term snapshots | Multi-site cloud aggregation |
| E Cloud | 8–16 GB x86 | Multiple edges, MySQL, object storage | On-site capture and unlock control |

Most boards have **soldered, non-expandable memory**, so buy for the target tier directly and do not plan to add RAM later.

### 4.2 Common device comparison

| Device | SoC / architecture | Memory tiers | Usable OS | Verdict and caveats |
|---|---|---|---|---|
| Raspberry Pi 4B | BCM2711 / 4×A72 | 2 / 4 / 8 GB | Pi OS Bookworm 64-bit, Ubuntu 22.04 | Start at 4 GB; CSI camera via picamera2; use A2 SD cards or a USB SSD |
| Raspberry Pi 5 | BCM2712 / 4×A76 | 4 / 8 / 16 GB | Same as above | Currently the steadiest ARM edge choice; needs a 5V/5A supply and active cooling |
| Orange Pi 3B | RK3566 / 4×A55 | 2 / 4 / 8 GB | Vendor Ubuntu 22.04/Debian, Armbian | 4 GB works as standard edge; 0.8 TOPS NPU unadapted, still CPU |
| Orange Pi 5 / 5B / 5 Plus | RK3588(S) / 4×A76 + 4×A55 | 4 / 8 / 16 / 32 GB | Vendor Ubuntu/Debian, Armbian | CPU is enough for 1080P; 6 TOPS NPU unadapted; 5V/4A supply, cooling mandatory |
| Orange Pi Zero 2W / Zero 3 | H618 / 4×A53 | 1–4 GB | Vendor Debian/Ubuntu | Demo or thin client only; not recommended for real recognition |
| Banana Pi, Radxa Rock 5B, Khadas VIM4 | Amlogic / RK3588 etc. | 4–16 GB | Vendor images, Armbian | Also ARM64 boards; validate per 4.3; prefer eMMC/NVMe and watch cooling |
| NVIDIA Jetson Orin Nano | ARM64 + GPU | 8 GB | JetPack 5/6 (Ubuntu 20.04/22.04) | CPU works; the system Python may be below 3.10 and needs upgrading; GPU requires building `onnxruntime-gpu` yourself and is off by default; the old Jetson Nano (Ubuntu 18.04 / Python 3.6) is not recommended |
| x86 mini PC N100 / N5105 | x86_64 | 8–16 GB | Windows 11, Ubuntu 22.04+ | Best compatibility; choose this if you do not want on-site surprises |
| Domestic platforms (Phytium, Loongson) | ARM64 / LoongArch | 8 GB+ | Kylin, UOS | Unverified; PyPI wheels may be missing, requiring source builds and separate evaluation |

Do not be misled by "TOPS": the repository has no RKNN, TensorRT or OpenVINO backend, so on-board NPUs and GPUs are never used by the inference path; real performance depends on CPU single-core speed and memory bandwidth.

### 4.3 Must confirm before installing on a board

1. **Word size and Python**: `uname -m` must be `aarch64` or `x86_64`, and `python3 -V` ≥ 3.10. Vendor images often ship Python 3.8/3.9, so install 3.10+ yourself.
2. **Dependencies install**: confirm an `onnxruntime` wheel exists for the architecture; `insightface` often needs a source build requiring `gcc`, `g++`, `cmake` and `python3-dev`; PySide6 needs the Qt xcb runtime libraries.
3. **Enumerate cameras first**: use `v4l2-ctl --list-devices` to identify the real capture node. On Rockchip platforms `/dev/video*` may be ISP virtual nodes that return empty frames; Raspberry Pi CSI cameras only use picamera2 under Pi OS and act as UVC elsewhere.
4. **Serial permissions**: add the runtime user to the `dialout` group and pin relays and the X2000 to stable `/dev/ttyUSB*` names with udev rules.
5. **Graphical session**: confirm `QT_QPA_PLATFORM=xcb` can open a window; headless systems need a window system installed plus autostart on boot.
6. **Power and cooling**: 5V/4A for RK3588, the official 5V/5A supply for Raspberry Pi 5; throttling under load directly slows recognition, so leave airflow inside the enclosure.
7. **Storage**: prefer eMMC/NVMe; if only an SD card is available use an industrial one and write logs to a large partition or an external disk.
8. **On-site acceptance**: 1,000 consecutive recognitions while watching memory growth, 2 hours at full load watching temperature/throttling, and 3 power cycles confirming it returns to the recognition screen automatically.

### 4.4 Selection advice

- **Want stability and few surprises**: an x86 mini PC (N100, 8 GB) has the best compatibility and lowest troubleshooting cost.
- **Want ARM with a mature ecosystem**: Raspberry Pi 5 (8 GB).
- **Want domestic hardware or value, with people to tune the board**: Orange Pi 5 (8 GB, RK3588) after full validation per 4.3.
- **Display-only, card access or thin client**: boards such as Orange Pi Zero 2W or Raspberry Pi 4B 2 GB suffice, but do not expect real 1:N recognition.
- **Need NPU or multiple video streams**: the repository has no backend for that; split recognition into a separate service rather than crushing one board.

## 5. Software and system requirements

| Component | Minimum | Recommended | Notes |
|---|---|---|---|
| OS | Windows 10 22H2 x64; Ubuntu 20.04 x64; Debian 11; Raspberry Pi OS Bullseye 64-bit | Windows 11 x64; Ubuntu 22.04/24.04 LTS; Debian 12; Raspberry Pi OS Bookworm 64-bit | 64-bit only; macOS not validated for production |
| Python | 3.10 x64 | 3.13 x64 | CI, Docker images and the current dev environment all use 3.13; never reuse a `.venv` copied from another machine |
| pip / build tools | pip 23+, setuptools, wheel | Latest stable | `insightface` often needs a source build |
| C/C++ toolchain | Windows: Visual Studio Build Tools (C++ build tools); Linux: gcc, g++, cmake, python3-dev | Same | Needed only to install dependencies; can stay installed afterwards |
| Qt runtime | Bundled by PySide6 on Windows; Linux needs `libgl1`, `libegl1`, `libxkbcommon-x11`, `libxcb-*` | Use the package list in `deploy/Dockerfile.edge` | Missing libraries stop the terminal from starting or raise `xcb` plugin errors |
| Database (edge) | SQLite 3 bundled with Python | Same | No separate install; data lives in local files |
| Database (cloud) | MySQL 8.0 (utf8mb4) | MySQL 8.0 + dedicated data disk | 5.7 unverified; container deployments start it via compose |
| Containers (optional) | Docker 24+, Compose v2 | Latest stable | Cloud container is the main path; edge container is experimental |
| Reverse proxy (public) | Nginx 1.20+ or Caddy 2 | Stable Nginx + auto-renewed certificates | Backend still listens on 6100; TLS terminates at the proxy |
| Browser (console/PWA) | Chrome/Edge 100+, Firefox 100+, Safari 15+ | Latest Chrome/Edge | PWA install and camera permissions require HTTPS (except `localhost`) |
| WeChat Mini Program | WeChat base library 2.x, verified AppID | Same | Requires an HTTPS legal domain and server-domain configuration on the platform |
| Time sync | `chrony`, `systemd-timesyncd` or the Windows time service | Point at a reliable NTP source | Cross-day attendance and lateness rules depend on system time |
| Chinese fonts | Built into Windows; Linux needs Noto Sans CJK or WenQuanYi | Noto Sans CJK | Missing fonts render Chinese as boxes |

> Ubuntu 20.04, Debian 11 and Raspberry Pi OS Bullseye ship Python below 3.10; install 3.10+ yourself (or move to 22.04 / Debian 12 / Bookworm).

Install Python dependencies per role, not all at once:

| Role | Requirement file | Main contents |
|---|---|---|
| Edge terminal | `requirements/requirements-edge.txt` | PySide6, numpy, opencv-python-headless, insightface, onnxruntime, cryptography, pyserial, pyttsx3 |
| Cloud backend | `requirements/requirements-web.txt` | Flask, waitress, numpy, opencv, onnxruntime, insightface, PyMySQL, boto3, scikit-learn |
| Packaging | `requirements/requirements-build.txt` | PyInstaller |
| Optional vendor SDKs | `requirements/requirements-cloud-vendors.txt` | Alibaba Cloud Facebody/IMM/real-person verification, OSS; mocks and the local path work without them |

Installation commands are in [Environment Setup and Configuration](environment-setup_en.md#2-python-and-the-virtual-environment).

---

## 6. Network and ports

### 6.1 Ports

| Port | Protocol | Purpose | Exposure |
|---|---|---|---|
| 6100 | TCP/HTTP | Web console, mobile API, health check `/api/health` | LAN; public only through the reverse proxy |
| 6101 | TCP/HTTP | Local backend inside the edge container (`CAOS_WEB_PORT=6101` in compose) | Host/container network only |
| 443 | TCP/HTTPS | Public entry point | Public, listened on by the reverse proxy |
| 80 | TCP/HTTP | Redirect to HTTPS (optional) | Public |
| 3306 | TCP/MySQL | Cloud database | **Container network or localhost only, never published publicly** |
| 22 | TCP/SSH | Operations | Restrict source IPs as needed |
| 8080 | TCP/HTTP | Terminal deployment mode `:8080/setup` (planned, not enabled in this version) | Temporarily during deployment only |
| 123 | UDP/NTP | Time sync | Outbound |
| Serial `COMx` / `/dev/ttyUSB*` | RS-232/485 | Relay, X2000 module | Local, no network |

### 6.2 Network requirements

- Edge to cloud: outbound to `6100` (HTTP) or `443` (HTTPS). Offline deployments can skip the sync endpoint and keep events in the local outbox.
- Cloud to edge: camera snapshot preview and "apply camera position" are **cloud-initiated connections to the edge**, so the cloud must be able to route to the edge (same subnet, leased line, VPN or tunnel). With outbound-only NAT these two features are unavailable, but local recognition and unlocking are unaffected.
- 1 Gbps is recommended on the LAN; sync events are tiny and even 4G can carry them, but first-time enrolment and bulk face-image distribution are bandwidth-bound.
- Public deployments must use HTTPS + a domain (certificate SAN must match) with HMAC/bearer authentication; plain HTTP is only acceptable on a trusted intranet.
- Give edge devices static IPs or DHCP reservations so cloud records do not drift.

---

## 7. Storage capacity estimates

The following are **estimates** for typical attendance scenarios, for disk and backup planning, not benchmark results.

| Data | Size per item | Growth assumption | Annual growth (reference) |
|---|---|---|---|
| Face template | 2–4 KB (encrypted) | 1 per person | About 2–4 MB per 1,000 people |
| Person photo | 0.2–0.6 MB | 1–2 per person | About 0.2–1.2 GB per 1,000 people |
| Attendance/access event | 0.5–1 KB | 2 per person per day | About 0.4–0.7 GB per 1,000 people |
| Recognition snapshot | 0.1–0.3 MB each | 1 per recognition (if retention is on) | About 73–219 GB for 1,000 people × 2,000 recognitions/day |
| Runtime logs | 1–20 MB/day | No automatic rotation | 0.4–7 GB |

Conclusion:

- **Snapshots dominate storage growth.** With retention enabled you must use object storage (S3/R2/OSS) or set a retention window; otherwise a 100 GB disk fills within months.
- `logs/` has no built-in rotation today; production should use `logrotate`, a Windows scheduled task or a monitoring script, keeping 30–90 days.
- Size backups as "database + face images + configuration" with twice the space, and never keep backups on the same disk as primary data.

---

## 8. Sizing by scale (reference)

| Scale | People | Edges | Cloud | Edge | Notes |
|---|---|---|---|---|---|
| Single-door pilot | ≤ 200 | 1 | Can be omitted (same host) | 4 cores / 8 GB / 64 GB | `cloud,edge` on one host, SQLite is enough |
| Small campus | ≤ 1,000 | 2–4 | 2 cores / 4 GB / 40 GB | 4 cores / 4 GB / 32 GB | Give the cloud its own machine + MySQL |
| Medium campus | 1,000–5,000 | 5–20 | 4 cores / 8 GB / 100 GB SSD | 4 cores / 8 GB / 128 GB | SSD in the cloud, images in object storage |
| Multi-site | 5,000+ | 1–N per site | 8 cores / 16 GB / 200 GB+ | 4 cores / 8 GB / 128 GB | Deploy the cloud separately; edges only recognise and cache |

These are **planning starting points**: before real go-live, run a load test against actual concurrency (simultaneous recognitions, admin sessions, sync frequency) and then decide whether to add cores or memory. Edge figures assume x86; on ARM boards align with tiers B/C in section 4 (4 GB / 8 GB) and prefer 8 GB.

---

## 9. Trade-offs below the recommended configuration

| Limitation | What still works | What you lose |
|---|---|---|
| 2 cores / 2 GB | Demo animation, simulated relays, single-user console | Real face model loading is tight and may OOM; no multi-modal concurrency |
| Edge with only 4 GB | One camera, 720P, face modality only | Cannot run a browser/admin console for troubleshooting simultaneously; multi-frame liveness is slower |
| HDD / SD card | Runs | Slow startup and model loading; SD cards wear out and log writes shorten their life |
| No touch screen | Full build with mouse/keyboard; pure build shows results only | Cannot operate the admin console on site by tap |
| No public network / domain | LAN HTTP, offline outbox | No PWA install, Mini Program or remote management |
| No GPU | Normal operation | High CPU usage and CPU-bound recognition cadence; fewer concurrent people |
| No UPS | Runs | A sudden power cut may lose the last uncommitted event; not advised for attendance sites |

---

## 10. Pre-launch self-check

```bash
# Deployment configuration consistency (services / public HTTPS / sync endpoint)
python deployment.py

# Pre-start checks (dependencies, directories, ports, models)
python deploy/start.py --check

# Dependency and source health
python -m pip check
python -m compileall -q .
python -m pytest -q

# Web health check
curl http://127.0.0.1:6100/api/health

# Container configuration validation
docker compose config
```

On site also confirm:

- System time is NTP-synchronised with the `Asia/Shanghai` time zone;
- The camera enumerates and the image is not the demo animation (`camera_mode=live`);
- The relay has been accepted with a real lock for lock/unlock, and door sensor and exit button report correctly;
- Free disk space is ≥ 30%, and logs have a rotation or cleanup plan;
- The backup directory is writable and a restore drill has been performed;
- Default token, HMAC secret and admin PIN have been replaced, and the template encryption key is configured.

---

## 11. Related documents

- [Environment Setup and Configuration](environment-setup_en.md)
- [Deployment Services and File Layout](deployment-modes_en.md)
- [From-scratch Deployment and Usage Guide](beginner-deployment-and-usage-guide_en.md)
- [Terminal Deployment Guide](terminal-deployment_en.md)
- [Docker and CI/CD](docker-cicd_en.md)
- [Hardware Design Notes](hardware-design_en.md)
- [Raspberry Pi all-in-one deployment](../deploy/pi/README_en.md)

---

## 12. Change log

- 2026-12-08: first version, with minimum and recommended configurations for the `cloud` / `edge` / `cloud,edge` roles, plus software versions, ports, capacity estimates and sizing by scale.
- 2026-12-08: added section 4 "Single-board computers and embedded devices", covering Raspberry Pi, Orange Pi, Banana Pi/Radxa/Khadas, Jetson, x86 mini PCs and domestic platforms, with A–E performance tiers and an on-board acceptance checklist; clarified that ESP32/STM32 class MCUs and Android tablets cannot act as edge terminals.
