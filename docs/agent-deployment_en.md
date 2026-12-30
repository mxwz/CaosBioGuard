# CaosBioGuard Agent Deployment and Operations Manual

> Readers: AI Agents, automation scripts, remote operations assistants.
> Human deployments: see the [From-scratch Deployment and Usage Guide](beginner-deployment-and-usage-guide_en.md).
> This manual covers only the decisions, commands, acceptance and prohibitions an Agent needs; it does not repeat how to click through the UI.
>
> **Only recommended deployment path (since v0.10.39-dev)**: **source deployment**. Docker / Compose has not been kept in sync with the codebase and has not been verified in an environment here. **Never deploy production with Docker, never deploy the `ghcr.io/.../caos-web:latest` image, and never trigger the `Deploy Cloud` GitHub Actions workflow.** Note that CI has been locked down since v0.10.40-dev: it only runs tests (`packages: write` removed, automatic `latest` push disabled) and the `Deploy Cloud` workflow has been removed from `.github/workflows/` — never re-enable them.
>
> **Configuration source of truth**: runtime configuration lives in **`edge.ini`** and **`cloud.ini`** at the repository root (resolved by `config_paths.py`). **Legacy `config.ini` is deprecated and never read by the program.** Never create, overwrite or edit only `config.ini` expecting settings to take effect. If an old site only has `config.ini`, back it up first and run `python deploy/split_config.py` to split it into `edge.ini` + `cloud.ini`.

[**简体中文**](agent-deployment.md) | [**English**](agent-deployment_en.md)

---

## 0. An Agent's task boundary

An Agent may:

- Check the environment, read configuration, validate the deployment combination;
- Generate/modify `edge.ini` and/or `cloud.ini` for a role the user has confirmed (never create or edit deprecated `config.ini`);
- Install dependencies, start/stop/restart, read logs, run health checks;
- Diagnose sync, single-instance, multiple-cloud, port, model and camera problems;
- Commit code/docs when the user explicitly asks.

An Agent must not do on its own:

- Delete or overwrite `dd/`, `sideUI/face_images/`, `web_admin/uploads/`;
- Use `git reset --hard`, force-push, or overwrite the user's uncommitted changes;
- Run two instances with `services=cloud` at the same time;
- Expose `6100` directly to the public internet;
- Write secrets, passwords or tokens into Git, log bodies or the final answer;
- Change `services` based on "it looks like" before the role is confirmed;
- Deploy production via Docker / Compose or pull legacy `caos-web:latest` images for production (CI auto-push is disabled and `Deploy Cloud` has been removed from `.github/workflows/` — never re-enable them);
- Bypass application policy validation by writing directly to SQLite/MySQL to alter auth policies (e.g. inserting `voiceprint` or standalone `nfc` into `bio_auth_policies`).

When a fork needs a user decision, ask rather than guess:

1. Is this machine cloud, edge, or both?
2. Is there a second edge?
3. Is a cloud already running? If so, which is the official one?
4. Which side is authoritative: an existing local person database, or an empty cloud database?

---

## 1. Non-negotiable constraints

| Constraint | Explanation |
|---|---|
| One source tree | Never keep two code copies, "cloud edition" and "edge edition" |
| One global cloud | The whole system may have exactly one official cloud with `cloud` in `services` |
| One instance per machine | Only one `deploy/launch.py` instance per machine; a second is refused by the lock |
| One edge per machine | Do not run two edges on one machine; use several machines/VMs for several edges |
| Unique `device_id` | Every edge's `[Sync] device_id` must differ |
| Consistent secret | `[Sync] secret` must be identical on the cloud and all edges |
| Data is not shared | `dd/`, `logs/`, `edge.ini`, `cloud.ini` are per machine; never on a network share |
| Config resolution | `node_config_path()` (used by `deployment.py`, `launch.py`, `start.py`) prefers `edge.ini` when present, otherwise `cloud.ini`; on one machine both files must agree on `services` |
| Template encryption keys | On the **same machine** sharing a local SQLite store, `edge.ini` and `cloud.ini` must share one `Security.encryptionkey` (`ensure_runtime_configs` aligns them). For **cross-machine online sync**, the two machines' `encryptionkey` **may differ** (templates are decrypted locally, base64-sent, and re-encrypted by the receiver). For **whole-database file migration**, the original `encryptionkey` must be kept so stored Fernet blobs remain decryptable |
| Sync replay protection (V2 default) | Sync requests enforce HMAC V2 signatures (method, normalized path+sorted query, timestamp, body sha256) + a one-time `nonce` (atomic SQLite claim; in-window replay -> 401) + ±300 s clock window. **V1 is rejected by default** (only temporary migration on an isolated LAN with explicit `allow_legacy_signature` / `CAOS_SYNC_ALLOW_LEGACY`) |
| Device approval and headers | First-time edges must be approved in Web **Device Management** (`/device_management`). `commands` pull/ack require **approved, trusted Ed25519 device signature headers**; plain HMAC without device signature -> 403 |
| Voice = numeric challenge only | The only voice auth factor is `voice_challenge` (read a random numeric challenge). Free-reading `voiceprint` templates may only be enrolled, **never used as an auth factor, web login method, or test pre-pass** (enforced at multiple fail-closed layers) |
| No WAV import on edge | Edge voice enrollment and verification **must use live physical microphone capture; importing WAV/audio files is forbidden on the edge** (WAV import is allowed only for Web cloud enrollment). When no microphone is present, `ok=False` from probing is expected — never bypass it |
| NFC auxiliary only | NFC is a possession factor, not a biometric: it may only join an `all` policy together with a biometric factor. **Standalone NFC auth and `any` rules containing NFC are forbidden** (server-side validation) |
| Probe hardware before enrollment | Probe physical hardware (mic, camera, NFC reader, etc.) before live enrollment/verification (e.g. `/api/biometrics/factors`, requires session). Vendor modalities without live drivers must not be placed into site access policies |
| Cloud never touches edge files | Cross-side actions go through `sync_commands`, acknowledged by the edge |
| Public means HTTPS | With `network_scope=public`, `protocol=https` and `public_base_url` must use `https://` |

Only these `services` values are allowed:

```ini
services = cloud
services = edge
services = cloud,edge
```

`integrated` / `separated` / `topology` no longer control startup.

---

## 2. Look at the machine before changing configuration

### 2.1 Read version and configuration

```bash
cd <repository root>
python -c "from version import CURRENT_VERSION; print(CURRENT_VERSION)"
python deployment.py
```

`deployment.py` prints JSON:

```json
{
  "ok": true,
  "services": ["cloud", "edge"],
  "cloud_enabled": false,
  "sync_endpoint": "http://127.0.0.1:6100/api/sync/events",
  "warnings": [],
  "errors": []
}
```

How to read it:

- `ok=false`: fix `errors` first, do not start;
- `services` differs from the user's target: change `[Deployment] services`;
- `sync_endpoint` empty but `cloud_enabled=true`: incomplete configuration.

### 2.2 Read runtime state

```bash
curl -s http://127.0.0.1:6100/api/health
```

Returns:

```json
{"ok":true,"service":"caos-web-admin","services":["cloud","edge"],"cloud_id":"caos-main-01"}
```

`services` is reported by the **live process**, not read from configuration. A mismatch means configuration changed without a restart. Note: `version` comes from the environment variable `CAOS_VERSION` — for a source launch that does not inject it, `version` is `""`, which **is normal** (image builds inject `CAOS_VERSION`); check `services` and `cloud_id` for role verification. `/api/health` is login-free, whereas `/api/sync/stats` and `/api/biometrics/factors` **require a login session** — verified on bare curl: `/api/sync/stats` gets **302 -> `/login`** from the global login guard (using `-L` only lands on a 200 login HTML page, not stats data), and `/api/biometrics/factors` gets **401 JSON**. Neither exposes data; both are expected security, not faults.

### 2.3 Read the single-instance lock

```bash
cat dd/instance.json
cat dd/instance.lock    # only to confirm the byte lock; on Windows locked files read as empty
```

`dd/instance.json` holds readable holder information:

```json
{"pid": 1234, "services": "cloud,edge;device=caos-main-01", "since": "2026-12-07 10:00:00"}
```

The lock is maintained by the OS: it is released when the process exits; the `instance.lock` file is kept, and `instance.json` is deleted on a clean exit (left behind by kill/power loss and overwritten on the next start). **Never conclude "still running" from the lock file alone**; first check whether the PID in `instance.json` is alive.

### 2.4 Platform adaptation: capability, not machine name

Raspberry Pi is not a separate code branch; it is one deployment target of arm64 + Linux. An Agent must not assume "Raspberry Pi = always CSI" or "Linux = always has a desktop":

| Dimension | What to actually check |
|---|---|
| OS / architecture | `platform_utils.OS_FAMILY` / `ARCH_FAMILY` (windows/linux, x86_64/arm64) |
| Camera | `[Camera] backend=auto` probes `picamera2` and real V4L2 nodes; CSI → USB → CSI fallback |
| Display | Qt starts only with a `DISPLAY`; headless servers run backend only |
| Dependencies | aarch64 may use the system PySide6; x86_64 uses pip |
| Startup wrapper | Recommended everywhere: `deploy/start.py` (preflight then `launch.py`); Raspberry Pi desktop may also use `deploy/pi/run_all.sh` |

The business layer (`web_admin/`, `managers.py`, `biometrics/`, the sync protocol) is fully shared. `services` decides the role, independent of the operating system.

---

## 3. Role selection decision tree

```text
What does the user want?
├─ Just a central backend, no camera
│  └─ services = cloud
├─ One machine that must recognise faces + serve the console
│  └─ services = cloud,edge
├─ One machine, never networked
│  └─ services = edge, [Cloud] enabled=false
├─ Several door machines + one central backend
│  ├─ main machine: services = cloud,edge
│  └─ each door machine: services = edge, [Cloud] enabled=true
└─ Just a UI demo
   └─ For UI demo debugging: `python deploy/launch.py --ui kiosk` (production UI stays `terminal`)
```

An Agent must restate the chosen role to the user for confirmation, especially the difference between "main machine that also acts as an edge" and "extra edge".

---

## 4. Standard execution flow

### Step 1: confirm the repository and Python

```bash
pwd
python --version
python -c "import flask, cv2, cryptography, onnxruntime; print('core deps ok')"
# Only when services includes edge (Qt terminal UI): python -c "import PySide6; print('ui deps ok')"
```

When dependencies are missing, do not silently install into the system Python; confirm the virtual environment first:

```bash
# Windows
.\.venv\Scripts\python.exe --version
# Linux
.venv/bin/python --version
```

On Debian/Ubuntu the first deployment can use the repository script:

```bash
bash deploy/install.sh --deps
```

Other distributions install system libraries per section 3.1 of the guide, then:

```bash
python3 -m venv .venv
.venv/bin/python deploy/install.py --install-deps
```

### Step 2: preflight

Run the self-check first (creates/completes `edge.ini` and `cloud.ini`, never touches legacy `config.ini`):

```bash
python deploy/install.py
# Reports missing dependencies or LFS-pointer models with [!!] and exits with code 1
# (fixed the old false-positive where 131-byte pointer files were reported as models ready)
```

Configuration and role preflight:

```bash
python deployment.py            # exit 0 = ok, 1 = blocking errors; read-only against node_config_path()
python deploy/start.py --check  # exit 0 = pass, 2 = blocking error; if ini files are missing it calls ensure_runtime_configs() first, then only checks and does not start
```

**Important (avoid false assumptions)**: `deployment.py` and `start.py --check` **only check configuration consistency** (valid `services`, `Sync.endpoint`/`Sync.secret` when `Cloud.enabled=true` with `edge`, HTTPS and non-default token when `operation_mode=public`, etc.). **They do NOT probe whether ports are occupied.** Check port occupancy separately:

```bash
# Linux / Raspberry Pi
ss -lntp | grep -E ':(6100|443|8443)\b'
# Windows PowerShell
netstat -ano | findstr ":6100"
```

Judgement rules:
- `ok=false` from `deployment.py` or non-zero from `start.py --check`: fix `errors` before starting;
- `warnings`: show them to the user for confirmation (e.g. a pure edge still using the default `device_id=caos-terminal-01`, plaintext `http://` endpoint across machines) rather than ignoring them blindly.

### Step 3: change configuration (only after user confirmation)

Edit only **`edge.ini`** and/or **`cloud.ini`** in the repository root:

- Same-host `cloud,edge`: keep `[Deployment] services` identical in both files. `[Sync]` (`endpoint`, `secret`, `device_id`) appears in both files (Qt terminal and web backend each read their own file), so keep them consistent. `ensure_runtime_configs` automatically aligns `[Security] encryptionkey` on a shared-host pair — never hand-edit them to two different keys on one host.
- Pure cloud: edit `cloud.ini` (`services = cloud`) and **ensure there is no `edge.ini` in the repository root**! First run of `install.py`/`start.py` auto-creates `edge.ini` with default `services = cloud,edge`, and `node_config_path()` prefers `edge.ini` whenever it exists — a stray `edge.ini` turns a pure cloud into an edge/combined host (back up and move/delete `edge.ini`).
- Pure edge / remote-cloud edge: edit `edge.ini` primarily; if `cloud.ini` is also present (read by the local web backend launched by `launch.py`), set `cloud.ini`'s `[Deployment] services = edge` as well so roles never diverge.

Where settings live:

| Setting | File | Notes |
|---|---|---|
| `[Deployment] services`, `cloud_id`, `operation_mode`, `network_scope` | `edge.ini` (when edge is present) and `cloud.ini` (keep consistent when cloud or local backend is present) | `services` must be `cloud`, `edge`, or `cloud,edge`; `CAOS_NODE_SERVICES` overrides (injected by `launch.py` to child processes) |
| `[Cloud] enabled`, `FaceStore` | `edge.ini` (`true` to connect to a remote cloud; `false` for offline or when this host is the cloud authority) | `enabled=true` means "connect to remote cloud", not "switch to MySQL"; MySQL is chosen via `[MySQL] Password` or `[Cloud] FaceStore` |
| `[Sync] endpoint`, `secret`, `device_id` | `edge.ini` (also set `[Kiosk] device_id` to the same value) and local `cloud.ini` (cloud receiver verifies `Sync.secret` from `cloud.ini`) | `endpoint` is the full URL such as `https://cloud.example.com/api/sync/events`; `secret` must equal cloud `Sync.secret`; `device_id` unique per edge, **set in both `[Kiosk]` and `[Sync]`** (Qt reads `Kiosk`, sync reads `Sync`) |
| `[Camera] backend`, `index`, `width`, `height` | `edge.ini` | `backend = auto` probes `picamera2`/CSI then V4L2/USB |
| `[UI] app` | `edge.ini` | `terminal` for production; `kiosk` is the frozen demo UI |
| `[WebAdmin] port`, `token` | `cloud.ini` | Web admin listens on `0.0.0.0:6100` via Waitress (`launch.py` reads `port` and passes `FLASK_PORT`) |

Safe Python snippet for an Agent to edit ini (backs up first, preserves other keys via `configparser`, never prints secrets):

```python
# Run from repo root with python - ; prints only non-sensitive keys
import configparser, shutil, time
from pathlib import Path
p = Path('edge.ini')
shutil.copy2(p, Path(str(p) + f'.bak.{time.strftime("%Y%m%d%H%M%S")}'))
cp = configparser.ConfigParser(interpolation=None)
cp.read(p, encoding='utf-8')
for sec in ('Deployment', 'Cloud', 'Sync'):
    if not cp.has_section(sec):
        cp.add_section(sec)
cp.set('Deployment', 'services', 'edge')
cp.set('Cloud', 'enabled', 'true')
cp.set('Sync', 'endpoint', 'https://cloud.example.com/api/sync/events')
for sec in ('Kiosk', 'Sync'):
    cp.set(sec, 'device_id', 'caos-edge-gate-01')  # keep [Kiosk] and [Sync] identical
# Set secret from user input without echoing it: cp.set('Sync', 'secret', user_secret)
with open(p, 'w', encoding='utf-8') as f:
    cp.write(f)
print('updated services=', cp.get('Deployment', 'services'), 'device_id=', cp.get('Sync', 'device_id'))
```

After editing always re-run `python deployment.py` and `python deploy/start.py --check`. **Never edit databases under `dd/` to "fix configuration".**

### Step 4: start and boot autostart (source only)

Foreground / temporary start (all platforms, runs preflight first):

```bash
python deploy/start.py
```

Raspberry Pi scripts:

```bash
bash deploy/pi/run_all.sh     # reuses an already-running instance if present, then starts
bash deploy/pi/stop_all.sh    # stops only this repo's launch processes
bash deploy/pi/wake.sh        # clears crash-breaker flag and restarts
```

Boot autostart / background persistence (**official project mechanism, no sudo, no hand-written `caos-cloud.service` needed**):

```bash
python autostart.py enable     # enable, prints JSON (e.g. {"ok": true, "method": "...", ...})
python autostart.py status     # inspect status
python autostart.py disable    # remove autostart entry
```

**Critical notes for Agents**:
1. `autostart.py` has **no argparse**: do NOT pass `--help` (it falls into the default branch and runs `status`). Only use `enable` / `disable` / `status` (no argument defaults to `status`).
2. Mechanism chosen automatically (touches only the current user's directory, normally no sudo):
   - Windows: `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\CaosBioGuard.cmd` (runs `deploy/launch.py --autostart` via `pythonw.exe`);
   - Linux labwc: marked block `# >>> Caos BioGuard autostart >>>` in `~/.config/labwc/autostart` (Raspberry Pi default — keep it enabled, do not disable or comment out CaosBioGuard autostart);
   - Other Linux desktops (XDG): `~/.config/autostart/caos-bioguard.desktop`;
   - Headless servers without desktop/labwc: `systemctl --user` user service **`caos-bioguard.service`** plus `loginctl enable-linger` (reports outcome truthfully in JSON).
3. **About `caos-cloud.service`**: the project **never auto-installs** `/etc/systemd/system/caos-cloud.service`. Only run `sudo systemctl start caos-cloud` if the user explicitly created that system unit by hand; otherwise the command will hang on sudo password prompts or fail. Prefer `autostart.py` (user-level, no sudo).
4. Stopping a running instance (distinct from disabling autostart): on Pi use `bash deploy/pi/stop_all.sh`; elsewhere read `dd/instance.json` for the PID, verify its command line belongs to this repo's `deploy/launch.py`, and terminate that PID (never `killall python`).

Initial admin password on first start (generated when `Token`/`Salt` are empty, printed once):

```bash
grep "WEB ADMIN INITIAL PASSWORD" logs/web_admin.log | tail -1
# Windows PowerShell: Select-String -Path logs\web_admin.log -Pattern "WEB ADMIN INITIAL PASSWORD" | Select-Object -Last 1
```

### Step 5: acceptance

```bash
curl -s http://127.0.0.1:6100/api/health
python deployment.py
tail -50 logs/web_admin.log
```

Check against the user's goal:

- Whether `services` is correct;
- Whether the UI started (look for `ui=` in the log);
- Camera/model/cloud lamp status;
- Whether the edge outbox is catching up;
- Whether the cloud receives events.

Initial admin password: generated randomly only when `[WebAdmin] Token/Salt` is empty on first start, logged as `WEB ADMIN INITIAL PASSWORD:`. Have the user run this **on the cloud machine** (never echo the password into chat):

```bash
grep -n "WEB ADMIN INITIAL PASSWORD" logs/web_admin.log | tail -1
# systemd: sudo journalctl -u caos-cloud --no-pager | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
# Docker: docker logs <container> 2>&1 | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

If the line is absent, `Token/Salt` already exist (migrated from an older install, so the old password still applies) or the log was cleared. Do not restart repeatedly; reset per section 5.3 of the beginner guide. With only a browser and no machine access, this version cannot retrieve the initial password.

### Step 6: report

Report using the template in section 10; never just say "done".

---

## 5. Four deployment recipes

### 5.1 Cloud only

Configuration (write to **`cloud.ini`**; if a leftover `edge.ini` exists at root, back it up and move/remove it so `node_config_path()` reads `cloud.ini`):

```ini
[Deployment]
services = cloud
cloud_id = caos-cloud-01

[Cloud]
enabled = false

[Sync]
secret = <long random string>
device_id = caos-cloud-01
```

Verify:

```bash
python deployment.py
curl -s http://127.0.0.1:6100/api/health
# services must be exactly ["cloud"]
```

Do not:

- Start a UI;
- Expect a local camera;
- Start a second `services=cloud`.

### 5.2 Edge only (offline, no remote cloud)

Write to **`edge.ini`**; if `cloud.ini` also exists in the same directory (read by the local backend), set its `[Deployment] services = edge` too:

```ini
[Deployment]
services = edge

[Cloud]
enabled = false

[Sync]
endpoint =
device_id = caos-edge-01
secret =
```

Verify:

```bash
curl -s http://127.0.0.1:6100/api/health
# ["edge"]
```

Confirm that local 6100 allows login, adding people works, and recognition still works with the network unplugged. To connect this edge to a remote cloud instead, set `[Cloud] enabled = true`, `Sync.endpoint`, matching `Sync.secret`, a unique `device_id`, and approve the device in cloud **Device Management** (see 5.4).

### 5.3 Same host

Write to **both `edge.ini` and `cloud.ini`** (at least `services` and `[Sync]` must match):

```ini
[Deployment]
services = cloud,edge
cloud_id = caos-main-01

[Cloud]
enabled = false

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
device_id = caos-main-01
secret = <long random string>
```

Verify:

```bash
curl -s http://127.0.0.1:6100/api/health
# ["cloud","edge"]
grep '\[launch\]' logs/launcher.log | tail -1
# ui=terminal
```

### 5.4 Mixed

Main machine (write to both `edge.ini` and `cloud.ini` consistently):

```ini
[Deployment]
services = cloud,edge
cloud_id = caos-cloud-01

[Cloud]
enabled = false

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
device_id = caos-main-01
secret = <S>
```

Extra edge (write to `edge.ini`; also set `services = edge` in `cloud.ini` if present; use `https://` instead of `http://` over untrusted networks):

```ini
[Deployment]
services = edge

[Cloud]
enabled = true
FaceStore = auto

[Sync]
endpoint = http://<main-machine-IP>:6100/api/sync/events
device_id = caos-edge-02
secret = <S>
```

Order: cloud first, then edges. Every edge needs a unique `device_id` and an identical `secret`. Across machines each host may keep its own `[Security] encryptionkey` for online sync. **After first contact, an administrator must approve the edge in Web **Device Management** (`/device_management`)**, otherwise command pull is rejected with 403.

Verify:

```bash
# edge
curl -s http://127.0.0.1:6100/api/health
# main machine
curl -s http://127.0.0.1:6100/api/health
# edge log
tail -50 logs/web_admin.log
```

`[Cloud] enabled=true` only means "connect to a remote cloud" and does not switch to MySQL: without `[MySQL] Password` it keeps local SQLite; write-proxy addresses are derived from `[Sync] endpoint`.

---

## 6. One-click start: worth having, but start only

### 6.1 Recommended entry point

```bash
python deploy/start.py --check   # config role, warnings and blocking errors only (exit 0 pass / 2 block; no port probing)
python deploy/start.py           # preflight + launch by services
```

It does three things:

1. Calls `ensure_runtime_configs()` (creates missing `edge.ini`/`cloud.ini` with `chmod 0o600`; never overwrites non-empty tokens/secrets) and builds `DeploymentProfile` to validate `services`;
2. Prints role, `[warn]` warnings and `[error]` errors;
3. When there are no blocking errors and `--check` is absent, calls `deploy/launch.py` (which injects `services` into children via `CAOS_NODE_SERVICES`).

It does **not**:
- Run `pip install` automatically;
- Overwrite business values in `edge.ini` / `cloud.ini` (only creates missing initial files);
- Delete databases automatically;
- Bypass the single-instance lock;
- Check whether ports such as 6100 are occupied by other processes (use `ss`/`netstat` separately).

### 6.2 Entry points per platform and service management

| Scenario | Start | Stop / autostart |
|---|---|---|
| Windows dev/single machine | `python deploy\start.py` | Foreground `Ctrl+C`; autostart via `python autostart.py enable\|status\|disable` |
| Ordinary Linux (Ubuntu/Debian etc.) | `python deploy/start.py` | Foreground `Ctrl+C`; background persistence via `.venv/bin/python autostart.py enable` (auto `systemctl --user` + linger, no sudo) |
| Raspberry Pi edge / combined | `bash deploy/pi/run_all.sh` or `python deploy/start.py` | `bash deploy/pi/stop_all.sh`; check autostart with `.venv/bin/python autostart.py status` (keep labwc autostart enabled) |
| User-created custom system systemd unit | `sudo systemctl start <unit>` (only if the user really created it, e.g. `caos-https.service` via `https_service.py` or a hand-written `caos-cloud.service`) | `sudo systemctl stop <unit>`; **`caos-cloud.service` is NOT auto-installed by this repo — never call it by default** |
| Docker / Compose | **Forbidden for deployment (unverified, unmaintained, not recommended)** | **Do not run `docker compose up`; `Deploy Cloud` is removed from workflows and automatic `latest` push is off — never re-enable them** |

Do not copy Raspberry Pi paths into ordinary x86 Linux servers: Pi is just one Linux target (`run_all.sh` handles `DISPLAY`, fcitx and libcamera); ordinary servers use `deploy/start.py` and `autostart.py`.

### 6.3 The kind of "one-click" to avoid

Do not build a black-box script that "installs dependencies + changes configuration + starts + auto-migrates data":
- Install failures get hidden;
- Configuration is rewritten silently and cannot be audited on site;
- Data migration is irreversible;
- The Agent cannot explain to the user what each step did.

One-click covers only "preflight + start + single-instance lock" (`deploy/start.py` already provides this). Installation (`deploy/install.py`) and configuration (`edge.ini` / `cloud.ini`) stay auditable.

---

## 7. Handling multiple clouds

### 7.1 First: there is no automatic election

CaosBioGuard assumes **exactly one global cloud**. It does not elect a leader, does not merge two clouds, and does not stop you from writing `services=cloud` on two machines.

The consequences of two live clouds:

- An edge's `endpoint` points at only one, so the other receives no events;
- Both keep their own person and conflict records;
- With the same `secret` everything looks "successful" while data actually forks;
- Merging afterwards can only be done offline, at high cost.

### 7.2 Detecting multiple clouds

For each candidate machine:

```bash
python deployment.py
curl -s http://127.0.0.1:6100/api/health
```

Look at:

- Whether `services` contains `cloud`;
- Whether `cloud_id` values differ;
- Which machine each edge's `[Sync] endpoint` points at.

The Agent should output a table:

| Machine | services | cloud_id | Edge endpoint points at |
|---|---|---|---|
| A | cloud,edge | caos-cloud-01 | A |
| B | cloud | caos-cloud-02 | unknown |

As soon as more than one machine contains `cloud`, start the handling flow.

### 7.3 Handling flow

1. **Choose the canonical cloud**: the one with the most complete data, a stable address, and user confirmation.
2. **Stop the non-canonical cloud**:

   ```bash
   bash deploy/pi/stop_all.sh
   # or
   # Stop according to how this host actually runs it (Pi: bash deploy/pi/stop_all.sh; foreground: Ctrl+C; verify PID from dd/instance.json belongs to this repo's launch.py before terminating)
   ```

3. **Do not delete its data**: keep `dd/` as evidence / data to merge.
4. **Point every edge's `[Sync] endpoint` at the canonical cloud**, and change `secret` to the canonical cloud's secret.
5. **Restart all edges** and confirm the outbox catches up.
6. **When old data must be merged**: stop both, back up offline, compare `sync_inbox` / `conflict_audit` / person databases, then import manually; never copy SQLite over a live database.
7. **Give the canonical cloud a unique `cloud_id`**, mark the old one retired and never start it again.

### 7.4 Hard rules for an Agent

- On finding a second `services=cloud`, first ask the user which is canonical; do not stop either on your own;
- After confirmation, stop only the non-canonical one;
- Never use the same `device_id` to "disguise two clouds as one";
- Never merge two `dd/` directories into one file directly;
- Never claim "already unified" while both still run `cloud`.

---

## 8. One edge instance per machine

### 8.1 Lock mechanism

`deploy/launch.py` acquires at startup:

```text
dd/instance.lock
```

- The first instance holds the lock;
- A second instance cannot acquire it, prints the holder information and exits with code `3`;
- The OS releases the lock when the process exits;
- The lock file remains, only recording the last PID/role/device.

Example output:

```text
[launch] a CaosBioGuard instance is already running: pid=1234 services=cloud,edge;device=caos-main-01 since=...
[launch] only one instance per machine is allowed; run stop_all/wake first, or end the old process and start again.
```

### 8.2 How to spot that two are running

**Linux:**

```bash
pgrep -af "[d]eploy/launch.py"
ss -lntp | grep 6100
cat dd/instance.json
```

**Windows:**

```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*deploy\launch.py*' }
netstat -ano | findstr :6100
Get-Content dd\instance.json
```

Two `launch.py` processes, or two terminal windows running, means duplicate instances.

### 8.3 How to recover

Prefer the project scripts:

```bash
bash deploy/pi/stop_all.sh
bash deploy/pi/wake.sh
```

Windows:

- Close the extra terminal windows;
- Or end by PID:

  ```powershell
  Stop-Process -Id <PID> -Force
  ```

Only after confirming no `launch.py`/UI process remains should you consider deleting `dd/instance.lock` and `dd/instance.json`. **Deleting the lock while the process is alive does not release the OS lock, and lets the next instance bypass the check.**

### 8.4 Why not two edge instances

One edge instance = one `dd/` + one camera + one `device_id` + one UI. Two instances would:

- Fight over the same camera;
- Fight over the same screen with two UIs;
- Write the same SQLite database from two processes;
- Duplicate events and confuse `device_id`.

For more edges: several machines/VMs, each with `services=edge` and a distinct `device_id`.

---

## 9. Sync, conflicts and cameras

### 9.1 Event sync (HMAC V2 by default)

- Edge events are written to the local database and to `dd/sync_outbox.db`; a background thread flushes with backoff + jitter and dead-letter retention;
- The cloud's `POST /api/sync/events` verifies the signature and stores idempotently by `idempotency_key` (`accepted` / `duplicates`);
- Signature defaults to **HMAC V2**: canonical 5-line material (`CAOS-SYNC-V2`, uppercase method, normalized path (percent-encoded keeping `/`) + sorted query, integer timestamp, body sha256). Both header styles are accepted equivalently: `X-Caos-*` (`X-Caos-Version: 2`, `X-Caos-Nonce`/`X-Sync-Nonce`) and `X-Sync-*` (`X-Sync-Timestamp`, `X-Sync-Version: 2`, `X-Sync-Nonce`, `X-Sync-Signature`);
- Timestamp window is ±300 s; nonces are stored in SQLite (TTL 360 s) and claimed atomically **after** signature and timestamp verification (forged requests cannot burn a legitimate nonce; nonce-store errors fail closed); **V1 is rejected by default** (only with explicit `CAOS_SYNC_ALLOW_LEGACY` or ini `allow_legacy_signature` for temporary LAN migration);
- Offline events remain in the outbox and backfill after recovery without blocking local access decisions.

Acceptance (read-only, no side effects):

```bash
# 1) [sync] stats lines in logs (e.g. [sync] {'sent': 1, 'acked': 1, 'failed': 0, 'duplicates': 0})
tail -n 100 logs/web_admin.log | grep "\[sync\]"

# 2) Read-only SQLite query of outbox backlog
python -c "import sqlite3; c=sqlite3.connect('file:dd/sync_outbox.db?mode=ro', uri=True); print(c.execute('select status, count(*) from sync_outbox group by status').fetchall())" 2>/dev/null || true

# 3) Verify auth guards reject anonymous access (expected 401)
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:6100/api/sync/stats        # expected 302 (guard redirects to /login; do NOT use -L and mistake 200 login HTML for data access)
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:6100/api/biometrics/factors # expected 401 (needs login session)
```

### 9.2 Conflict commands and device signature headers

- The cloud conflict page enqueues into `sync_commands`; the edge polls, executes and calls `ack`; only a successful ack marks the conflict `resolved`;
- **Ed25519 device signature required**: `/api/sync/commands` pull and ack (plus protected sync routes) pass through `web_admin/device_guard.py` — pull/ack must carry **approved, trusted Ed25519 private-key signature headers** (`X-Device-UID` is the identity `uid`, not `Sync.device_id`). Plain HMAC without valid device signature headers gets **403**;
- **Command ownership isolation**: an edge only receives commands addressed to its allowed device labels; if device B acks a command for C, it gets `status: 'not_found'` without altering command/conflict state.

**Never do this as an Agent**:
- **Never curl `GET /api/sync/commands`** to test connectivity: ① a bare curl without HMAC headers is first rejected by the HMAC gate with 401 (`签名校验失败`); even with valid HMAC, missing device Ed25519 signature headers returns 403 — both fire before any command is consumed; ② even with valid credentials, `take_commands()` **consumes `pending` commands into `delivered` (side effect)**, potentially starving the real edge poller! Read command states from the database/console instead.
- Do not send test `POST /api/sync/events` to a production cloud without user confirmation (it writes real events). Use `/api/health` for read-only liveness.

Preconditions: edge `Cloud.enabled=true`, network reachability to cloud, identical `Sync.secret`, clock skew within ±300 s, and device approved in cloud registry matching local `dd/identity/edge_key.pem`.

### 9.3 Cameras

- The edge terminal console is the only write path for camera position; the cloud camera page only proxies the edge's `/api/edge/cameras/*`;
- The cloud must be able to route to edge port 6100 (across NAT/untrusted networks use VPN/leased line or command queue);
- Do not treat `import cv2` succeeding as "vendor biometric module connected". Rely on hardware probing with real VID/PID or frame evidence; vendor modalities without live drivers are lab-only and must not enter site access policies.

### 9.4 Migration and backup (`deploy/migrate/` supports split ini)

Source is not data. Migrate in three layers:

1. Source: `git clone` + `git lfs pull` on the new machine (for Gitee clones remember free Gitee has no LFS downloads — pull LFS from GitHub or copy `models/` from an existing host per README Quick start). **Never copy `.venv` across OS/architecture** (rebuild via `deploy/install.sh --deps`).
2. Configuration: `deploy/migrate` now packs and restores **`edge.ini` and `cloud.ini`** (falling back to legacy `config.ini` only when neither split ini exists on source, with a restore-time hint to run `python deploy/split_config.py`). If copying by hand:
   - Moving the **same local SQLite database files** (`dd/` included): keep `edge.ini` / `cloud.ini` together and **keep the original `[Security] encryptionkey`** so stored Fernet blobs decrypt;
   - Joining an existing cloud with an **empty new local DB**: set `services`/`cloud_id`/`device_id`/`Sync.endpoint`/`Sync.secret` and let templates sync down (receiver re-encrypts with its own `encryptionkey` — cross-machine keys need not match in online sync);
   - Legacy site with only `config.ini`: back it up and run `python deploy/split_config.py` (flags `--source` / `--edge` / `--cloud` / `--force`) to produce `edge.ini` and `cloud.ini`, then verify roles before starting.
3. Data: migrate `dd/`, `sideUI/dd/`, `sideUI/face_images/` and `web_admin/uploads/` together with services stopped; for online databases use SQLite's `.backup` API (`deploy/migrate` uses `sqlite3.Connection.backup()`), never copy only the main `.db` while leaving `-wal`.

Official migration commands:

```bash
python -m deploy.migrate backup
python -m deploy.migrate inspect <package>
python -m deploy.migrate restore <package> --yes
python -m deploy.migrate restore <package> --yes --no-config
python -m deploy.migrate push user@host --apply --target-dir /home/user/CaosBioGuard
```

Behaviour and constraints (matching `deploy/migrate/core.py`):
- `push` packages locally into `migrations/*.tar.gz` first, then scp; if SSH/SCP fails the package stays in `migrations/` — return its path and the manual restore command to the user;
- Before restoring, `dd/instance.json` with a live PID is refused by default (stop the service first); a target `caos-rollback-*.tar.gz` backup is taken by default;
- Restores `edge.ini` / `cloud.ini` from the package by default; **if the target root has a stale ini that is absent from the package** (e.g. cloud-only package restored onto a former edge), it is **moved into `migrations/retired-config-*/`** (not deleted) so a leftover `edge.ini` cannot hijack `node_config_path()`. `--no-config` leaves all target ini files untouched;
- `edge.ini` / `cloud.ini` hold secrets: treat packages as sensitive, never paste package contents or secrets into chat/logs;
- The target must already run matching source code (`deploy/migrate/`). MySQL still needs `mysqldump --single-transaction` and R2/S3 separate sync.

---

### 9.5 Three standby modes, LD2410B presence radar, screen backlight and NFC sector encryption (since v0.10.40-dev)

**Standby modes (`edge.ini` → `[Terminal]`, also editable from the Qt admin console):**

| `standby_mode` | Behaviour | Gating and fallback |
| --- | --- | --- |
| `light` (default) | Light standby: dark animated light-trail screensaver (`standby_anim=1` for ~20 fps vector trails, `0` for a low-power clock), camera stays on, wakes on face or interaction | Available on any hardware; also the fallback target when deep standby has no sensor or loses connection |
| `standby` (deep standby) | Releases camera & demo stream + sets backlight to 0 / writes `bl_power=4` when `/sys/class/backlight` exists + pure `#000000` overlay with dim clock/date refreshing every 2 s; **never clocks attendance, never calls `hardware.unlock()`, never opens a door** | **Only allowed when the LD2410B serial handshake is online.** Without hardware or without `port` it degrades in memory to `light` **without modifying any ini file**; if the radar drops offline during deep standby it immediately restores camera/backlight and exits deep standby; when a person approaches it restores display and camera (**display only — never unlocks**). While `presence_is_present()` is true, activity timers are refreshed so a motionless person is not ignored |
| `off` | Always-on screen, no standby | Always selectable |

- `[Terminal]` keys: `standby_mode` (default `light`), `standby_enter_sec` (default `30`), `standby_anim` (default `1`), `backlight_enabled` (default `1`), `standby_backlight_percent` (default `20`), `deep_standby_backlight_off` (default `1`).
- In the admin console the `standby` combo item is disabled when the sensor is offline and saving `standby` without hardware is rejected without writing ini. Never add "touch screen / click mouse / press any key" strings back onto the screensaver overlay.

**LD2410B mmWave presence sensor (`edge.ini` → `[Presence]`, read-only, never auto-written to ini):**

| Key | Default | Notes |
| --- | --- | --- |
| `port` | empty (radar disabled, safe fallback to `light`) | Serial node, e.g. `/dev/serial/by-id/...` or `/dev/ttyUSB0` on Linux, `COMx` on Windows; `..` path segments are rejected |
| `type` | `ld2410` | Sensor family (`ld2410` / `ld2410b` / `mmwave`) |
| `baudrate` | `256000` | LD2410B UART runs at 256000 8N1 |
| `offline_sec` | `3.0` (1–15) | Heartbeat silence before declaring the sensor offline |
| `hold_sec` | `1.0` (0–10) | Absence debounce/hold seconds |
| `reconnect_sec` | `5.0` (2–60) | Serial reconnect interval after offline |
| `wake_max_gate` | `8` (1–8) | Maximum distance gate used for wake detection |

- **Wiring**: 5 V supply (with >200 mA peak headroom), cross TX/RX and share GND; 3.3 V TTL logic (GPIO UART or USB-to-TTL adapter such as CH340/CP2102); user must be in the `dialout` group.
- **Never seize another process's serial port**: before opening, code checks conflicts against other ini serial keys (`[NFC] uart_port`, fingerprint, X2000, etc.), validates path syntax, checks that the node exists, scans `/proc/<pid>/fd` on Linux for **other processes already holding the node open** (e.g. ADAS `car-edge.service`, GPS/4G modems, serial consoles), and uses a cross-process `flock` lock plus atomic snapshot files so Qt monitor and Web probes do not fight. If occupied, connection is refused with a clear status — **never force-open and never kill third-party processes**. After configuring `port`, click "重新检测人体传感器 / Redetect presence sensor" in the admin console to run the handshake.
- Hardware status appears in `hardware['presence_sensor']` and `hardware['backlight']` (read-only probes: never open the camera and never seize a serial port with `probe_handshake=False` / snapshot reads).

**Screen backlight (`biometrics/backlight.py`):**

- Auto-detects `/sys/class/backlight/*/brightness` and `bl_power` (`FB_BLANK_POWERDOWN=4`). `light` dims to `standby_backlight_percent`; `standby` sets brightness 0 and disables backlight power. Every wake / mode-switch / admin-entry / shutdown path calls idempotent `restore()` back to the **first saved original brightness** (never brightens beyond it).
- **Plain HDMI/USB monitors often expose no `/sys/class/backlight` node**: `probe_backlight()` then reports `supported=False, controllable=False, reason='no_backlight_device'`. This is **normal graceful degradation** (dark overlay pixels, LCD backlight still on), not a bug; switching to a MIPI DSI panel whose kernel driver exposes backlight works automatically without code changes (ensure write permission on `brightness`/`bl_power` via permissions/udev rules).

**NFC sector-key encryption (anti-UID-clone and anti-replay — still an auxiliary factor only):**

- **Hardware prerequisites**: a **PC/SC reader** (e.g. ACR122U; on Raspberry Pi/Debian install `pcscd` and Python `pyscard`) **or a PN532 UART module** (`[NFC] backend` = `auto` / `pcsc` / `pn532_uart` (env `CAOS_NFC_BACKEND`), `[NFC] uart_port` (env `CAOS_NFC_UART_PORT`), `baudrate` default `115200`), plus **MIFARE Classic S50 1K cards with 4-byte UIDs** (PN532 path explicitly accepts only 4-byte UIDs). `sector` is `1–15` (default `1`); `block` defaults to `sector*4+1` and must lie within that sector's own data blocks `sector*4`–`sector*4+2` (cross-sector block numbers are rejected; block 0 and sector trailer blocks where `block % 4 == 3` are strictly forbidden). **Driver-free USB HID keyboard readers can only type UIDs and physically cannot perform sector authentication.**
- **Sector key configuration**: environment variable `CAOS_NFC_SECTOR_KEY` (takes precedence over ini, recommended) or `[NFC] sector_key_hex` via the Web NFC admin page (12 hex chars = 6 bytes). Factory/weak keys (`FFFFFFFFFFFF`, `000000000000`, `A0A1A2A3A4A5`, `D3F7D3F7D3F7`, `B0B1B2B3B4B5`) are rejected. Optional `[NFC]` keys: `sector`, `block`, `auth_key_type` (`A`/`B`, default `A` — **keep `A`**: under NXP rules KeyB cannot authenticate whenever the trailer access bits allow reading KeyB, such as `FF 07 80`), `challenge_ttl_sec` (default `20`, range `5–60`). Treat the key as a secret: never paste it into docs, chat or commits, and leave it unconfigured on machines with no reader.
- **Security mechanics**:
  - Blank-card initialization requires explicit `init_blank_key=True` / checkbox. Order of operations: try private KeyA, then factory `FFFFFFFFFFFF` only on failure → **read the data block first**; if non-all-`00` and non-all-`FF` without `allow_overwrite=True`, return `409 data_block_not_empty` and **write zero bytes to the card** → write per-card random 16-byte `card_secret` and verify readback → upgrade trailer KeyA to the private key with fixed access bits `FF 07 80` (preserving GPB and KeyB, never touching sector 0) → re-authenticate with new KeyA and verify again. Only then is the DB template saved; DB failure surfaces an explicit retry message.
  - `card_secret` is stored **only inside the Fernet-encrypted `template` BLOB** (`tmpl.arrays['card_secret']`); it and KeyA never appear in `meta`, raw capture JSON, logs, exceptions, HTTP responses or Qt toast payloads (KeyA itself is physically non-readable on MIFARE Classic).
  - Verification uses a one-time 16-byte `nonce` + `uid` **HMAC-SHA256** challenge-response (`hmac.compare_digest`). `NfcChallengeStore` binds challenges to `subject` (wrong `subject` is rejected **without popping** the challenge so attackers cannot burn a victim's challenge; once subject and TTL match, it is popped under lock immediately regardless of HMAC outcome). `/api/biometrics/verify/mfa` ignores/rejects client-injected `nfc_live_secret` or `_live_card_secret`, and `/api/biometrics/enroll` refuses forged `security_mode='sector_hmac'`.
  - Upgrading a `uid` card to `sector_hmac` updates the **same slot in place** (card count unchanged); presenting plain `uid` binding for that **same slot** on an already-encrypted card gets **409** (anti-downgrade). To switch a person to a plain card, bind a different physical card (binding a new card revokes their old encrypted card) or unbind first. Verification checks the **single current NFC template's `meta.security_mode`** for that subject (never client-supplied mode); an encrypted card cannot pass with bare UID, and one person never holds a plain and an encrypted NFC card simultaneously. Provisioning checks ownership preflight before writing and returns 409 without touching card bytes if the card belongs to someone else.
  - **PN532 serial anti-seizure and misconfiguration guard (since v0.10.41-dev)**: every PN532 serial open path (`read_card_once` `pn532_uart` and `auto` fallback, plus `SectorCardSession` with a real serial port) calls `validate_nfc_serial_port` before opening: (1) rejects ports with whitespace/newlines/control characters/leading-trailing blanks/`..` or non-absolute paths (`invalid_port_path`); (2) checks against ini serial keys of other peripherals (`[Presence]`, `[Fingerprint]`, `[X2000]`, plus serial-looking keys under `[Hardware]`/`[Serial]`, comparing `realpath` so `by-id` symlinks pointing to the same tty collide, returning `port_config_conflict`, while skipping NFC's own mirrored keys); (3) on Linux scans `/proc/<pid>/fd` for other processes holding the port (`port_occupied`, ignoring own PID, skipping unreadable fd dirs, **never killing third-party processes**). HTTP callers cannot disable this by passing `check_open_fds=false` or `force=true`.
- **One person, one NFC card — lost card / replacement / re-enrollment rules (hard rule since v0.10.42-dev)**:
  - **At most ONE active NFC card per person; binding a new card atomically revokes all other NFC cards of that person.** All entry points (Web `/api/biometrics/enroll` with `modality='nfc'`, Web `/api/biometrics/nfc/sector/bind`, Qt console plain/encrypted enrollment) converge on `enroll_nfc_card`: a single SQLite transaction deletes the subject's other `modality='nfc'` rows, upserts the new slot and logs `auto-revoke-one-card-per-subject`. Two partial unique indexes back this across processes: `uq_nfc_card_owner` (a card belongs to at most one subject globally) and `uq_nfc_one_card_per_subject` (at most one NFC template row per subject). Legacy databases with multiple historical NFC rows per subject are deduplicated on index creation (keep the row with latest `updated_at`, revoke the rest).
  - **Failure rollback never kills the original valid card**: single-DB transaction errors roll back atomically via SQLite. If the template transaction committed but encrypted `save_capture` fails, compensation restores the pre-bind snapshot (original `id`, ciphertext, `meta`, timestamps and capture versions) **only if** the subject's current row is still the one written by this attempt; if a concurrent newer card already superseded it, only this attempt's own capture residue is cleaned and 409 is returned — a concurrent winner's card is never overwritten. If an encrypted card's bytes were written on the reader but DB binding fails, retry overwrite (`allow_overwrite=True`) to re-provision card bytes; the **previously active card in DB stays active and unaffected**.
  - **Lost card / revocation**: **simply enroll a replacement card for that person** — on commit, the lost old card is **immediately revoked and fails verification**. If you must lock NFC access before a replacement card is at hand, manually unbind the current card immediately in Web ("Multi-factor admin → NFC active card → Unbind") or Qt admin ("解绑/注销此卡"), via `GET /api/biometrics/nfc/cards?subject=...` and `POST /api/biometrics/nfc/cards/delete`. Permissions: super-admin / trusted token can unbind anyone; a regular admin can unbind **their own** and **regular employees'** cards (not super-admin or peer admins); non-admin employee sessions cannot self-unbind (must ask an admin). Revocation deletes the server-side record and the lost physical card can no longer pass NFC factor verification, but software cannot remotely wipe secret bytes inside a physical card that is no longer present.
  - **In-place re-enrollment of a card you physically hold**: no unbind needed — run encrypted binding again on the same card (overwrites the same `device_id`). When trailer KeyA is already the private KeyA, **do not tick `init_blank_key`; tick `allow_overwrite=True`** (otherwise the non-empty data block returns 409 `data_block_not_empty`); this generates a fresh random `card_secret` on card and template.
  - **Reassigning to another person / dead card / forgotten KeyA**: if the card belongs to person A, binding to person B is rejected with 409 `card_owner_conflict` without touching card bytes — unbind from A first (and overwrite with a fresh `card_secret` when binding to B). KeyA is physically non-readable and never stored in DB: if trailer access bits are corrupted (sector permanently locked by chip) or KeyA is forgotten, the card sector cannot be recovered by software — unbind and re-initialize a new card. **Always keep an offline backup of the private sector KeyA.**
  - **Boundary cheat-sheet (commonly confused scenarios)**:
    | Scenario | System behavior | Correct action |
    | --- | --- | --- |
    | In-place label edit or in-place upgrade of plain card to encrypted | Reuses the same slot `device_id`, `replaced_count=0`, person still has 1 card | Re-enroll directly (after upgrade bare UID no longer verifies) |
    | In-place downgrade of an already-encrypted card to bare `uid` on the **same `slot`** | **409 `nfc_downgrade_blocked`**; the original encrypted card stays active | To keep this physical card on the person in plain mode, manually unbind from the person first, then enroll as `uid` — or simply bind another physical plain card |
    | Binding **another physical plain card** (new `slot`) to replace an old encrypted card | Treated as a normal replacement: **allowed**, atomically revokes old encrypted card, `replaced_count=1` | Bind the new plain card directly (different slot does not trigger same-card anti-downgrade) |
    | Rotating the secret on a card you hold | In-place overwrite on the same slot (`replaced_count=0`); with private KeyA already set, pass `allow_overwrite=True` and do not pass `init_blank_key` (else 409 `data_block_not_empty`, card untouched) | Run encrypted binding again on the same card |
    | Binding a card currently owned by person A directly to person B (without unbinding) | **409 `card_owner_conflict`**, card bytes unchanged, A's card stays active | An authorized admin must unbind from A first, then bind to B; binding to B also revokes **B's own previous card** (B also has one-card-per-person) |
    | Reusing a previously revoked (ownerless) card | No longer owned by anyone; can be issued to another person | Normal enrollment (tick `allow_overwrite=True` if the card still has an old private KeyA to issue a fresh secret) |
    | Immediate revocation when replacement card has not arrived | Manual unbind deactivates the person's sole active NFC card immediately (0 cards on file) | Web "Multi-factor admin → NFC active card → Unbind" or Qt "解绑/注销此卡", API `POST /api/biometrics/nfc/cards/delete` (body `{"subject": ..., "device_id": ...}`). Permissions: anonymous 401; super-admin / trusted token can unbind anyone; regular admin can unbind self and regular employees (not super-admin or peer admins); non-admin employee sessions cannot self-unbind. Unbinding deletes DB records only — it cannot remotely wipe bytes on a lost card, but that card can no longer pass verification |
  - **Exact meaning of "only this card is valid"**: the system guarantees **only one NFC card is in an active state per person at any moment** (all other cards are revoked). **There is currently NO per-card expiry timestamp (`valid_until`) field in the database and no automatic time-based expiry** — do not claim automatic expiration to end users.
  - **Scope of one-card-per-person across topologies (since v0.10.45-dev, depends on the write entry point)**: `biometrics/sync.py` still synchronizes business events (attendance outbox) only. Cross-machine synchronization of `bio_templates` (including NFC cards, signature, voice), face mirrors, scope/group/list-type, roles and password hashes is handled by **`web_admin/feature_sync.py` (`bio_sync_outbox`)**. Behavior differs by entry point:
    - **Same host (same project directory)**: Qt and local Web share the exact same `dd/biometrics.db` (with `store._lock`, SQLite transactions and both partial unique indexes). Re-binding in local Web immediately restricts local Qt verification to the new card.
    - **Entry ①: Web "Features" page & `/api/features/*` (recommended single authority for multi-machine card issuance / revocation / scope)**: cloud-authoritative. On cloud hosts, business writes and `bio_sync_outbox` commit in one transaction; on pure edge nodes (`feature_sync.should_proxy_write`), writes are proxied to `/api/sync/bio/apply` for server-side re-execution — **when cloud is unreachable they fail with 503 and zero local writes** — and pull changes back immediately on success. Edge background threads pull increments every **3 seconds** (pushing local non-password outbox first). Therefore **rebinding, unbinding or changing scope in cloud Web Features rewrites online edge DBs within seconds, invalidating old cards everywhere — revoked cards never "resurrect"** (exact-row tombstones + monotonic `origin_seq` LWW + anti-echo; applying an NFC upsert clears conflicting local NFC rows for that person/card in the same transaction).
    - **Entry ②: Local reader sector write `/api/biometrics/nfc/sector/bind` and `/api/biometrics/enroll` (plus `/api/biometrics/nfc/cards/delete` unbind)**: writing encrypted sector keys on the physical card must happen on the machine with the reader. On success these also record `bio_sync_outbox` items (new card upsert + exact `(subject, modality, device_id, backend)` delete tombstones for revoked cards) and converge via two-way sync once online (`/enroll` non-NFC also calls `sync_after_enroll`). `/api/biometrics/nfc/cards/delete` uses `run_action` proxied writes. The local-reader write path may land locally and queue when offline, converging by `origin_seq` LWW after reconnect.
    - **Entry ③: Direct enrollment in the on-screen Qt panel (not via Web requests)**: writes the local `dd/biometrics.db` directly (immediately visible to same-host Web; face additionally mirrors via `managers.py` respecting `device_scope`). **Non-face / NFC templates enrolled directly on the local Qt panel stay in that machine's local DB and are NOT automatically pushed via `bio_sync_outbox` to cloud.** Hence for multi-machine unified issuance, cross-machine revocation or scope changes, **always use cloud Web "Features"**, to avoid Zhang holding card X for cloud A while card Y was independently enrolled on edge B's local Qt screen.
  - **Field ops pitfalls (confirmed on Raspberry Pi)**:
    - Pressing `Ctrl+Q` / `Ctrl+Shift+Q` or sending a window-manager close (`Alt+F4`) makes Qt exit with code `0`. By design `deploy/launch.py` treats `code == 0` as an intentional exit and stops its own `web_admin` child on 6100 in `finally` — **it does NOT auto-restart it as a crash**, so HTTPS on 443 (`caos-https.service`) and 8443 (labwc autostart `https_proxy.py`) return 502. Recovery: run `.venv/bin/python deploy/launch.py --autostart` from the project root (detached via `setsid nohup ... >> logs/launcher.log 2>&1 < /dev/null &`) or log back into the desktop to trigger autostart.
    - On dual-NIC boards (`eth0` + `wlan0`), `hardware_fingerprint()` in `sideUI/device_identity.py` includes `str(uuid.getnode())`, which skips network interfaces that are not `UP` on Linux: when WiFi disconnects (interface down), the chosen MAC can switch to `eth0` and cause temporary `device hardware mismatch` sync rejections until the interface state recovers. Keep a single primary uplink to avoid fingerprint flapping.
---

### Fine-grained feature management, admin password lifecycle & cloud-edge sync rules (v0.10.45-dev, mandatory for Agents & operators)

> All rules below are enforced server-side (`web_admin/feature_ops.py`, `feature_sync.py`, `admin_security.py` and Qt terminal gating); UI is only an entry point and direct API calls cannot bypass them.

1. **Web voice login is ONLY numeric voice challenge (`voice_challenge`); free-speech `voiceprint` login is permanently forbidden**
   - `POST /api/login/voice_challenge/start` issues random digits (`challenge_id`, `digits`, `text`, valid **120s**, max 12 requests per IP per 60s → 429). `/login` with `login_type=voice_challenge` + `challenge_id` + `audio_data` (or `audio_file`) consumes the challenge **one-time only** (`_VOICE_LOGIN_CHALLENGES.pop(cid)` on any attempt — replay or expiry always fails).
   - Only **v2 voice challenge templates** (`meta['feature_backend'] == 'mfcc-vp2'`, `vp_version >= 2`) whose `device_scope` includes `WEB` (or `global`) and whose role `login_modalities` includes `voice_challenge` are eligible. Legacy free-reading templates are marked ineligible.
   - `login_type='voiceprint'` is hard-rejected server-side and counted toward login rate-limit lockout. Tests hard-assert no `voiceRecordBtn` / `data-capture="voiceprint"` / `value="voiceprint"` exists in HTML/JS.

2. **Admin password login and "revoke → lose password, re-grant → never restore"**
   - Login password panel has `username` (label "管理员账号 / 姓名", default `admin`) + password. **All accounts in the admin role store** (built-in `admin` and role admins with `is_admin`) can log in with their username + password. Non-`admin` names never fall back to `config.ini` token.
   - Policy: 8–128 chars, letters + digits, no leading/trailing spaces; stored only as PBKDF2-SHA256 (200,000 iterations) hashes. Set/clear permission: **self (if currently admin)** or **built-in super-admin `admin`** only; non-admins cannot have passwords (400) and cannot set/clear others' passwords (403). UI shows password controls only when `permissions.can_set_password` is true.
   - **Revoking admin (`make_admin=False`) or setting blacklist (`list_type='black'`)** immediately: physically `DELETE`s the password hash row, writes `password_cleared`, **increments `auth_epoch`**, removes the role (`login_modalities` cleared), clears face admin flags (`admins`/`faces.metadata.is_admin`) for blacklist, and writes `admin_log` + outbox items. **Active Cookie sessions carry `auth_epoch` and are evicted on the very next request** (`check_auth` / `session_matches_subject` returns 401 for `/api/*`, redirect to `/login` for pages). **Re-granting admin never restores the old password** (`password_cleared` stays and `make_admin=True` also clears any password) — a new password must be set.
   - Changing/setting a password also bumps `auth_epoch` (evicting other sessions); when changing one's own password via `/api/features/password` or Settings → Security, the current session's `auth_epoch` is refreshed so the caller is not logged out. Settings → Security also writes the credential store (clearing `password_cleared`), updates `WebAdmin.token` + runtime `ADMIN_TOKEN` and enqueues `pass:admin` outbox.
   - Password login runs with `FeatureContext(..., defer_store=True)` (no `BioTemplateStore` constructed): **password login works even on a minimal `config.ini` without a Fernet template key**. Legacy MD5 tokens upgrade transparently to PBKDF2 via `set_web_admin_config` preserving `host/port/salt` (`marker_cleared` only checks `password_cleared`, never conflating "never set" with "explicitly cleared").
   - **Password sync boundary**: `entity='password'` outbox items contain **only PBKDF2 hash (or `clear`) and `epoch`**, never plaintext. Edge password set/clear is proxied to cloud authentication and written into cloud `bio_sync_outbox` for edges. **`/api/sync/bio/apply_outbox` on cloud explicitly skips `entity == 'password'`** so edges cannot push password hashes directly. Edges applying a remote `password` item write only local credential storage (plus `WebAdmin.token` + runtime `ADMIN_TOKEN` for `admin`), never enqueue local outbox, and advance epochs with `min_epoch`.

3. **Anti-lockout (409), `login_modalities` pruning and permission matrix**
   - `login_modalities` only ever contains a subset of `face`, `voice_challenge`, `signature` (`normalize_login_modalities` maps `voiceprint` → `voice_challenge` and **drops `nfc`** — NFC is never a web login key).
   - **409 anti-lockout**: after deleting a modality, an admin must retain **at least one verifiable login method**: an enrolled in-scope biometric login key still in `login_modalities`, OR a set admin password. If both would be empty, backend returns **409**. On successful deletion, removed modalities are pruned from role `login_modalities` and synced.
   - Permissions (`can_manage_target`): built-in `admin` manages everyone (including granting/revoking roles via `can_manage_role`) but **cannot be whole-deleted**; **self (`actor == subject`) may delete own individual modalities, individual signature channels, own NFC bindings/scope, and roll back/delete own capture versions, but cannot whole-delete self (403)**; regular admins manage self and regular employees only (cannot whole-delete/change scope/password of peer admins or `admin`); exports follow the same target scope.

4. **Exact-source delete, independent signature channels, versions and full purge**
   - **Exact `device_id` delete**: `POST /api/features/delete` with `modality` + `device_id` deletes only that `(subject, modality, device_id)` row for ALL modalities (not only face); omitting `device_id` deletes all sources of that modality (subject to 409). List chip `×` passes exact `device_id` when there is 1 source, and offers "all sources (double confirm)" vs "open detail for exact delete" when multiple.
   - **Signature 4 channels**: `channels=['mouse'|'touchpad'|'touch'|'pen']` removes only those channel sub-models from the signature bundle; **only deleting the last remaining channel removes the signature template row**.
   - **Capture versions**: `capture_versions` keeps `version=1` (active) and `version=0` (previous). `/api/features/captures/rollback` activates `version` **and writes that template back into `bio_templates`** (face mirror refreshed + `template`/`face` outbox items; compensation restores previous active version on write failure). `/api/features/captures/delete_version` deletes `version` (0 or 1) and renumbers survivor to `version=1, is_active=1`; **deleting when only 1 version remains returns 409**; nonexistent version returns 404.
   - **Detail dialog & full purge**: `/api/features/detail` returns a flat JSON object (`features[i].captures` holds versions; `permissions` holds `can_whole_delete`, `can_set_password`, `can_manage_role`; also `available_devices`, `nfc_cards`, `login_modalities`, `groups`, `list_type`, etc.). Whole-person delete (`purge_subjects`) cleans `bio_templates`, `capture_versions` (and encrypted sample files), `admins` + `faces` + disk face images (and `faces.metadata` admin flags), roles (`admin_roles`/role store), **credential hashes, `auth_epochs` bump, `password_cleared` & `revoked_admins` markers**, MFA policies (`bio_auth_policies`) and `bio_subject_meta`, with tombstone outbox items and `admin_log`.
   - NFC in detail dialog: bind by UID (`/api/features/nfc/bind`), unbind by `card_slot`/`device_id` (`/api/features/nfc/unbind`), scope by `modality='nfc'` + `card_slot` (`/api/features/scope`). `update_scope` accepts only whitelisted keys (`device_scope, bound_devices, groups, list_type, modality, card_slot, new_device_id, make_admin, login_modalities`). Changing scope on a normal modality (`save_scope`) applies to **all source rows of that modality**.

5. **Batch selection, partial-failure summary and partial DOM refresh**
   - Batch actions (`/api/features/batch`): `delete_modality` (optional `modality`, `channels`), `delete_subjects`, `set_groups` (`groups`), `set_list_type` (`list_type`), `set_scope` (`device_scope`, `bound_devices`, `modality` — affects only that modality's scope). Max 500 per request; per-item independent execution.
   - Response: `{ok, partial, success_count, fail_count, results:[{subject, ok, message, ...}], message}` — partial failures (e.g. including built-in `admin` in batch `set_groups`) report per-person reasons in `#batchResult` and still refresh successes.
   - All list/detail/batch/import mutations call `window.refreshSubjectsPartial()` (`GET /api/features/subjects` with `refreshSeq` guard): rebuilds `<tbody>` in place (10 columns matching Jinja) and preserves **filters, search keywords, scroll position (`window.scrollY` and `.table-responsive` `scrollTop`) and still-valid checkbox selections** — **zero `location.reload()` anywhere**. Detail fetches are guarded by `detailReqSeq` + `currentDetailSubject`; all events use `addEventListener` delegation (no inline `onclick`).

6. **ZIP export / re-import security boundaries**
   - `/api/features/export` returns a zip: per-person `信息.json` (`is_admin` forced `False`, no password hashes), `templates/<modality>__<device_id>.b64` (`BioTemplate.encode()` lossless base64) and standard media, plus redacted `NFC绑定说明.json`. **Full NFC UIDs, sector KeyA, `card_secret` and password hashes are never exported.**
   - `/api/features/import` restores biometrics from `templates/*.b64` (`overwrite='1'` supported) and rebuilds face mirrors with `sync_after_enroll`, **skips NFC `.b64` entirely (never restores/clones NFC cards — rebind via a reader)**, **never restores passwords**, and **never implicitly grants admin** (strips `is_admin` for non-super admins).

7. **NFC scope (`global` / specific multiple devices) and binding to both person and machines**
   - NFC must be bound to a person (`subject`); stored slot is `nfc_<hash16>` with `masked_uid` (full UID never stored in plaintext columns; `card_secret` only inside encrypted template blobs). Cross-person binding without prior unbind → **409 `card_owner_conflict`**; binding a new card UID to someone who already has a card atomically revokes their old card (`replaced_count>=1`); re-enrolling the **same card UID** reuses its slot (`replaced_count=0`, never revokes itself); downgrading an initialized encrypted card via plain `uid` in-place → **409 `nfc_downgrade_blocked`** (binding a different plain card as replacement is allowed); "only this card is valid" means **only the current single card is active at any moment** — there is no per-card `valid_until` expiry date.
   - `device_scope='global'` = usable on all edge machines; `device_scope='devices'` + `bound_devices` = usable only on listed edge machine IDs. **Judged at the verifying device** (with device alias mapping). Biological modalities support the same plus pseudo-device `'WEB'` for web backend login (if a non-`global` biological modality's `bound_devices` lacks `WEB`, web face/voice login is rejected). NFC is an `all` auxiliary factor only (never standalone or in `any`, never a web login key).
   - Per-modality independence: conflict/overwrite prompts apply per `(subject, modality)` only — enrolling face never prompts to overwrite signature/NFC.

8. **Cloud-edge consistency and immediate on-site (Qt/Kiosk) rejection**
   - `bio_sync_outbox` (compacted by `entity_key`), `bio_sync_lww` (monotonic hybrid `origin_seq` watermarks), `bio_sync_tombstones` (exact-row tombstones; remote deletes require exact `(subject, modality, device_id[, backend])` or explicit `subject_all=True` — empty `device_id` never triggers a mass modality delete), anti-echo on receive. Transport uses HMAC V2 signatures + device approval (`check_sync_operation`) + Fernet envelope encryption.
   - Edge background sync runs every **3s** (`pull_bio_changes_once`, up to 3 pages per round, pushes local non-password outbox before pulling, 5s backoff on errors; disabled during `pytest` or with `CAOS_FEATURE_SYNC_DISABLE_BG=1`). Detail dialog "立即同步" calls `/api/features/sync_now`.
   - After local DB updates land on an edge, Kiosk (`sideUI/kiosk/`) and terminal (`sideUI/terminal/shell.py`) observe blacklist, revocation and device scope within **~0.5s** via short TTL caches, file-stat throttling and `_faces_version` invalidation (fail-closed on SQL errors), without decrypting templates every frame — blacklisted persons or out-of-scope devices are **denied (no door unlock, no attendance pass)**.

- **Non-negotiable policy rule (do NOT relax even with encrypted cards)**:
  - MIFARE Classic's underlying Crypto-1 cipher is broken. Sector encryption raises the bar against cloned UIDs, phone NFC UID emulation, typed card numbers and replayed responses, **not unconditional security**. Therefore backend policy remains hard-enforced: **NFC (plain or encrypted) may only join an `all` policy together with a biometric factor or numeric voice challenge. Standalone NFC, `any` containing NFC, and NFC-only door/login are forbidden** (enforced both by `PolicyStore.validate` and fail-closed at runtime in `evaluate_factors`).
  - Voice rules likewise: **numeric challenge `voice_challenge` only** (free-reading `voiceprint` forbidden for authentication); **edge voice enrollment is microphone-only — importing WAV files is forbidden on the edge** (Web only). Without a mic/speaker, report hardware unavailable honestly — never substitute prerecorded files.

---

## 10. Agent output templates

Deployment complete:

```text
Role: cloud,edge (same host)
Config: services=cloud,edge; endpoint=loopback; device_id=caos-main-01
Runtime: health ok, services=["cloud","edge"], ui=terminal
Data: dd/records.db initialised; face image directory normal
Risks/TODOs: ...
```

Fault report:

```text
Symptom: ...
Confirmed: configuration/runtime/logs (list the actual output)
Root cause: ...
Done: ...
Not done / needs your decision: ...
```

Never output:

- Full secrets, passwords or tokens;
- Internal paths/IDs unrelated to this machine;
- Unverified "should work".

---

## 11. Exit codes and quick diagnosis

| Symptom | Check first | Action |
|---|---|---|
| `deployment.py` exits 1 | the `errors` field | Fix `services` / endpoint / secret / public HTTPS |
| `launch.py` exits 3 | `dd/instance.lock`, `pgrep` | Stop the old instance; do not delete the lock |
| `start.py` exits 2 | blocking configuration error | Fix configuration and re-run `--check` |
| `health` unreachable | port / process / host | `ss`/`netstat`, `host=0.0.0.0`, firewall |
| `health` services differ from config | no restart | Restart and check the `[launch]` log |
| Sync 401 | secret, clock, endpoint | Identical secrets; clock skew < 5 minutes |
| Edge cloud lamp grey | `enabled`, endpoint, secret | Extra edges need `enabled=true` |
| Conflict stays pending | edge command polling | `enabled=true`, cloud reachable, check ack |
| Camera page 502 | edge IP/port/network | The cloud must reach edge port 6100 |
| Backend crash loop | last error in `logs/web_admin.log` | Fix the root cause; `wake.sh` clears the breaker |
| Missing module after upgrade | only some files replaced | Deploy the whole source repository (`git pull` / `git merge --ff-only`), never just a few `.py` files |
| `install.py` reports LFS pointer models / models ~131 bytes | Whether `.onnx` starts with `version https://git-lfs` | Missing Git LFS, or origin is Gitee free tier (no LFS support): `git lfs pull https://github.com/mxwz/CaosBioGuard.git main` or copy `models/` from an existing host |
| `/api/sync/stats` returns 302 (or 401 at view layer) / `factors` returns 401 | Missing admin session | Expected security behaviour, not a sync/hardware failure; use logs, logged-in pages or `/api/health` |
| Curl to `/api/sync/commands` returns 401 (no HMAC) or 403 (HMAC ok, no device signature) | Missing signature headers | Expected security guard; **stop curling commands** (would consume pending items on success) |
| Edge voice unavailable / `probe_microphone` `ok=False` | Physical microphone present, `arecord -l` capture devices | HDMI outputs (`vc4hdmi*`) are playback-only, not microphones; never bypass by importing WAV on edge — attach a real USB mic |

---

## 12. Acceptance matrix

| Scenario | Must pass |
|---|---|
| demo | `--check` ok; UI and backend open; demo picture without a camera |
| Cloud only | `services=["cloud"]`; login works; edge events received |
| Edge only | `services=["edge"]`; recognition/records/unlock with the network unplugged; local backend can add people |
| Same host | `services=["cloud","edge"]`; `ui=terminal`; loopback endpoint |
| Mixed | One cloud only; unique `device_id` per edge; identical secret; offline catch-up; conflict ack |
| Duplicate start | Second instance exits with code 3 and no second UI/camera grab |
| Multiple clouds | Only one `services` contains `cloud`; all edges point at it |
| Sync & signature security | Valid V2 -> 200; same nonce replay -> 401; tampered query/body -> 401; V1 default -> 401; anonymous `/api/sync/stats` -> 302 to `/login` & `/api/biometrics/factors` -> 401; bare curl commands (no HMAC) -> 401; HMAC-only commands pull without device signature -> 403 |
| Voice / NFC policy floor | Saving `voiceprint`, standalone `nfc`, or `any`+`nfc` via `POST /api/biometrics/policy` (admin+CSRF) or `PolicyStore.validate` is rejected (400 / non-empty error list); `all` combining `voice_challenge` with face/signature/password is accepted |
| Edge live-mic boundary | No WAV import entry in edge UI or API; without a physical mic live capture reports unavailable instead of recording silence |

---

## 13. Prompt templates for users

Deployment:

```text
Please deploy CaosBioGuard per docs/agent-deployment.md.
Target: <cloud only / edge only / same host / main cloud + extra edges>.
Machine: <IP/OS>, code directory: <path>.
Run --check first and send me the planned services, endpoint, device_id and secret for confirmation;
do not touch dd/ on your own, do not start a second cloud, do not expose 6100 publicly.
```

Diagnosis:

```text
Please diagnose CaosBioGuard per docs/agent-deployment.md.
Symptom: <cannot open / not syncing / camera black / conflict pending>.
Collect health, deployment.py and the last 50 log lines first, then give the root cause;
do not restart or delete data first.
```

Multiple clouds:

```text
Please inventory services and cloud_id on every machine and confirm whether more than one cloud exists.
If so, list the candidates and each edge's endpoint and wait for me to name the canonical cloud;
do not stop any machine on your own and do not merge dd/.
```

---

## 14. Command cheat sheet (source deployment only)

```bash
# Dependency and model self-check (detects LFS pointers; pure cloud skips PySide6)
python deploy/install.py

# Preflight (0 ok; deployment.py 1 errors, start.py --check 2 blocking errors; neither checks port usage)
python deployment.py
python deploy/start.py --check

# Start / stop (source)
python deploy/start.py
bash deploy/pi/run_all.sh        # Raspberry Pi
bash deploy/pi/stop_all.sh
bash deploy/pi/wake.sh

# Official boot autostart (no sudo, per-user; do NOT pass --help)
python autostart.py enable
python autostart.py status
python autostart.py disable
# (Do NOT run sudo systemctl start caos-cloud by default — the repo does not install that unit; do NOT use docker compose)

# Read-only status (health is login-free; stats requires session, bare curl 401 is expected)
curl -s http://127.0.0.1:6100/api/health
cat dd/instance.json             # instance.lock is only the byte lock; check PID liveness via instance.json
pgrep -af "[d]eploy/launch.py"
ss -lntp | grep 6100

# Logs
tail -n 50 logs/web_admin.log
grep "\[launch\]" logs/launcher.log | tail -5
```
