# CaosBioGuard Agent Deployment and Operations Manual

> Readers: AI Agents, automation scripts, remote operations assistants.
> Human deployments: see the [From-scratch Deployment and Usage Guide](beginner-deployment-and-usage-guide_en.md).
> This manual covers only the decisions, commands, acceptance and prohibitions an Agent needs; it does not repeat how to click through the UI.

[**简体中文**](agent-deployment.md) | [**English**](agent-deployment_en.md)

---

## 0. An Agent's task boundary

An Agent may:

- Check the environment, read configuration, validate the deployment combination;
- Generate/modify `config.ini` for a role the user has confirmed;
- Install dependencies, start/stop/restart, read logs, run health checks;
- Diagnose sync, single-instance, multiple-cloud, port, model and camera problems;
- Commit code/docs when the user explicitly asks.

An Agent must not do on its own:

- Delete or overwrite `dd/`, `sideUI/face_images/`, `web_admin/uploads/`;
- Use `git reset --hard`, force-push, or overwrite the user's uncommitted changes;
- Run two instances with `services=cloud` at the same time;
- Expose `6100` directly to the public internet;
- Write secrets, passwords or tokens into Git, log bodies or the final answer;
- Change `services` based on "it looks like" before the role is confirmed.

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
| Data is not shared | `dd/`, `logs/`, `config.ini` are per machine; never on a network share |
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

`services` is reported by the **live process**, not read from configuration. A mismatch means configuration changed without a restart.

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
| Startup wrapper | Raspberry Pi uses `deploy/pi/`; other Linux/Windows use `deploy/start.py` |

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
   └─ services = edge + kiosk, or terminal --preview
```

An Agent must restate the chosen role to the user for confirmation, especially the difference between "main machine that also acts as an edge" and "extra edge".

---

## 4. Standard execution flow

### Step 1: confirm the repository and Python

```bash
pwd
python --version
python -c "import flask, cv2, PySide6; print('deps ok')"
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

```bash
python deploy/start.py --check
```

or:

```bash
python deployment.py
```

Stop on any `errors` and fix configuration accordingly. Do not try to bypass with `--force`; the flag does not exist.

### Step 3: change configuration (only after user confirmation)

Change only these sections:

```ini
[Deployment]
services = cloud,edge
cloud_id = caos-main-01

[Cloud]
enabled = false
FaceStore = auto

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
device_id = caos-main-01
secret = <long random string>

[WebAdmin]
host = 0.0.0.0
port = 6100
protocol = http
```

Re-run `deployment.py` after any change. Never edit the databases in `dd/` to "fix configuration".

**`services` cannot be hot-switched while running.** Neither the edge nor the cloud backend has a role switch; the backend's "cloud-edge sync" page can only change endpoint/device_id/secret, and the sync client usually needs a restart to pick them up. Switching `cloud` / `edge` / `cloud,edge` requires editing configuration and restarting the process, then verifying `services` in `/api/health`.

### Step 4: start

Single machine / edge:

```bash
python deploy/start.py
```

Pure cloud in the foreground:

```bash
python deploy/start.py
```

Long-running on Linux:

```bash
sudo systemctl start caos-cloud
```

Raspberry Pi:

```bash
bash deploy/pi/run_all.sh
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

Configuration:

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

### 5.2 Edge only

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

Confirm that local 6100 allows login, adding people works, and recognition still works with the network unplugged.

### 5.3 Same host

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

Main machine:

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

Extra edge:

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

Order: cloud first, then edges. Every edge needs a unique `device_id` and an identical `secret`.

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
python deploy/start.py --check   # only role and errors
python deploy/start.py           # preflight + start
```

It does three things:

1. Reads configuration and validates `services`;
2. Prints the role, warnings and errors;
3. Calls `deploy/launch.py` when there are no blocking errors.

It does **not**:

- Run `pip install` automatically;
- Modify `config.ini` automatically;
- Delete databases automatically;
- Bypass the single-instance lock.

### 6.2 Entry points per platform

| Platform | One-click start | Stop |
|---|---|---|
| Windows dev/single machine | `python deploy\start.py` | Close the window / `stop_all` |
| Ordinary Linux (Ubuntu/Debian etc.) | `python deploy/start.py` | `Ctrl+C` or end `launch.py` |
| Long-running Linux cloud | `sudo systemctl start caos-cloud` | `sudo systemctl stop caos-cloud` |
| Raspberry Pi edge | `bash deploy/pi/run_all.sh` | `bash deploy/pi/stop_all.sh` |

Do not copy Raspberry Pi paths into ordinary Linux deployments: Raspberry Pi is just one Linux case, where `run_all.sh` additionally handles `DISPLAY`, fcitx and libcamera; ordinary servers and mini PCs use `deploy/start.py` or systemd directly.

### 6.3 The kind of "one-click" to avoid

Do not build a black-box script that "installs dependencies + changes configuration + starts + auto-migrates data":

- Installation failures get hidden;
- Configuration is rewritten automatically and cannot be audited on site;
- Data migration is irreversible;
- The Agent cannot explain to the user what each step did.

One-click should cover only "preflight + start + single-instance lock"; installation and configuration must stay auditable.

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
   sudo systemctl stop caos-cloud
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

### 9.1 Event sync

- Edge events are written to the local database and to `dd/sync_outbox.db`;
- A background thread flushes about every 10 seconds;
- The cloud's `POST /api/sync/events` stores idempotently by `idempotency_key`;
- When offline events stay in the outbox and are re-uploaded after recovery.

Acceptance:

```bash
tail -50 logs/web_admin.log
curl -s http://127.0.0.1:6100/api/sync/stats
```

### 9.2 Conflict commands

- The cloud conflict page chooses `keep_local` / `use_remote`;
- The cloud enqueues into `sync_commands`;
- The edge polls `GET /api/sync/commands?device_id=` every 10 seconds;
- After executing it calls `POST /api/sync/commands/<id>/ack`;
- Only after a successful ack does the cloud mark the conflict `resolved`.

Preconditions: the edge has `[Cloud] enabled=true`, can reach the cloud, and has the correct secret and clock.

### 9.3 Cameras

- The edge terminal console is the only write path for camera position;
- The cloud camera page only proxies the edge's `/api/edge/cameras/*`;
- The cloud must be able to route to edge port 6100;
- Across NAT/public networks this usually fails; a VPN/leased line or the command-queue design is needed.

### 9.4 Migration

Source is not data. Migrate in three layers:

1. Source: `git clone` + `git lfs pull` on the new machine; never copy `.venv` (not portable across OS/architecture);
2. Configuration: copy `config.ini`, then change `services` / `cloud_id` / `device_id` / endpoint while keeping `[Security] encryptionkey`;
3. Data: after stopping, migrate `dd/`, `sideUI/face_images/` and `web_admin/uploads/` as a whole; if downtime is impossible use `sqlite3 .backup`, never copy the main `.db` alone.

Cloud: back up `dd/` + MySQL (`mysqldump --single-transaction`) + R2/S3; the new cloud gets `services=cloud`, a unique `cloud_id` and the same secret; retire the old cloud only after all edges point at the new one.

Edge: keeping identity on new hardware means keeping `device_id` and clearing/migrating `sync_outbox.db` first; a new identity means a new `device_id`. Never have two machines with the same `device_id` online.

Do not migrate `dd/instance.lock`, `dd/instance.json`, `dd/launcher_blocked.json`. Never overwrite cloud MySQL with an edge's `dd/records.db`.

The repository provides the `deploy/migrate/` tool; use it rather than ad-hoc copy scripts:

```bash
python -m deploy.migrate backup
python -m deploy.migrate inspect <package>
python -m deploy.migrate restore <package> --yes
python -m deploy.migrate push user@host --apply --target-dir /home/user/CaosBioGuard
```

Constraints:

- `push` packages locally first, then scp; if SSH/SCP fails the package stays in `migrations/`, and the package path plus manual restore command must be returned to the user;
- Before restoring, check the target's `dd/instance.json`; a live PID is refused by default, so stop the service first; `--force` only when the user has explicitly confirmed overwriting;
- A rollback package of the target is taken by default; `config.ini` is restored by default, and a new device with a new identity should use `--no-config`;
- `config.ini` holds secrets, so never put package contents or the secret into chat or logs;
- The target must already have the same version of `deploy/migrate/`; otherwise update the code first or let the user run the restore flow inside the package;
- MySQL uses `mysqldump --single-transaction` and R2/S3 syncs separately; this tool does not replace them.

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
| Missing module after upgrade | only some files replaced | Deploy the whole repository/package |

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

## 14. Command cheat sheet

```bash
# Preflight
python deployment.py
python deploy/start.py --check

# Start / stop
python deploy/start.py
bash deploy/pi/run_all.sh
bash deploy/pi/stop_all.sh
bash deploy/pi/wake.sh
sudo systemctl start|stop|restart caos-cloud

# Status
curl -s http://127.0.0.1:6100/api/health
cat dd/instance.lock
pgrep -af "[d]eploy/launch.py"
ss -lntp | grep 6100

# Logs
tail -50 logs/web_admin.log
grep '\[launch\]' logs/launcher.log | tail -5
```
