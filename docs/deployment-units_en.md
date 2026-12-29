# Edge UI Editions and Runtime Boundaries

> Deployment topology, service composition, file layout and the four deployment scenarios follow [`deployment-modes_en.md`](deployment-modes_en.md). This document covers only the two edge Qt UI editions and their boundary with the backend.

[**简体中文**](deployment-units.md) | [**English**](deployment-units_en.md)

---

## 1. Edge UI: production and demo editions

There are two edge Qt interfaces, and **only the production edition starts by default**. The browser admin console is shared by both; each edge "Parameters" page is implemented separately, so features drift apart.

### 1.1 Production `terminal` (default)

- Path: `sideUI/terminal/`
- Position: production access/attendance terminal; narrow flow, fast startup, clean exit.
- Default configuration: `[UI] app = terminal`, or launching without `--ui`.
- Its admin page has newer capabilities, such as the camera position dropdown, live preview and apply-immediately.
- Recommendation: use only this edition on production devices.

Start:

```bash
cd /home/pi/venvs
DISPLAY=:0 XAUTHORITY=/home/pi/.Xauthority \
  setsid nohup python deploy/launch.py >> logs/launcher.log 2>&1 < /dev/null &
```

### 1.2 Demo `kiosk` (legacy)

- Path: `sideUI/kiosk/`
- Position: the early Raspberry Pi access demo, with PIN unlock, layout selection and a multi-modal workbench.
- Camera: **defaults to `[Kiosk] camera_mode = demo`**, i.e. it plays the built-in animation at startup and opens no real device; the parameters page can enumerate real positions via "Detect positions", but the first dropdown item is always "Demo (built-in animation)" and is selected by default. The separate "Switch (this run only)" button restarts only this process's capture thread and **does not write `edge.ini`/`cloud.ini`**. When the cloud pushes "apply position" with a real position it sets `camera_mode` to `live` and switches immediately (a persistent intent).
- Outward channels match `terminal`: after startup it also publishes `dd/live/active.jpg` (cloud read-only preview) and runs the local IPC in `dd/live/ipc.json`. So the cloud's "apply position" works for both editions with a definite acknowledgement; demo mode only writes `mode: demo` into `active.json` and no image, so the cloud shows "demo" and never mistakes the animation for a live picture.
- Status: **kept for compatibility, no new features**. New work goes into `terminal` only, so the two interfaces stop drifting further.

Start temporarily:

```bash
python deploy/launch.py --ui kiosk
```

Or change `edge.ini`:

```ini
[UI]
app = kiosk
```

Restart `launch.py` to apply. Not recommended for production.

### 1.3 Boundary between the two UIs

- Both share one backend, database, sync protocol and models; they are not two products.
- The edge "Parameters" pages share no code, so "new in one, missing in the other" happens.
- Going forward: `kiosk` receives security fixes only, no new features; devices needing long-term support move to `terminal`.
- If `kiosk` must be kept, extract device parameters into shared components or make it read-only, so one setting is never written from two places.

---

## 2. Process boundaries

`launch.py` is the parent process; functionally there are two separate processes:

- A: the Qt terminal UI (started only for the `edge` service).
- B: the web backend (needed by both `cloud` and `edge`; on `edge`, B serves the local database, on `cloud` the global one).

`services=cloud` starts B only; `services=edge` starts A + B; `services=cloud,edge` starts A + B with the cloud role served by the local B.

`--no-web` starts A only, for headless diagnostics, not a production shape.

---

## 3. Addresses and networking

- `[Sync] endpoint` accepts IPs and domains: `http://192.168.1.20:6100/...` and `https://guard.example.com/...` both work.
- For public access prefer a domain + TLS; using a bare public IP with HTTPS hits certificate SAN mismatch, so a reverse proxy or domain is usually required.
- HTTP is acceptable on a trusted intranet; anything across the public network must use HTTPS + HMAC.
- Sync is edge-initiated outbound to the cloud; camera snapshots/applying a position are currently cloud-initiated connections to the edge, so the cloud must be able to route to the edge (public IP or a tunnel).
- Camera position switching has no offline fallback: the edge backend must reach the edge UI's local IPC to execute. When the UI is offline the API returns 409 without changing configuration, and the cloud console says "edge UI offline, apply rejected".

---

## 4. Role of object storage

- Stores face images, ID photos and raw snapshots for console display, re-enrolment, cross-terminal sharing and disaster recovery.
- Not a runtime dependency of the recognition path: when offline or the bucket is unreachable, the edge still recognises and unlocks using local feature vectors.
- Only one active bucket at a time; switching follows "pre-configure → copy → verify → flip" and should not overlap with deployment changes.
- Single-machine deployments can skip the bucket and keep images in a local directory.

---

## 5. Change log

- 2026-12-07: deployment topology content moved to `deployment-modes.md`; this document keeps only the `terminal` / `kiosk` positioning, switching and runtime boundaries.
