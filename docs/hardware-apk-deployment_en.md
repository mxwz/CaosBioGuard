# Hardware Selection, Assembly, Deployment and APK Plan

This document covers general selection, wiring, deployment and the APK route for future CaosBioGuard access terminals, edge hosts, servers and phones. Specific brands/models should be re-checked against budget, door type and installation environment before purchase.

[**简体中文**](hardware-apk-deployment.md) | [**English**](hardware-apk-deployment_en.md)

## 1. Overall architecture

The recommended structure is "edge recognition + local/cloud management + multi-client access":

1. The edge access terminal handles capture, liveness, template matching, lock control and offline caching.
2. A local server or web container handles management, audit, records, template versions and device status.
3. Phone/PWA/Mini Program handles user self-service, administrator approval and remote viewing.
4. Public mode is protected by HTTPS, security groups, tokens, HMAC and an optional IP allowlist.
5. In offline mode the edge keeps working and syncs through the outbox once the network returns.

## 2. Edge host selection

### Option A: x86 mini PC — best software compatibility today

Suits: Windows 10/11, PySide6, cameras, PyInstaller, fast validation.

Suggested configuration:

- CPU: Intel N100/N150 or newer x86 processor
- Memory: 8 GB minimum
- Storage: 128 GB SSD
- Ports: USB, HDMI, RJ45, ideally RS485/serial
- OS: Windows 10/11 or Linux x64

Advantages: PySide6, InsightFace, cameras and packaging are easiest to reuse.

### Option B: RK3588 ARM edge host — recommended for volume hardware

Suits: Android/Linux ARM64, NPU, low-power access terminals.

Suggested configuration:

- CPU: RK3588/RK3588S
- Memory: 4–8 GB
- Storage: 32–128 GB eMMC/SSD
- OS: Ubuntu ARM64, Android, Buildroot or a vendor BSP
- Ports: MIPI/USB cameras, GPIO, UART, RS485, relay interfaces

Advantages: strong hardware expansion and NPU capability, well suited to the final device; the downside is more work on OS adaptation and SDK bridging.

### Option C: RK3566/RK3568 — lower tier

Suits: single-modality or few-modality, lightweight access control.

Suggested configuration:

- Memory: 2–4 GB
- Storage: 16–64 GB
- Suitable for lightweight models, vendor SDKs, local caching and a basic UI

Do not run full multi-modal, MySQL and heavy face models together on a 2 GB device.

## 3. Cameras and liveness hardware

### Development phase

- An ordinary 1080P USB UVC camera is enough.

### Production phase

Choose by security level:

1. RGB camera: lowest cost, relies on software PAD.
2. RGB + NIR binocular: stronger resistance to photo and screen attacks.
3. RGB + depth/3D structured light/ToF: for high security levels.
4. Access camera with a vendor liveness SDK: outputs liveness results and templates directly.

Software heuristic liveness cannot replace dedicated PAD, binocular or 3D anti-spoofing hardware.

## 4. Locks and actuators

### Magnetic lock

Suits offices, residential unit doors, fire doors and similar.

Characteristics:

- Locked when powered, released when power is cut;
- High stability, simple door adaptation;
- Requires door sensors, a UPS and a fire-linkage strategy.

### Electric bolt lock

Suits glass doors, double doors and scenarios needing a concealed lock body.

### Electric strike

Suits some wooden and metal doors; the door body and mechanism must be checked.

### Relay

Choose a serial, network or GPIO relay with optocoupler isolation and dry-contact output. Requirements:

- Supports open and close commands;
- Supports status feedback;
- Supports automatic re-lock;
- Matches lock voltage and current;
- Can retry and alarm on failure.

## 5. Other essential hardware

| Hardware | Purpose |
|---|---|
| Door sensor | Detects whether the door is closed or forced open |
| Exit button | Lets people inside leave lawfully |
| External card reader | Card, Wiegand or other backup identification |
| Alarm | Alerts on forced entry, re-lock failure, device tampering |
| Tamper switch | Triggers an alert when the enclosure is opened |
| UPS/backup power | Records events and applies safety policy during a power cut |
| Touch screen enclosure | 8/10-inch metal access terminal enclosure, wall-mounted or flush |

## 6. Recommended wiring logic

Typical connections:

1. The edge host connects the camera over USB.
2. The host connects the relay over UART/RS485/network.
3. The relay dry contact controls lock power.
4. The door sensor signal goes to GPIO, a serial IO module or a controller input.
5. The exit button goes to a controller input.
6. The alarm goes to the relay or a dedicated alarm output.
7. The external card reader connects over Wiegand, RS485 or network.
8. Keep all low-voltage control cabling separate from mains wiring, and label terminal numbers.

Safety requirements:

- The software uses a simulated relay by default; verify commands and wiring before switching to real hardware.
- Disconnect the lock or use a test supply for the first test to avoid unintended actuation.
- Set the automatic re-lock time according to the door and traffic speed.
- The power-failure strategy must be explicit: fire scenarios usually require fail-safe release, while high-security scenarios may need backup power to stay locked.

## 7. Server sizing

### 2C2G server

Can run:

- The web admin console;
- Docker containers;
- A lightweight database;
- Device status and record sync;
- A reverse proxy.

Do not build heavy models, run Docker builds or do full face inference on such a server. Recommended:

- The edge performs recognition;
- The server only manages and stores;
- Restrict MySQL to the container network;
- Add swap;
- Back up `dd/`, the template store and configuration regularly.

### Recommended server

- 4C8G minimum
- 40 GB SSD
- Docker support
- Configurable HTTPS reverse proxy
- Security groups open only the necessary ports

## 8. Ports and network

Default web port:

- `6100`

Changeable as needed. For public deployments:

- Use 443 for HTTPS;
- Reverse proxy to internal `127.0.0.1:6100`;
- Never expose MySQL publicly;
- Optional IP allowlist;
- Cloud security groups take priority over in-application restrictions.

## 9. APK plan

PySide6 cannot produce an Android APK directly. The first version wraps the existing mobile web pages with Capacitor, using the existing Flask web API for capture, queries, enrolment and access operations, with no vendor native SDK inside the app.

### Engineering parameters in use

- App name: `CaosBioGuard`
- Package name: `com.mxwz.caosbioguard`
- Capacitor project directory: `mobile/capacitor`
- Web assets directory: `mobile/capacitor/www`
- Android project directory: `mobile/capacitor/android`
- Minimum Android version: API 24 (Android 7.0)
- Target/compile SDK: API 36
- First-version permissions: `INTERNET`, `CAMERA`
- Default API address: `http://192.168.2.107:6100`, changeable in the in-app "Server settings"

### Required environment

- Node.js / npm
- JDK 21 (Capacitor 8 Android builds require source/target 21; JDK 17 fails with "invalid source release: 21")
- Android command-line tools
- Android SDK Platform 36
- Android SDK Build Tools 36.0.0; the first build automatically installs Build Tools 35.0.0 as required by the project
- Platform Tools
- Gradle Wrapper (no separate Gradle install needed)

A debug APK can be built from the command line without installing Android Studio.

### Command-line build steps

From the project root in PowerShell, set the environment variables:

```powershell
$env:JAVA_HOME = "$env:USERPROFILE\Java\jdk-21.0.13+9"
$env:ANDROID_HOME = "$env:USERPROFILE\Android\Sdk"
$env:ANDROID_SDK_ROOT = "$env:USERPROFILE\Android\Sdk"
```

Sync web assets and build:

```powershell
Set-Location "mobile\capacitor"
npm run cap:sync
Set-Location "android"
.\gradlew.bat assembleDebug --no-daemon
```

Gradle's direct output:

```text
mobile/capacitor/android/app/build/outputs/apk/debug/app-debug.apk
```

The current delivered copy is at:

```text
mobile/capacitor/dist/CaosBioGuard-debug.apk
```

### Debug build boundaries

1. The debug build uses a debug signature and is for internal testing only, never for release.
2. The first version permits plaintext HTTP on the LAN; a public release must switch to HTTPS and tighten cleartext configuration.
3. The app only calls the server web API; Baidu, Tencent, Alibaba and Huawei on-device SDKs are not included.
4. Real-device results for camera, microphone, file capture and access operations still require acceptance against a reachable server.
5. Formal distribution also needs a release signing key, version strategy, server domain, certificate and privacy compliance review.

Kivy or BeeWare cannot reuse the existing PySide6 UI and would require a rewrite, so they are a fallback only, not the recommended route.

## 10. Acceptance checklist

Hardware acceptance should confirm:

- Camera, touch screen and edge host run stably over time;
- Liveness and recognition results are auditable;
- Relay unlock, automatic re-lock and re-lock failure alarms work;
- Door sensor, exit button, external card reader and alarm all work;
- Offline mode keeps recognising and caching events;
- Sync after recovery has no duplicates or losses;
- Administrator lockout, template rollback and de-registration sealing work;
- The device recovers after power loss, restart, network loss and serial disconnection;
- All real secrets are injected from environment variables or local secure configuration.
