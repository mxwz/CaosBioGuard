# Run Flow and Mode Switching

> Historical reference: deployment is now controlled by `[Deployment] services`. For beginner deployment, the four scenarios and FAQs see the
> [From-scratch Deployment and Usage Guide](beginner-deployment-and-usage-guide_en.md); this document keeps only the legacy commands and environment-preparation snippets.

[**简体中文**](run-modes.md) | [**English**](run-modes_en.md)

## 1. First-time environment preparation

Run these from the project root.

### Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements/requirements-edge.txt
```

Extra dependencies for the web backend:

```powershell
pip install -r requirements/requirements-web.txt
```

Verify:

```powershell
python -m pytest -q
python deployment.py
```

### Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements/requirements-edge.txt
python -m pytest -q
python deployment.py
```

## 2. Source run entry points

### 2.1 Edge kiosk

```powershell
python -m sideUI.kiosk.app
```

Responsibilities: camera capture, face/multi-modal recognition, liveness detection, local template store, event recording, hardware relay control.

### 2.2 Web backend

Development mode:

```powershell
$env:FLASK_ENV='development'
$env:FLASK_PORT='6100'
python -m web_admin.app
```

Production mode:

```powershell
$env:FLASK_ENV='production'
$env:FLASK_PORT='6100'
python -m web_admin.app
```

Production mode uses Waitress; public deployments still need Nginx/Caddy/Traefik to terminate HTTPS.

### 2.3 PWA mobile client

1. Start the web backend.
2. Open `http://<edge-host-ip>:6100/mobile/` in a browser.
3. Use the browser menu and choose "Add to Home screen".

### 2.4 WeChat Mini Program

1. Open `mobile/miniprogram/` in WeChat DevTools.
2. Configure the API address in `mobile/miniprogram/utils/api.js`.
3. Publishing to real devices requires an AppID, an HTTPS domain and legal server domains.

## 3. Deployment combinations by [Deployment] services

### Mode A: offline + LAN + integrated edge service

Configuration:

```ini
[General]
networkmode=offline

[Deployment]
operation_mode=offline
network_scope=lan
services=cloud,edge

[Cloud]
enabled=false

[Hardware]
enabled=true
mode=simulator
```

Run:

```powershell
python -m sideUI.kiosk.app
```

Flow: local capture → local quality gating → local model/SDK template matching → local event store → relay unlock. Works without network; events go to the outbox.

### Mode B: offline + LAN + split edge service

```ini
[General]
networkmode=offline

[Deployment]
operation_mode=offline
network_scope=lan
services=edge

[Cloud]
enabled=true

[Sync]
endpoint=https://center.example.com/api/sync/events
secret=long-hmac-secret
```

Run:

```powershell
python -m sideUI.kiosk.app
```

Flow: the edge keeps recognising from its local cache; events are written to the outbox while offline; once the network returns they are re-uploaded to the central service with HMAC, idempotency keys and retry policy.

### Mode C: online + LAN + integrated

```ini
[General]
networkmode=online

[Deployment]
operation_mode=online
network_scope=lan
services=cloud,edge

[Cloud]
enabled=false
```

Run:

```powershell
python -m sideUI.kiosk.app
$env:FLASK_ENV='production'; python -m web_admin.app
```

Suited to same-host web management, LAN PWA and small single-site deployments.

### Mode D: online + LAN + split

```ini
[General]
networkmode=online

[Deployment]
operation_mode=online
network_scope=lan
services=edge

[Cloud]
enabled=true

[Sync]
endpoint=http://center.lan:6100/api/sync/events
secret=long-hmac-secret
```

Run:

1. Start the web backend and database on the central server.
2. Start the kiosk on each edge terminal.
3. Edges sync templates and events over the intranet.

### Mode E: online + public network + split

```ini
[General]
networkmode=online

[Deployment]
operation_mode=online
network_scope=public
services=edge
public_base_url=https://guard.example.com

[WebAdmin]
protocol=https
cors_origins=https://app.example.com

[Cloud]
enabled=true

[Sync]
endpoint=https://guard.example.com/api/sync/events
secret=long-hmac-secret
```

Run:

1. The central service listens on an internal port, for example `127.0.0.1:6100`.
2. The reverse proxy holds the HTTPS certificate and forwards to the web service.
3. Edge kiosks start and keep their local caches.
4. The PWA/Mini Program are accessed over HTTPS.

## 4. Running with Docker

```bash
cp .env.example .env
# Fill in the MySQL password, Fernet key, token, HMAC secret and CAOS_CLOUD_ID
docker compose up -d --build web
```

> **Docker is unverified and NOT recommended (since v0.10.39-dev)**: use **source deployment** for every role including the central web server (see [Beginner Guide](beginner-deployment-and-usage-guide_en.md) and [Agent Deployment](agent-deployment_en.md)). The legacy container entrypoint generates a single ini at `/data/cloud.ini` (not `/data/config.ini`) and has not been aligned with the current split-ini + `CAOS_NODE_SERVICES` mechanism; CI no longer pushes `caos-web:latest` and `Deploy Cloud` is disabled (CI runs tests only); legacy `:latest` images are not verified deployable artifacts. Keep the Docker paragraphs below as historical reference only.

Full commands, CI/CD and troubleshooting are in [docker-cicd_en.md](docker-cicd_en.md).

## 5. Windows packaging

### 5.1 Building the exe

```powershell
pip install -r requirements/requirements-edge.txt -r requirements/requirements-build.txt
.\packaging\build_windows.ps1 -Clean
```

Output:

```text
dist/CaosBioGuardKiosk/CaosBioGuardKiosk.exe
```

This is a PyInstaller one-directory bundle, not a single-file exe. One-directory starts faster and suits models, Qt and hardware dependencies better.

### 5.2 Inno Setup installer

Use the script that locates the compiler automatically:

```powershell
.\packaging\build_installer.ps1
```

If Inno Setup is on PATH you can also run it directly:

```powershell
ISCC packaging/windows_installer.iss
```

Output:

```text
dist/installer/CaosBioGuardKioskSetup.exe
```

The repository ships `packaging/windows_installer.iss`. If Inno Setup is not installed on this machine, only the PyInstaller directory can be produced, not the installer.

## 6. Android APK notes

The current edge client is PySide6, and PyInstaller cannot produce an APK directly. The mobile clients today are the PWA and the WeChat Mini Program.

If you need a native APK, the low-cost route is packaging the existing `mobile/` web/PWA with Capacitor.

Prerequisites:

- Node.js/npm;
- JDK 17;
- Android Studio;
- Android SDK Platform, Build-Tools and Platform-Tools;
- API base URL configured in the native shell; public networks must use HTTPS;
- A signing keystore for release builds; debug builds can produce a debug APK directly.

Typical commands:

```powershell
npm install
npx cap add android
npx cap sync
cd android
.\gradlew assembleDebug
```

The debug APK is usually at `android/app/build/outputs/apk/debug/app-debug.apk`.

### Is Kivy / BeeWare viable?

- Kivy can build APKs through Buildozer/python-for-android, but the current PySide6 UI cannot be reused and would have to be rewritten in Kivy UI; OpenCV, ONNX Runtime, camera access, ARM native dependencies and permission handling are also complicated.
- BeeWare/Briefcase/Toga can also build Android apps, but again the PySide6 UI would have to be rewritten in Toga, and the camera, access-control hardware and vision-inference ecosystem is less mature than native/Kotlin.
- PySide6 QWidget cannot run directly as a regular Android APK; Qt's official Android route suits QML/Qt Quick or C++, not packaging existing QWidget code as is.
- The recommendation for this project: use Capacitor for the mobile admin client and keep PySide6 on the edge; only if the phone must run vision models locally consider a native Kotlin + ONNX Runtime Android solution.

## 7. Post-start checks

```powershell
python deployment.py
python -m pytest -q
pip check
```

Checklist:

- Whether the model loads;
- Whether the camera and capture devices are online;
- Whether public mode uses HTTPS;
- Whether model fallback is allowed when an SDK is unavailable;
- Whether the sync endpoint and HMAC secret match;
- Whether hardware is in the correct simulator/serial mode.
