# Deployment Services and File Layout

This is the single entry point for deployment documentation. The old `topology = integrated/separated` switch is deprecated and no longer controls startup; only this matters now:

```ini
[Deployment]
services = cloud,edge
```

- `cloud`: global backend, primary database, sync receiver, auditing; no terminal UI.
- `edge`: terminal UI + local backend + local database + camera; can run offline on its own.
- `cloud,edge`: one machine acting as both.
- There is always exactly one global cloud, and it can serve multiple edges.

Hardware, OS, port and capacity baselines per role are in [Deployment Hardware and Software Requirements](deployment-requirements_en.md).

[**简体中文**](deployment-modes.md) | [**English**](deployment-modes_en.md)

---

## 1. The four deployments

### 1.1 Cloud only

```ini
[Deployment]
services = cloud
```

```bash
python deploy/launch.py
```

- Processes: B (web backend) only, no Qt UI.
- Can: log into the console, browse the global face database, receive edge events, send commands, audit.
- Cannot: capture locally, recognise, unlock doors.
- Data: the cloud database and object storage hold the global view; with no edge attached the database is empty unless you import data.
- Fits: data-centre servers, cloud hosts.

### 1.2 Edge only

```ini
[Deployment]
services = edge

[Cloud]
enabled = false

[Sync]
endpoint =
```

- Processes: A (terminal UI) + B (local backend).
- Can: full local CRUD of the face database, recognition, unlock, attendance; works without network.
- Data: the local SQLite database and local image directory are authoritative.
- Fits: single-point access control, temporary sites, offline environments.

If `[Cloud] enabled=true` and `[Sync] endpoint` is set, this becomes "edge + remote cloud": it still runs from the local database when offline, and events queue in the outbox.

### 1.3 Edge + cloud (same host)

```ini
[Deployment]
services = cloud,edge

[Cloud]
enabled = false

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
```

- Processes: A + B, sharing a single database.
- The cloud role is the local B; admin pages reach edge capabilities over loopback.
- There is no half-online state of "cloud online, edge offline".
- Fits: all-in-one machines, PoCs, sites without a dedicated server.

### 1.4 Edge + cloud + extra edge (mixed)

Main machine:

```ini
[Deployment]
services = cloud,edge
```

Extra edges (the same on each one):

```ini
[Deployment]
services = edge

[Cloud]
enabled = true

[Sync]
endpoint = https://guard.example.com/api/sync/events
secret = the same HMAC secret
```

- The main machine is both the edge at its own door and the global cloud.
- Each extra edge keeps its own local database, can unlock offline, and re-uploads after recovery.
- There is exactly one global cloud; never set `services=cloud` on several machines.
- Every extra edge must have a unique `device_id`.

For an extra edge, `[Cloud] enabled=true` only means "connect to a remote cloud" and does not switch to MySQL by itself: without a `[MySQL] Password` it still uses local SQLite. Only a pure cloud deployment that needs the large MySQL database configures the `[MySQL]` password; you can also force the choice with `[Cloud] FaceStore=local|cloud`. The edge derives its write-proxy and reconciliation addresses from `[Sync] endpoint` first, so as long as the endpoint points at the main machine you do not need to fill in `[Cloud] host` separately.

---

## 2. File layout

There is one codebase; it does not fork by role. Keeping the full repository on disk is recommended:

```text
CaosBioGuard/
├─ deploy/
│  ├─ launch.py              shared entry point for all roles
│  ├─ start.py               preflight + one-click start
│  ├─ pi/                    edge start/stop/wake scripts
│  ├─ Dockerfile.web         cloud container
│  └─ Dockerfile.edge        edge container
├─ sideUI/
│  ├─ terminal/              production UI (edge only)
│  └─ kiosk/                 demo UI (edge only, feature-frozen)
├─ web_admin/                cloud backend + edge local backend (shared)
├─ biometrics/               face/multi-modal, sync protocol (shared)
├─ managers.py               data layer, cloud-edge read/write proxy (shared)
├─ runtime_lock.py           single-instance lock (used automatically by launch.py)
├─ deployment.py             service composition validation
├─ models/                   face models (same version on both sides)
├─ notify/ registry/ agent_tools/   backend dependencies
├─ requirements/             dependency lists
├─ dd/                       runtime data: unique per machine
├─ logs/                     runtime logs: unique per machine
├─ edge.ini / cloud.ini       runtime config: unique per machine (no edge.ini on pure cloud)
└─ docs/ tests/              optional per deployment
```

### 2.1 How to get the code in each scenario

**Clone the whole repository by default** — do not hand-pick files by role. Every machine runs the same source and `[Deployment] services` decides which processes start; a missing template or module usually only surfaces as a runtime error.

```bash
git clone <repo-url> CaosBioGuard
cd CaosBioGuard
bash deploy/install.sh --deps    # one-stop for Debian/Ubuntu; other distros see section 3.4 of the guide
python deploy/start.py --check
```

Only trim the tree when building container images and size is a hard constraint; use `deploy/Dockerfile.web` and `deploy/Dockerfile.edge` as the authoritative boundaries, and never delete directories from a full checkout by hand.

### 2.2 Things that must never be shared

- `dd/`: per-machine database, outbox and cache.
- `logs/`: each machine writes its own.
- `edge.ini` and `cloud.ini`: per-machine role, endpoint, secrets and device ID (keep `edge.ini` out of a pure cloud directory so `node_config_path()` reads `cloud.ini`).
- `models/`: copying the same version is fine, but never load them from a network share.

---

## 3. Starting and stopping

```bash
# Start according to services (recommended)
python deploy/launch.py

# Force backend only (compatible with older scripts)
python deploy/launch.py --ui web

# Headless edge diagnostics: UI only, no backend
python deploy/launch.py --no-web
```

### 3.1 Confirming what this machine is actually running

```bash
# 1. Static config: read [Deployment] services from node_config_path() (edge.ini if present, else cloud.ini)
python deployment.py

# 2. Runtime: the backend reports its services
curl -s http://127.0.0.1:6100/api/health
# {"ok":true,"service":"caos-web-admin","version":"...","services":["cloud","edge"]}

# 3. Launcher log
grep '\[launch\]' logs/launcher.log | tail -1
# [launch] root=... services=cloud,edge ui=terminal port=6100
```

All three must agree for the machine to really be running that role. `deployment.py` only reads configuration; `/api/health` reflects the live process.

Which UI was started:

- `ui=terminal`: production terminal, A + B;
- `ui=kiosk`: demo shell, A + B;
- no `ui=` in the log: no UI started, only backend B.

Edge machines:

```bash
bash deploy/pi/run_all.sh     # start
bash deploy/pi/stop_all.sh    # stop
bash deploy/pi/wake.sh        # clear the crash breaker and restart
```

Cloud machines should use systemd or a container supervisor. For a pure cloud deployment, hosting the web backend directly is cleanest; `launch.py` now also supervises the backend without exiting, but the extra parent process adds nothing:

```ini
[Service]
WorkingDirectory=/opt/CaosBioGuard
Environment=FLASK_ENV=production
Environment=FLASK_PORT=6100
ExecStart=/opt/CaosBioGuard/.venv/bin/python -m web_admin.app
Restart=always
```

With `services=cloud`, `launch.py` keeps supervising the backend until you press Ctrl+C or terminate it, which is convenient for foreground trials. For long-running services, still prefer the systemd unit above to host `web_admin.app` directly. With `services=cloud,edge`, the parent supervises both UI and backend.

---

## 4. Data and storage boundaries

- Cloud: global person view, event aggregation, conflict auditing, object-storage credentials.
- Edge: local person database, templates, image cache, outbox.
- Both sides can write; non-conflicting fields merge automatically, and same-field conflicts go to `conflict_audit` for human adjudication.
- The cloud never edits edge files directly; cross-side actions go through `sync_commands`, which edges execute and then acknowledge.
- Only one face-image bucket is active at a time; switching buckets follows "pre-configure → copy → verify → flip".

---

## 5. Migrating old configuration

The old setting:

```ini
[Deployment]
topology = integrated
```

no longer has any effect. The launcher reads only `services`; without `services` it falls back to the compatible "UI + local backend" mode.

Add one line manually:

```ini
[Deployment]
services = cloud,edge
```

then run the validation:

```bash
python deployment.py
```

The output shows `services`, capabilities, warnings and errors; exit code 0 means no blocking errors.
