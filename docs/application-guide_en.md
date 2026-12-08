# Application Guide

[**简体中文**](application-guide.md) | [**English**](application-guide_en.md)

## 1. Product positioning

CaosBioGuard is a multi-biometric attendance and access control system for factories, campuses, communities, laboratories and small offices. It spans edge terminals, a web admin console, a PWA mobile client and a WeChat Mini Program, and supports offline local recognition, centralised online management, cloud-edge sync and hardware door-lock control.

The software currently includes 9 recognition modalities:

- Face
- Voiceprint
- Fingerprint
- Iris
- Palm print
- Vein
- Gait
- Retina
- Signature

- Face recognition is based on InsightFace/ONNX Runtime; both the local-model and vendor-SDK backends already expose software interfaces. Real device accuracy still has to be evaluated after connecting the corresponding capture hardware, vendor SDK and on-site personnel data.

## 2. Roles and permissions

| Role | Entry point | Main capabilities |
|---|---|---|
| Administrator | Kiosk admin page, web console, Mini Program admin mode | Personnel management, template enrolment, device status, record auditing, theme configuration, sync triggering, hardware health checks |
| Employee/user | Kiosk recognition page, PWA, Mini Program user mode | Identification, attendance records, own templates, own record queries |
| Edge device | Kiosk local service | Local inference, template matching, liveness detection, outbox buffering, relay control, alarm linkage |

The admin page is hidden by default and only opens after administrator verification; normal recognition, enrolment entry points and record queries never expose low-level system settings.

## 3. Edge kiosk pages

The edge uses PySide6 tabbed pages; the old stacked-dialog settings are gone.

| Tab | Page | Purpose |
|---|---|---|
| Recognition | Live face/access page | Camera preview, face box, recognition result, liveness score, unlock status |
| Enrolment | Personnel face capture | Capture faces, generate templates, write them into the local template store |
| Multi-modal | 9 biometric modalities | Inspect modality capabilities, enrol/generate multi-modal templates, view hardware recommendations |
| Records | Attendance and access events | Pass, reject, stranger, liveness, alarm and unlock records |
| Administration | Administrator page | Theme, personnel, templates, sync, device and maintenance operations |

The top bar shows engine, camera, cloud-edge status and theme switching; the navigation footer shows the device ID and version. The UI uses a dark high-tech style, and built-in themes can be switched in theme management.

## 4. Typical workflows

### 4.1 First start

1. Recreate or activate the virtual environment: `python -m venv .venv`.
2. Install dependencies: `pip install -r requirements/requirements-edge.txt`.
3. Make sure the `buffalo_l` model is present in the local model directory so startup does not download it.
4. Copy the configuration template and pick the `[Deployment]` parameters for your scenario.
5. Keep `[Hardware] mode=simulator` when no hardware is available.
6. Start the kiosk: `python -m sideUI.kiosk.app`.
7. Run `python deployment.py` to check the deployment configuration for errors.

### 4.2 Unlocking by face recognition

1. The camera captures video frames.
2. The face engine detects and aligns faces.
3. Quality gating filters blurry images, faces that are too small and excessive angles.
4. A 512-dimensional embedding is generated and matched against local templates.
5. Liveness detection returns pass or reject according to the `strict/degraded/off` policy.
6. On success an event is written and `HardwareManager.unlock()` is called.
7. The relay pulses open as configured and re-locks automatically when the duration expires.

### 4.3 Multi-modal enrolment

1. The administrator creates or selects a person.
2. Faces are captured through the camera; voiceprint, signature and similar modalities are generated on their own capture pages.
3. Fingerprint, iris, palm print, vein and retina require vendor SDKs for real hardware.
4. Templates are encrypted by the unified storage layer; a missing encryption dependency raises an explicit warning and degrades gracefully.
5. Enrolment results are written to the local repository and, in split online mode, queued in the sync outbox.

### 4.4 Working offline and recovering

- Offline, recognition, template matching, event recording and simulated/local hardware control keep working.
- Events go into the local SQLite outbox and do not depend on the central service being available.
- After the network recovers, the system re-uploads by idempotency key, so duplicate events are not stored twice.
- In split mode the central database remains authoritative; the edge only caches and re-uploads.

### 4.5 Web / PWA / Mini Program

- The web console provides personnel, multi-modal, attendance, device and mobile APIs.
- The PWA lives in `mobile/` and can be installed to a phone or desktop from the browser.
- The WeChat Mini Program lives in `mobile/miniprogram/`, with home, records, enrolment and profile pages.
- The Mini Program home page supports both administrator and user login modes.
- Publishing to real devices requires an AppID, an HTTPS domain and legal server-domain configuration.

## 5. Scenario selection

| Scenario | Recommended mode | Topology |
|---|---|---|
| Single door, single office, no network | Offline LAN | Integrated |
| Factory/campus with multiple doors, centrally managed on the intranet | Online LAN, or offline with degradation | Split |
| Remote phone access and employee self-service | Online public network | Split |
| Temporary demo or development testing | Offline LAN + simulated hardware | Integrated |
| Multiple branches and sites with unified auditing | Online public network + edge cache | Split |

## 6. Production go-live checklist

- [ ] Default web token, HMAC secret and admin PIN have been replaced.
- [ ] Public-network mode has HTTPS enabled and a CORS allowlist configured.
- [ ] `python deployment.py` reports `ok=true`.
- [ ] The full test suite passes and `pip check` reports no dependency conflicts.
- [ ] Hardware mode, serial parameters, relay commands and wiring have been verified on real devices.
- [ ] Door sensors, exit buttons, alarms, electric locks and power supply have been tested on site.
- [ ] Offline operation, sync recovery, power-cycle restart and long-running stability have been verified.
- [ ] FAR/FRR/EER and similar metrics have been evaluated with real capture devices and personnel data.
- [ ] Mini Program AppID, HTTPS domain and filing/compliance requirements have been confirmed.

## 7. Capability boundaries

- Synthetic-data verification only proves the software pipeline runs; it does not represent real hardware accuracy.
- Heuristic liveness cannot replace a dedicated PAD model or binocular/3D anti-spoofing hardware.
- The simulated relay does not produce a real unlock action; production must switch to and verify real hardware.
- Docker image builds, public certificates, real Mini Program devices and specific vendor SDKs must be accepted in their own environments.
- Work involving fire doors, high-voltage wiring and on-site installation must be carried out by qualified personnel.
