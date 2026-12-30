# CaosBioGuard Deployment and Usage Guide from Scratch (Beginner Edition)

[**简体中文**](小白部署与使用指南.md) | [**English**](beginner-deployment-and-usage-guide_en.md)

> Applies to: `v0.4.29-dev` and a period after it
> Audience: people new to this project who only want to copy commands
> Goal: follow it through and you can see the UI, log into the console, add people, recognise faces and pick the right one of the four deployment shapes
> Companion docs: `docs/deployment-modes_en.md` (file boundaries), `docs/terminal-ui_en.md` (terminal UI details)
> Deploying with AI/agents: `docs/agent-deployment_en.md`

---

## 0. Understand three things first

### 0.1 What the system actually consists of

Forget "integrated / split" for now and remember two roles:

| Role | Think of it as | Process | Required? |
|---|---|---|---|
| **Edge A** | The face-recognition UI on the machine at the door | Qt/PySide6 UI | Required on machines that recognise |
| **Edge B** | That same door machine's own admin backend | Web service, port `6100` by default | Present whenever there is an edge |
| **Cloud B** | The central console on a server or cloud host | The same web service | Only when managing several devices centrally |

Key points:

1. **An edge is not "just A"**. An edge starts A (UI) + B (local backend) by default, so even offline you can add people, delete people and query records on that machine.
2. **Cloud B and edge B are the same code**, not two programs. They differ only in which machine they run on, which database they use and whether a camera exists.
3. One machine can be both "edge + cloud", or only one of them. The `services` setting decides, with no code changes.

### 0.2 Remember the four cases with one picture

```text
① Cloud only             ② Edge only
┌──────────────┐        ┌─────────────────────┐
│  Cloud B      │        │  A UI + local B      │
│  no camera    │        │  local DB / offline  │
└──────────────┘        └─────────────────────┘

③ Edge + cloud on one host   ④ Edge + cloud + extra edges
┌─────────────────────┐  ┌──────────────┐   ┌──────────────┐
│ A UI + B (also cloud)│  │ Cloud B (one) │──│ Edge A+B #1  │
│ one DB / 127.0.0.1   │  │ main also edge│──│ Edge A+B #2  │
└─────────────────────┘  └──────────────┘   └──────────────┘
```

Choosing in one line:

- One machine, no server: pick **③ edge + cloud on one host**.
- One machine, never networked: pick **② edge only**.
- A server but no camera: pick **① cloud only**, then connect edges to it.
- A server plus several door machines: pick **④ mixed**.

### 0.3 Three hard rules

1. **There can only be one global cloud.** Never set `services=cloud` on a second machine.
2. **Every edge's `device_id` must be unique.** Do not name every machine `caos-terminal-01`.
3. **`dd/`, `logs/`, `edge.ini` and `cloud.ini` are never shared.** Code can be identical; data must stay per machine.

> **Deployment and biometric security floor (since v0.10.39-dev)**:
> - **Source deployment only**: Docker / Compose is unmaintained and unverified here — **do not deploy production with it**. CI only runs unit tests and compile checks (automatic `caos-web:latest` push and `Deploy Cloud` workflow are both disabled).
> - **Legacy `config.ini` is dead**: the program never reads it. Edit only `edge.ini` / `cloud.ini`; for legacy sites with only `config.ini`, back it up and run `python deploy/split_config.py` first.
> - **Pure cloud must not keep `edge.ini`**: first run of `install.py`/`start.py` creates **both** `edge.ini` and `cloud.ini` with default `services = cloud,edge`! On a pure cloud host set `cloud.ini` to `services = cloud` and **back up and remove `edge.ini`** — `deployment.py`/`launch.py` prefer `edge.ini` whenever it exists.
> - **Device ID lives in two places on an edge**: `edge.ini` defaults `[Kiosk] device_id` and `[Sync] device_id` to `caos-terminal-01`. Change **both to the same new value**, unique across all edges.
> - **Voice / NFC / signature security**: voice auth only allows `voice_challenge` (spoken numeric challenge); free `voiceprint` is template-only and rejected by policy. Edge voice must be captured by a physical microphone — **never import WAV on the edge** (WAV import exists only in Web cloud enrollment). NFC is not a biometric: it may only join an `all` policy with a biometric factor — never standalone NFC and never in `any`. Signatures use 4 independent input channels (`mouse`, `touchpad`, `touch`, `pen`).

### 0.4 Is Raspberry Pi a separate codebase?

No. **Raspberry Pi is a separate hardware/deployment target, not a separate code branch.** The business layer (backend, face database, sync, conflicts, attendance, database) is the same Python code on Windows, ordinary Linux and Raspberry Pi.

What does vary per platform is four "adaptation layers", not the whole business logic:

| Adaptation layer | Raspberry Pi | Ordinary Linux / Windows |
|---|---|---|
| Camera | CSI ribbon cameras via `picamera2` / libcamera; USB also supported | USB/UVC via OpenCV: `V4L2` on Linux, `DirectShow` on Windows |
| Dependencies | aarch64 may lack PySide6 wheels; prefer system packages / `--system-site-packages` | `pip install` directly on x86_64 |
| Display/input | `run_all.sh` sets `DISPLAY=:0` and the fcitx IME | Windows starts on the desktop; Linux uses the current `DISPLAY`; headless servers start no UI |
| Startup wrapper | `deploy/pi/run_all.sh`, `stop_all.sh`; `wake.sh` for local emergency restarts only | `deploy/start.py` or systemd |

Cameras are not "detect Raspberry Pi and switch a whole code path" either; the choice is capability-based: `[Camera] backend=auto` first checks for `picamera2` and real V4L2 nodes, using CSI when available, otherwise trying USB and falling back to CSI. A Raspberry Pi with a USB camera, or ordinary Linux with `picamera2` and a CSI camera, both go through the same capture interface.

So `run_all.sh` is just the Raspberry Pi "startup wrapper", not a Pi-specific edition; the core remains `deploy/launch.py` and the same `services`.

### 0.5 How different systems stay compatible

One codebase adapts by "capability", not by "machine name":

- **Paths**: `pathlib` everywhere; `C:\...` on Windows, `/...` on Linux, never hard-coded.
- **Processes/locks**: `msvcrt` on Windows, `fcntl` on Linux, with one launcher and single-instance lock interface.
- **Cameras**: DirectShow on Windows, V4L2 on Linux, picamera2 on Raspberry Pi, all normalised to BGR frames.
- **UI**: native Qt on Windows, X11/Wayland on Linux; a server without `DISPLAY` runs the backend only and never forces a UI.
- **Dependencies**: `requirements-edge.txt` / `requirements-web.txt` split by role, and install scripts choose pip or system packages by OS/architecture.
- **Autostart**: the Windows Startup folder, Linux XDG, Raspberry Pi labwc, or a systemd user service on headless machines, chosen automatically by `autostart.py`.
- **Business**: `services` decides cloud/edge/same-host, independent of the operating system.

In one line: **the OS decides "how it runs", `services` decides "which processes run", and Raspberry Pi only affects the camera/dependency/display adaptation layers.**

---

## 1. Before deployment

### 1.1 Hardware list

| Scenario | What you need |
|---|---|
| Just want to see the UI | Any Windows/Linux PC, no camera needed |
| Demo recognition | A PC + one working USB camera |
| Real access control | Edge machine (Raspberry Pi / mini PC) + camera + relay/lock (optional) |
| Central management of several devices | One always-on cloud server + several edge machines |
| Networked sync | All machines on the same LAN, or the cloud reachable over public HTTPS |

Beginners should first get it running on **a Windows PC without a camera**, then move to a real edge machine (Raspberry Pi or a small Linux host).

### 1.2 Software list

| Software | Requirement | Check command |
|---|---|---|
| Python | 3.10+, 3.11/3.12 recommended | `python --version` |
| Git | Able to clone the repository | `git --version` |
| Git LFS | Face models are stored in LFS | `git lfs version` |
| Browser | Recent Chrome/Edge | Open `http://127.0.0.1:6100/` |

For ordinary Linux prefer Ubuntu 22.04+ / Debian 12+; for Raspberry Pi use **64-bit Raspberry Pi OS**, never a 32-bit system.

### 1.3 Network preparation

Decide each machine's IP before deploying:

```bash
# Linux / Raspberry Pi
hostname -I
ip addr

# Windows
ipconfig
```

Prefer a **DHCP reservation** per machine on the router; otherwise a changed IP after reboot means edges cannot find the cloud.

Port conventions:

| Port | Purpose | Who connects |
|---|---|---|
| `6100/tcp` | Web console | Browsers, edge sync, cloud proxying |
| `22/tcp` | SSH | Operations only, never exposed publicly |

### 1.4 Fill in a "deployment information sheet" first

What gets confusing during deployment is not the commands but the names and secrets. Write them down first:

| Item | Your value | Notes |
|---|---|---|
| Cloud machine IP | `________________` | Only one |
| Edge 1 IP | `________________` | Door machine |
| Edge 1 device_id | `caos-edge-01` | Globally unique |
| Edge 2 device_id | `caos-edge-02` | If present |
| Web admin password | `________________` | Generated on first start (kept on migration), see logs, change after login |
| Terminal admin PIN | `________________` | 4–8 digits |
| Sync secret | `________________` | Must be identical on all cloud/edge machines |
| Cloud access URL | `http://________________:6100/` | For browsers |

---

## 2. Installing from scratch on Windows (do this first)

### 2.1 Get the code

Either way:

**Option A: git clone (recommended)**

```powershell
cd C:\Users\yourname\Documents\work\py
git clone https://github.com/mxwz/CaosBioGuard.git CaosBioGuard
cd CaosBioGuard
git lfs install
git lfs pull
```

> **China network / Gitee warning (verified)**:
> - **Free Gitee repositories do not serve Git LFS objects**: `git lfs pull` fails with `LFS only supported repository in paid or trial enterprise`, leaving 131-byte pointer text files in `models/` instead of real models.
> - You may clone code from Gitee (`https://gitee.com/hundunait/CaosBioGuard.git`), but you must get real models either by:
>   - **Option A (GitHub reachable)**: `git lfs pull https://github.com/mxwz/CaosBioGuard.git main` inside the repo; or
>   - **Option B (most reliable in China)**: copy the whole **`models/`** folder from an already-deployed PC or Raspberry Pi (e.g. `/home/hakan/venvs/models`) over your local `models/`.
> - A GitHub "Download ZIP" archive does **not** include LFS model binaries — always verify file sizes in 2.2 or run `python deploy\install.py`.

**Option B: someone hands you a ZIP**

Extract it into a directory **without Chinese characters or spaces in the path**, for example:

```text
C:\CaosBioGuard
```

Then enter it:

```powershell
cd C:\CaosBioGuard
```

### 2.2 Check the models actually downloaded

```powershell
Get-ChildItem models\insightface\buffalo_l
```

You should see five `.onnx` files, for example:

```text
1k3d68.onnx
2d106det.onnx
det_10g.onnx
genderage.onnx
w600k_r50.onnx
```

If the files are only a hundred-odd bytes they are LFS pointers, not models (`python deploy\install.py` also detects this and exits with code 1). Run (for Gitee clones use Option A/B above):

```powershell
git lfs install
git lfs pull https://github.com/mxwz/CaosBioGuard.git main
```

### 2.3 Create the virtual environment

From the project root:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
```

If PowerShell refuses to run scripts, allow it for this window only:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

### 2.4 Install dependencies

```powershell
pip install -r requirements\requirements-edge.txt
pip install -r requirements\requirements-web.txt
```

This installs PySide6, OpenCV, ONNX Runtime, Flask, Waitress and so on; the first run is slow. If your network is poor you can use a domestic mirror, but do not mix several indexes.

### 2.5 Generate configuration and self-check

```powershell
python deploy\install.py
```

The program prints Chinese status lines — normal output looks like this (annotations in parentheses are explanations, not printed):

```text
[ok] 目录已就绪：...                 (directories ready)
[ok] 配置已就绪：edge.ini / cloud.ini   (edge.ini and cloud.ini ready)
[ok] 依赖齐全（角色要求：含终端 UI 或纯云端后台）  (dependencies complete for this role)
[ok] 人脸模型就绪：5 个文件 / ...MB   (face models ready)
[done] 部署完成，启动：python deploy/launch.py
```

If dependencies are missing or models are still LFS pointers/missing, it prints `[!!]` lines and **exits with code 1**. On a pure cloud machine (`services=cloud` without an `edge.ini`) it does not require desktop `PySide6`.

### 2.6 Validate the deployment configuration

```powershell
python deployment.py
```

The default on first run is `services = cloud,edge`, and the output should contain:

```json
{
  "ok": true,
  "services": ["cloud", "edge"],
  "topology": "both"
}
```

`topology` is only a legacy field and can be ignored; `services` is what actually takes effect.

---

## 3. Installing from scratch on Linux (not just Raspberry Pi)

The commands below target **Ubuntu / Debian**; RHEL / Fedora / Rocky use `dnf` for the equivalent development packages and Arch uses `pacman`, while Python and venv usage is identical. Raspberry Pi specifics are in 3.6.

### 3.1 Install system dependencies

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip git git-lfs \
  libgl1 libegl1 libxkbcommon0 libxcb-cursor0 \
  libportaudio2 libasound2
```

For RHEL / Fedora the equivalents are roughly:

```bash
sudo dnf install -y python3 python3-pip git git-lfs mesa-libGL libxkbcommon \
  libxkbcommon-x11 libxcb alsa-lib portaudio
```

Camera permissions:

```bash
sudo usermod -aG video "$USER"
```

**Log out and back in** afterwards or the permission will not apply. Cloud servers without cameras can skip this.

### 3.2 Pull the code

Normal user directory:

```bash
cd ~
git clone <repo-url> CaosBioGuard
cd CaosBioGuard
git lfs install
git lfs pull
```

Cloud servers are better placed at `/opt/CaosBioGuard`; edges can use `~/CaosBioGuard`. The path only affects the `cd` in commands, not program logic.

If you see `git-lfs: command not found`, install `git-lfs` per 3.1 first; missing model files are reported explicitly by the deployment self-check.

### 3.3 Create the virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements/requirements-edge.txt
pip install -r requirements/requirements-web.txt
```

On 64-bit Raspberry Pi, PySide6 usually installs directly. If pip reports "no aarch64 wheel", use the system package:

```bash
sudo apt install -y python3-pyside6.qtwidgets
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
```

Then install the remaining dependencies. Never end up with two PySide6 versions at once.

### 3.4 Self-check

```bash
python deploy/install.py
python deployment.py
```

On Debian / Ubuntu you can save typing with the bundled one-stop script:

```bash
bash deploy/install.sh --deps
```

It creates `.venv`, installs system and Python dependencies, prepares `edge.ini` and `cloud.ini` and runs the self-check; use `--deps` on first deployment and plain `bash deploy/install.sh` for later upgrades. Other distributions should install system packages per 3.1 first, then run `python deploy/install.py --install-deps`.

### 3.5 Starting on Linux (general)

With a desktop environment (an edge that needs a screen):

```bash
python deploy/start.py --check
python deploy/start.py
```

Pure cloud / headless server (no camera and no UI):

```bash
python deploy/start.py --check
python deploy/start.py
```

`start.py` pre-checks and then hands over to `launch.py`; `services` decides whether it starts the backend, the terminal UI, or both.

Long-running via systemd (pure cloud example):

```ini
[Unit]
Description=CaosBioGuard
After=network-online.target

[Service]
WorkingDirectory=/opt/CaosBioGuard
ExecStart=/opt/CaosBioGuard/.venv/bin/python /opt/CaosBioGuard/deploy/launch.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now caosbioguard
```

An edge's UI needs a graphical session, so prefer desktop autostart (`python deploy/install.py --autostart`) or the Raspberry Pi `run_all.sh`; never force a Qt UI to start from a systemd service without `DISPLAY`.

### 3.6 Raspberry Pi differences (same codebase)

Beyond the Linux steps above, on Raspberry Pi:

- Use 64-bit Raspberry Pi OS, not 32-bit;
- Cameras go through `libcamera`; after connecting the camera run `libcamera-hello` to confirm it produces an image;
- If pip lacks an aarch64 PySide6 wheel, install `python3-pyside6.qtwidgets` via apt per 3.3 and add `--system-site-packages` to the venv;
- Use the `deploy/pi/` scripts to start, stop and emergency-restart.

```bash
cd ~/CaosBioGuard    # replace with your actual directory
bash deploy/pi/run_all.sh
```

The script handles automatically:

- Showing on screen when a graphical desktop exists (`DISPLAY=:0`);
- Running headless when there is no desktop;
- Chinese IME environment variables;
- Writing logs to `logs/launcher.log` and `logs/web_admin.log`.

Stop:

```bash
bash deploy/pi/stop_all.sh
```

Clear the breaker and restart:

```bash
bash deploy/pi/wake.sh
```

> `stop_all.sh` may also end your current SSH session, which is normal. SSH back in and start again.

---

## 4. Demo mode: get the system running without a camera

Demo mode is not a fifth deployment; it is just "the edge uses the demo UI and falls back to a demo picture when there is no camera". Purpose: first confirm dependencies, UI, backend and database are all fine.

### 4.1 Look at the production UI only (lightest)

No camera, no inference, no backend:

```powershell
python -m sideUI.terminal --preview --windowed --width 1280 --height 800
```

You will see the production terminal's recognition view. This mode only verifies the UI can be drawn.

It roughly looks like this (sample data):

![Production terminal recognition view](screenshots/terminal/01-stage-hidden-pass.png)

### 4.2 Full demo (recommended)

```powershell
python deploy\launch.py --ui kiosk
```

It starts:

- The local web backend: `http://127.0.0.1:6100/`
- The kiosk demo UI

With no camera, the kiosk switches to the built-in demo picture after about 1.4 seconds. At that point:

- The camera lamp is grey, which is normal;
- The demo picture **does not perform face recognition**; it is only a placeholder;
- The relay is in simulator mode by default and never really unlocks a door.

### 4.3 What you can see in the demo

1. The kiosk top bar shows engine, camera and cloud-edge status;
2. The bottom navigation has recognition, enrolment, multi-modal, records and administration;
3. The admin page asks you to set an admin PIN the first time;
4. Browsing `http://127.0.0.1:6100/` lets you log into the console;
5. The console's face management can upload a face photo to seed the person database.

### 4.4 What demo mode cannot prove

- That the camera delivers frames;
- That the face model can recognise;
- That a real relay/lock opens;
- That cloud-edge sync works on another machine.

Those must be verified with a real camera and two separate machines.

---

## 5. Logging into the console for the first time

### 5.1 Open the address

Local machine:

```text
http://127.0.0.1:6100/
```

Another computer on the same LAN:

```text
http://<this machine's IP>:6100/
```

For example `http://192.168.1.50:6100/`.

### 5.2 Find the initial password

The console admin password is **not a fixed default**. Only when `Token` / `Salt` under `[WebAdmin]` are empty and the backend starts for the first time does it generate a random 24-hex-character password and print it to the log:

```text
WEB ADMIN INITIAL PASSWORD: 0123456789abcdef01234567
```

The configuration file stores a hash, not the plaintext, so **the password can never be read from `cloud.ini`**. If this machine was migrated from an old one, `Token` / `Salt` come along, nothing is regenerated at startup and no new initial password is printed; keep using the pre-migration password.

#### Windows

Open PowerShell in the repository directory:

```powershell
Select-String -Path .\logs\web_admin.log -Pattern "WEB ADMIN INITIAL PASSWORD" | Select-Object -Last 1
```

If the log is long, look at the last lines:

```powershell
Get-Content .\logs\web_admin.log -Tail 80
```

#### Linux / Raspberry Pi

```bash
cd /path/to/CaosBioGuard          # on Raspberry Pi usually /home/pi/venvs
grep -n "WEB ADMIN INITIAL PASSWORD" logs/web_admin.log | tail -1
```

If it is not there, first check whether the backend actually started:

```bash
tail -80 logs/web_admin.log
```

#### systemd-hosted pure cloud

If you started it as a "pure cloud systemd" service, stdout went to the journal rather than `logs/web_admin.log`:

```bash
sudo journalctl -u caos-cloud --no-pager | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

Use whatever unit name you actually created, e.g. `caos-cloud` or `caos-bioguard`.

#### Docker

```bash
docker logs <container-name> 2>&1 | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

For example use `caos-web` if that is the container name. *(Docker is **unverified and not recommended** for deployment in v0.10.39-dev; this command is kept only for legacy containers you already run.)*

#### Which machine to check in cloud-edge mode

- **Same host `services=cloud,edge`**: the local edge web backend and cloud console use the same `cloud.ini` `[WebAdmin]` login credential on this machine, so there is only one admin password; check that machine's log;
- **Cloud and edge deployed separately**: the browser logs into the cloud backend, so you must check the **cloud machine's** `logs/web_admin.log`; an edge's log holds the edge's own password, not the cloud's;
- If `WEB ADMIN INITIAL PASSWORD` is absent, this machine was not the first generation (it already has `Token/Salt`), or the log was cleared/rotated. Do not restart repeatedly; first confirm whether the pre-migration password applies, and if it is genuinely lost reset it per 5.3.

**If you only have an external browser and no SSH / cloud console / container log access, this version cannot show you that password from the browser.** Ask the deployer, or reset it on the cloud machine per 5.3. Never post the password from the log into chat groups, tickets or public docs.

The password is printed only once at first generation; the log file usually keeps the line unless it is cleared or rotated. Change the password right after logging in.

### 5.3 What if the password is lost

Precondition: you can edit files and restart services on the **cloud machine**. With only a browser and no machine access, this version has no remote "recover password" entry.

1. Back up the configuration first:

   ```bash
   cp cloud.ini cloud.ini.bak
   ```

2. Stop the backend:
   - Windows: close the launch window;
   - Raspberry Pi: `bash deploy/pi/stop_all.sh`;
   - user-service / autostart-managed process: stop the launch PID belonging to this repo (check `dd/instance.json`), or `sudo systemctl stop caos-cloud` **only if you manually created that unit**.

3. Open `cloud.ini`, find `[WebAdmin]` and delete the `Token` and `Salt` lines, or clear their values. Match the actual case in the file, commonly `token` / `salt`:

   ```ini
   [WebAdmin]
   host = 0.0.0.0
   port = 6100
   # token and salt deleted or left empty
   ```

4. Restart to generate a new password:

   ```bash
   python deploy/start.py
   ```

   For a systemd cloud use:

   ```bash
   # Only if you manually created /etc/systemd/system/caos-cloud.service: sudo systemctl start caos-cloud
   # Otherwise simply: python deploy/start.py
   ```

5. Look up `WEB ADMIN INITIAL PASSWORD` again with the command from 5.2, and change the password immediately after logging in.

If you would rather not edit the ini by hand, one command does it (still requires machine access):

```bash
# random 24-hex password (recommended)
python scripts/reset_admin_password.py --random

# pick the config / see what would change only
python scripts/reset_admin_password.py --config cloud.ini --random --dry-run
```

It backs up `cloud.ini`, writes a PBKDF2 hash and prints the new password **once**; restart the backend afterwards. The old `generate_admin_token.py` is replaced by this script (it emitted MD5 and still needed a manual paste).

Notes:

- Never write a plaintext password into the configuration; the system stores a hash, so a plaintext value has no effect.
- On a same-host `services=cloud,edge` you are resetting that shared backend password; with cloud and edge deployed separately only the machine you touch is affected.
- Anyone who can read `cloud.ini` and the logs could already reset the password, so tighten configuration file permissions (`chmod 600` on Linux) and never commit them to Git.

### 5.4 First-login welcome dialog

The first login shows a dialog explaining "single machine / cloud-edge integrated / cloud-edge split".

**It is explanatory only and never changes your deployment configuration.** Click "Skip for now, use single-machine mode". What really decides the role is `services` in `cloud.ini` (and in `edge.ini` when an edge role is present).

### 5.5 Changing the password

Top-right user menu → **Change password**, or **System settings → Security settings**.

The security page now asks for the **current password** as well: a hijacked session must not be able to rotate the credential with a valid cookie alone, otherwise an attacker could lock the real administrator out while the log shows an ordinary settings change. The stored value is a PBKDF2-SHA256 hash.

Use a random string of 16+ characters, never `123456`.

### 5.6 Terminal admin PIN

The production terminal uses a hidden entry by default:

1. Move the mouse to the "Administrator" button in the bottom-right corner;
2. Hold for about 1.1 seconds;
3. The first time it asks you to set a 4–8 digit PIN;
4. Afterwards you enter the PIN.

Forgot the PIN — three ways, pick what the site allows:

- **Edge online**: Security settings → Terminal admin PIN → *Clear terminal PIN*. It only clears; the next entry still asks the person on site to set a new PIN. If the edge UI is not running the request is rejected, so there is never a "thought it was cleared but it wasn't" state.
- **Machine access**: `python scripts/reset_admin_password.py --target pin`, then restart the edge.
- **File only**: stop the service, clear `[Terminal] admin_pin=` in `edge.ini`, restart and set it again.

The kiosk demo UI's PIN is `[Kiosk] admin_pin`; the script and the panel clear it too (otherwise the terminal falls back to the old value).

---

## 6. The four deployment shapes (the important part)

Remember one principle first:

> **One codebase; every machine can hold the full repository; change only `services` in `edge.ini` / `cloud.ini` (and remove `edge.ini` on pure cloud hosts), never maintain two code copies.**

By default every machine pulls the full repository and you never hand-pick files; a missing module usually only surfaces at runtime. Only trim to the boundaries of `deploy/Dockerfile.web` / `Dockerfile.edge` when building container images where size is a hard constraint.

### 6.0 Quick configuration table for the four shapes

| Shape | `services` | `[Cloud] enabled` | `[Sync] endpoint` | UI? |
|---|---|---|---|---|
| ① Cloud only | `cloud` | `false` | May be empty | No |
| ② Edge only | `edge` | `false` | Empty | Yes |
| ③ Same host | `cloud,edge` | `false` | `http://127.0.0.1:6100/api/sync/events` | Yes |
| ④ Mixed main machine | `cloud,edge` | `false` | Loopback | Yes |
| ④ Mixed extra edge | `edge` | `true` | Cloud address | Yes |

`[Cloud] enabled` means exactly one thing: **whether this edge proxies writes to a remote cloud.**

- Same-host deployment: the cloud is itself, so `false`, using the local database;
- Extra edge: `true`, which starts command polling and cloud proxying;
- Edge-only offline: `false`.

One easy trap: `[Cloud] enabled=true` does not automatically mean "use MySQL". The program looks at `[MySQL] Password`:

- No MySQL password → keep using local SQLite and only do cloud-edge sync (which is the extra-edge case);
- MySQL password configured → use the cloud MySQL face database (only needed for a large pure-cloud database).

To force a choice, add a line under `[Cloud]`:

```ini
FaceStore = auto    ; auto / local / cloud
```

Beginners should keep `auto`. Write `cloud` only when you really need the MySQL database, and make `[MySQL]` work first or the backend cannot connect.

### 6.0.1 How files are actually placed

One source tree; it does not fork into "cloud edition / edge edition". Put the full repository on every machine and let `services` control processes, so "missing module, runtime error" never happens.

```text
CaosBioGuard/
├─ deploy/
│  ├─ launch.py              shared entry point for all roles
│  ├─ start.py               preflight + one-click start
│  ├─ pi/                    edge start/stop/wake
│  └─ Dockerfile.web/edge    optional containers
├─ sideUI/                   terminal UI (edge only)
│  ├─ terminal/              production terminal
│  └─ kiosk/                 demo terminal
├─ web_admin/                cloud backend + edge local backend (shared)
├─ biometrics/               recognition and sync protocol (shared)
├─ managers.py               data layer, cloud-edge proxy (shared)
├─ models/                   face models (shared)
├─ notify/ registry/ agent_tools/   backend dependencies
├─ requirements/             dependency lists
├─ dd/                       runtime database (per machine)
├─ logs/                     runtime logs (per machine)
├─ edge.ini                  edge / terminal runtime configuration (never keep on pure cloud)
├─ cloud.ini                 web / cloud runtime configuration
└─ docs/ tests/              can be deleted
```

**Stop hand-picking files by role.** Clone everything; every machine uses the same source and `[Deployment] services` decides which processes start. Trimming looks like it saves space but easily drops a template or module that only fails at runtime, and troubleshooting costs far more than the few hundred MB.

One-stop from scratch on Debian / Ubuntu:

```bash
git clone <repo-url> CaosBioGuard
cd CaosBioGuard
bash deploy/install.sh --deps    # venv + system deps + Python deps + config + self-check
python deploy/start.py --check  # confirm role and config errors (does NOT check port usage)
python deploy/start.py          # start per services
```

On other distributions replace `install.sh --deps` with:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python deploy/install.py --install-deps
```

Truly one command (Debian/Ubuntu):

```bash
git clone <repo-url> CaosBioGuard && cd CaosBioGuard && bash deploy/install.sh --deps && python deploy/start.py
```

`install.sh` handles the environment and `start.py` handles preflight and start; both can be re-run and neither overwrites existing `dd/` data.

Three sentences to remember:

1. **Pull everything, never trim by hand**; use `services` to control the role;
2. **An edge must include `web_admin/`**, otherwise its local backend cannot start and nobody can add people offline;
3. **The cloud never edits edge files directly**; cross-side actions go through sync commands that edges acknowledge.

### 6.1 Shape ①: cloud only

#### Who it suits

- You have a server/cloud host and no camera;
- You want the central console first and door machines later;
- You only want centralised people, records and conflict auditing.

#### Who it does not suit

- Anyone wanting to unlock a door by face on this machine. It has no camera and no terminal UI.

#### Configuration

Edit `cloud.ini` in the project root (for pure cloud; never create or edit deprecated `config.ini`):

```ini
[Deployment]
operation_mode = online
network_scope = lan
services = cloud
cloud_id = caos-cloud-01

[Cloud]
enabled = false

[WebAdmin]
host = 0.0.0.0
port = 6100
protocol = http

[Sync]
device_id = caos-cloud-01
secret = replace-with-your-own-long-random-string
```

Notes:

- Even a pure cloud needs `[Sync] secret`, otherwise edge reports are rejected (the server returns "secret not configured");
- `endpoint` may stay empty for a pure cloud; it never reports outbound;
- In production never use the default token; change the password right after first start.

#### Installation

Same as the Windows/Linux steps; installing the full dependency set is recommended:

```bash
python deploy/install.py --install-deps
```

#### Starting

**Foreground trial (recommended first):**

Windows:

```powershell
$env:FLASK_ENV='production'
$env:FLASK_PORT='6100'
.\.venv\Scripts\python.exe -m web_admin.app
```

Linux:

```bash
FLASK_ENV=production FLASK_PORT=6100 .venv/bin/python -m web_admin.app
```

Seeing `Starting PRODUCTION server on http://0.0.0.0:6100` means it started. Do not close this window; closing it stops the backend.

**Long-running (systemd recommended on Linux):**

For a pure cloud the cleanest option is systemd hosting the web backend directly; `launch.py` now supervises the backend without exiting, but the extra parent process adds nothing:

```ini
# /etc/systemd/system/caos-cloud.service
[Unit]
Description=CaosBioGuard Cloud
After=network-online.target

[Service]
Type=simple
User=caos
WorkingDirectory=/opt/CaosBioGuard
Environment=FLASK_ENV=production
Environment=FLASK_PORT=6100
ExecStart=/opt/CaosBioGuard/.venv/bin/python -m web_admin.app
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Replace `User=caos` and `/opt/CaosBioGuard` with the real user and path on your machine; if there is no `caos` user, use your own login user.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now caos-cloud
sudo systemctl status caos-cloud
```

#### Verification

```bash
curl -s http://127.0.0.1:6100/api/health
```

Should show:

```json
{"ok":true,"service":"caos-web-admin","services":["cloud"]}
```

Open `http://<server-ip>:6100/` in a browser; being able to log in means success.

#### Common misconceptions

- Looking for a camera page on a pure cloud and concluding "the camera will not open": the cloud never attaches a local camera, it only proxies edge camera APIs.
- A pure cloud with no edges has an empty person database, which is normal.
- Never set `services=cloud,edge` on a pure cloud — it tries to start a UI, and servers have no desktop.

---

### 6.2 Shape ②: edge only

#### Who it suits

- A single access machine;
- No server and no internet on site;
- A requirement that people can be added, recognition run, doors opened and records queried while offline.

#### Configuration

```ini
[Deployment]
operation_mode = offline
network_scope = lan
services = edge

[Cloud]
enabled = false

[Sync]
endpoint =
device_id = caos-edge-01
secret =

[WebAdmin]
host = 0.0.0.0
port = 6100
```

Notes:

- An empty `endpoint` means no cloud reporting at all;
- `[Cloud] enabled=false`;
- All data is authoritative in the local `dd/`;
- The local backend still exists, so browsing to port 6100 on this machine manages people.

#### Starting

```bash
python deploy/launch.py
```

It starts A (UI) + B (local backend).

On an ordinary Linux desktop `python deploy/start.py` is enough; on Raspberry Pi use the all-in-one script:

```bash
bash deploy/pi/run_all.sh
```

#### Verification

```bash
curl -s http://127.0.0.1:6100/api/health
```

Should show:

```json
{"ok":true,"service":"caos-web-admin","services":["edge"]}
```

Then confirm:

- The terminal UI appears;
- Port 6100 on this machine allows login;
- Face management can add a person;
- Unplug the network cable and scan again: recognition and records still work.

#### Where the data lives

| Content | Location |
|---|---|
| Face database | `dd/records.db` |
| Face images | `sideUI/face_images/` |
| Access events | `dd/kiosk_events.db` |
| Attendance | `dd/attendance.db` |
| Pending sync queue | `dd/sync_outbox.db` (only used in cloud mode) |
| Admin face | `dd/admin_face.npz` |

#### Common misconceptions

- Assuming "edge only" has no backend and deleting `web_admin/`. **Do not delete it**; the edge's local B is exactly that.
- Setting `[Cloud] enabled` to `true` without a cloud address: startup complains about a missing endpoint/secret. Keep it `false` for an offline standalone machine.

---

### 6.3 Shape ③: edge + cloud on one host

#### Who it suits

- One machine that both recognises faces and serves the console;
- Single sites, PoCs, temporary projects;
- No wish to maintain a separate server.

#### Configuration

```ini
[Deployment]
operation_mode = online
network_scope = lan
services = cloud,edge
cloud_id = caos-main-01

[Cloud]
enabled = false

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
device_id = caos-main-01
secret = replace-with-your-own-long-random-string

[WebAdmin]
host = 0.0.0.0
port = 6100
```

#### Starting

```bash
python deploy/launch.py
```

On Raspberry Pi use the all-in-one script:

```bash
bash deploy/pi/run_all.sh
```

#### Verification

```bash
curl -s http://127.0.0.1:6100/api/health
```

Should show:

```json
{"ok":true,"service":"caos-web-admin","services":["cloud","edge"]}
```

The startup log should contain a line like:

```text
[launch] root=... services=cloud,edge ui=terminal port=6100
```

#### Why this shape cannot be "half online"

A same-host deployment has only one backend B. When cloud pages call edge APIs they go over `127.0.0.1:6100` loopback to that same B.

Therefore:

- If the backend is up, both cloud and edge are up;
- If the backend dies, both die together;
- There is no "cloud online, edge offline" half-and-half state.

#### Common misconceptions

- Setting `[Cloud] enabled` to `true` on a same-host deployment. That makes the edge treat itself as a split client and proxy to a cloud, which is usually not what you want. Keep it `false`.
- Configuring a remote endpoint on a same-host deployment. Keep loopback unless you really are connecting another cloud.

---

### 6.4 Shape ④: edge + cloud + extra edges (mixed)

This is the proper shape for multiple door machines.

#### Role assignment

| Machine | Role | services |
|---|---|---|
| Main machine/server | Global cloud + its own door machine | `cloud,edge` |
| Door machine 1 | Extra edge | `edge` |
| Door machine 2 | Extra edge | `edge` |

Rules:

- **There is exactly one global cloud**;
- Each edge has its own local database;
- Edges keep opening doors while offline and re-upload after recovery;
- The cloud never edits edge files; cross-side operations go through a command queue.

#### Step 1: configure the main machine

```ini
[Deployment]
operation_mode = online
network_scope = lan
services = cloud,edge
cloud_id = caos-main-01

[Cloud]
enabled = false

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
device_id = caos-main-01
secret = the-same-long-random-secret

[WebAdmin]
host = 0.0.0.0
port = 6100
protocol = http
```

Generate a secret first. Linux:

```bash
openssl rand -hex 24
```

Windows PowerShell:

```powershell
-join ((1..48) | ForEach-Object { '{0:x}' -f (Get-Random -Max 16) })
```

Paste the result verbatim into the main machine's `[Sync] secret`. **Every edge must use the same one.**

#### Step 2: configure each extra edge

For door machine 1, for example:

```ini
[Deployment]
operation_mode = online
network_scope = lan
services = edge

[Cloud]
enabled = true

[Sync]
endpoint = http://<main-machine-IP>:6100/api/sync/events
device_id = caos-edge-01
secret = the-same-long-random-secret

[WebAdmin]
host = 0.0.0.0
port = 6100
```

Door machine 2 differs only in `device_id = caos-edge-02`.

Notes:

- `endpoint` is the **main machine's** address, not `127.0.0.1`;
- `device_id` must be unique;
- `secret` must match the main machine exactly, including no leading or trailing spaces;
- An extra edge's `[Cloud] enabled` must be `true`, otherwise command polling never starts;
- Write-proxy and reconciliation addresses are derived from `[Sync] endpoint`, so `[Cloud] host` does not need filling in separately.

#### Step 3: startup order

1. Start the main machine first (the cloud must be alive);
2. Wait until `http://<main-machine-IP>:6100/` opens;
3. Then start each edge;
4. After each edge starts, check its local log for successful sync.

#### Step 4: verify sync

**On the edge itself:**

```bash
curl -s http://127.0.0.1:6100/api/health
```

Should be `services:["edge"]`.

**On the main machine:**

```bash
curl -s http://127.0.0.1:6100/api/health
```

Should be `services:["cloud","edge"]`.

**Create an event on the edge:**

Scan an unregistered face, or add a person to the local database and delete them again. Then check the edge log:

```bash
tail -50 logs/web_admin.log
```

You should see outbox flush, `sent`, `acked` and similar records.

**Check statistics in the cloud:**

Check the cloud `logs/web_admin.log` / sync records table, or open `http://<cloud-ip>:6100/api/sync/stats` **in a browser already logged in as an admin**.

Note: `/api/sync/stats` checks the login session only — **not** HMAC headers. A bare `curl http://127.0.0.1:6100/api/sync/stats` is answered with `302` redirect to `/login` by the global auth guard (or `401` at the view layer), and no statistics are exposed. That is expected security behaviour, not a sync failure. Ordinary users should just use the Web pages and logs.

#### Step 5: offline drill

1. Unplug the edge's network cable;
2. Scan a face and confirm recognition and unlocking still work;
3. Confirm records still accumulate locally;
4. Plug the cable back in and wait 10–30 seconds;
5. Cloud statistics increase and the edge log shows successful re-upload.

This step is mandatory. Leaving everything plugged in proves nothing about offline capability.

#### Step 6: conflict handling

Conflicts only occur when "the same person is modified on both edge and cloud".

1. Cloud console → System settings → General settings → Cloud-edge conflict handling;
2. The page lists `pending` conflicts;
3. Choose "keep local" or "use cloud";
4. The cloud writes the decision as a command, and the edge polls it within 10 seconds;
5. Only after the edge acknowledges does the cloud mark the conflict `resolved`.

If the page stays on "waiting for edge execution":

- Check whether the edge's `[Cloud] enabled` is `true`;
- Check whether the edge can reach the cloud endpoint;
- Check whether both secrets match;
- Check whether the two machines' clocks differ by more than 5 minutes.

#### How files are placed in mixed mode

Put the full repository on every machine; do not trim.

Mixed mode is also **fully cloned**; never delete directories by hand because of a table like this. Keeping `sideUI/` does not make the cloud open a camera — only `services` decides — while accidentally deleting `web_admin/` leaves an edge without its local backend.

**The cloud never opens a local camera, but you do not need to delete `sideUI/` for that; an edge's local backend is `web_admin/`, which must never be deleted.**

### 6.5 What if you discover two clouds

The system does not elect a primary automatically and does not merge automatically. Two runs with `services=cloud` fork events and people.

Take stock of each candidate machine:

```bash
python deployment.py
curl -s http://127.0.0.1:6100/api/health
```

Check whether `services` includes `cloud`, and whether their `cloud_id` values differ.

Handling order:

1. Choose one **official cloud**: the one with the most complete data, a stable address and that you confirm you want to keep;
2. Stop the other:

   ```bash
   bash deploy/pi/stop_all.sh
   # Non-Pi: stop the old launch.py PID belonging to this repo (check dd/instance.json first)
   ```

3. **Do not delete** the old cloud's `dd/`; keep it for reference;
4. Point every edge's `[Sync] endpoint` at the official cloud and change `secret` to the official cloud's secret;
5. Restart all edges and watch whether the outbox re-uploads;
6. Rename the old cloud to something explicit (e.g. `services=edge`, or just retired) and never start it again.

Do not:

- Keep both as `cloud` and claim "they are already unified";
- Copy `dd/` over the other machine while online;
- Give both clouds the same `device_id` to pretend they are one.

### 6.6 What if one machine starts two edge instances

Normally it cannot: `deploy/launch.py` locks `dd/instance.lock` at startup, and a second instance exits immediately (exit code 3) printing the first instance's PID/role. The holder details are in `dd/instance.json`.

If two already exist:

```bash
pgrep -af "[d]eploy/launch.py"
ss -lntp | grep 6100
cat dd/instance.json
```

Handle it:

```bash
bash deploy/pi/stop_all.sh
bash deploy/pi/wake.sh
```

On Windows close the extra windows, or kill by PID:

```powershell
Stop-Process -Id <PID> -Force
```

Only after confirming no `launch.py`/UI process remains should you consider deleting `dd/instance.lock` and `dd/instance.json`. **Deleting the lock while the process is alive does not help and lets the next instance bypass the check.**

Multiple edges require multiple machines/VMs, each with its own `services=edge` and a distinct `device_id`.

### 6.7 Can the console switch the run mode at runtime?

**You cannot switch `services` directly.** Neither the edge backend nor the cloud backend has a button to turn cloud into edge or vice versa; `services` decides the process tree (whether to start the UI, the cloud backend, the sync client), so the machine must be restarted after a change.

What the console can change are "connection parameters", not "this machine's role":

- General settings → Cloud-edge sync: change `[Sync] endpoint`, `device_id` and secret; saved into the active ini (`edge.ini` on an edge, `cloud.ini` on pure cloud); the sync client only picks up new settings after a restart;
- The cloud can push business configuration to edges (e.g. attendance/access mode), but that is not a deployment role change;
- The console no longer offers one-click wake or whole-stack restart buttons; restarting requires running the startup script / systemd on the machine.

Correct steps to switch `services`:

1. Confirm whether the target machine should run `cloud`, `edge` or `cloud,edge`;
2. Back up `edge.ini` / `cloud.ini` and `dd/`;
3. Change `[Deployment] services` and check `[Cloud] enabled` and `[Sync] endpoint`;
4. Stop the old instance, re-run `python deploy/start.py --check`, then start;
5. Use `/api/health` to confirm the returned `services` matches the configuration.

Never edit `services` while running and expect the old process to morph; it does not reload the process tree, which easily creates the illusion that "config says edge but a cloud backend is still running".

### 6.8 Migrating devices/data: source, configuration and data are separate

**Copying only the source is not enough.** The source is just the program; what makes a machine "still the same system" is the identity/secrets in `edge.ini` / `cloud.ini` plus runtime data such as `dd/`.

First separate three layers:

| Layer | Content | How to migrate |
|---|---|---|
| Source | Repository code, `models/` | `git clone` + `git lfs pull` on the new machine; never copy `.venv/` across systems |
| Configuration | `edge.ini` (for edge role) and `cloud.ini` | Keep both on the same host and align `services`; adjust `cloud_id`, `device_id` and endpoint per host; pure cloud target must not keep a stray `edge.ini` |
| Data | `dd/`, `sideUI/face_images/`, `web_admin/uploads/` | Back up/restore as a whole after stopping services; never copy a single SQLite file that is being written |

#### Directories that must be migrated

- `dd/`: person/face database, attendance, access events, `sync_outbox.db`, `sync_inbox.db`, capture versions, admin face, etc.;
- `sideUI/face_images/`: face images;
- `web_admin/uploads/`: console attachments;
- `edge.ini` / `cloud.ini` (whichever exists): role, secrets, device ID;
- `models/`: can be re-pulled via LFS; copying from the old machine is unnecessary.

Do not migrate:

- `.venv/`: not portable between Windows/Linux or x86_64/arm64;
- `dd/instance.lock`, `dd/instance.json`: they make the launcher on the new machine think an instance already exists;
- `dd/launcher_blocked.json`: an old breaker marker the new machine does not need;
- `logs/`: useful for troubleshooting but not business data.

#### Copying SQLite safely

The safest approach is to stop the old machine and backend, then copy `dd/` as a whole. When downtime is impossible, use the SQLite backup command rather than copying a `.db` that is being written:

```bash
sqlite3 dd/records.db ".backup '/tmp/records.db.bak'"
sqlite3 dd/attendance.db ".backup '/tmp/attendance.db.bak'"
```

If the directory contains `-wal` / `-shm` files, either stop writes and copy them too, or use `.backup`; never copy only the main `.db`.

> **Keys and database consistency when migrating**:
> - Moving the **same local SQLite DB files** (`dd/`): keep `[Security] encryptionkey` **identical** to the old files (copy `edge.ini` / `cloud.ini` along), otherwise stored Fernet templates cannot be decrypted.
> - Syncing templates **online** into a fresh local DB from the cloud: `encryptionkey` **may differ** between machines (templates are re-encrypted by the receiver), but **`Sync.secret` must be identical** to the cloud and the device must be approved in `/device_management`.

#### Cloud migration

1. Stop the old cloud, back up `dd/` and `cloud.ini` (plus `edge.ini` if present);
2. If MySQL is used: back up the database with `mysqldump --single-transaction`; sync the R2/S3 bucket separately;
3. Configure the new cloud with `services=cloud`, a new unique `cloud_id` and the original `[Sync] secret`;
4. After starting, check `/api/health`, login, person count and record count;
5. Point every edge's `[Sync] endpoint` at the new cloud and confirm the outbox re-uploads;
6. Keep the old cloud stopped; never have two clouds serving edges at once.

Note: if the cloud uses MySQL + R2 for the face database, you migrate MySQL and object storage, not overwrite them with an edge's `dd/records.db`.

#### Edge migration

- **New hardware, same device identity**: stop the old machine → back up `dd/`, `sideUI/face_images/`, `edge.ini` and `cloud.ini` → restore on the new machine → keep the same `device_id`;
- **New device, new identity**: use a new `device_id` and do not overwrite the new device's history with old `dd/`; import the person database separately if it must be kept, and leave attendance history on the old device/cloud;
- Before migrating, let the old edge's outbox drain if possible; if the old machine is dead, copy `sync_outbox.db`, re-upload after the new machine starts and the cloud deduplicates by idempotency key;
- The new machine's camera index/backend may differ; check with `python deployment.py` and the console camera page first;
- Never have two machines with the same `device_id` online at once, or events and conflicts duplicate.

#### Mixed migration order

Migrate the cloud first, then the edges, and retire the old cloud last:

1. Stop writes on all machines and back up;
2. Bring up the new cloud and confirm login and event reception;
3. Restore each edge's data, change endpoint/secret, start it and confirm re-upload;
4. Only after all edges point at the new cloud, retire the old cloud;
5. Keep the old `dd/` for a while; never delete it on the spot.

#### Can I just copy the whole project directory?

On the same OS and architecture, with services stopped, copying the whole directory (including `.venv`, `dd/`, `edge.ini` and `cloud.ini`) to a new machine usually works, but three extra steps are required:

1. Delete `dd/instance.lock` and `dd/instance.json` on the new machine;
2. Change `device_id`/`cloud_id` to avoid clashing with the old machine;
3. Confirm `[Security] encryptionkey` is unchanged, otherwise encrypted fields in the old data cannot be decrypted.

Across Windows/Linux or x86_64/arm64, never copy `.venv`; rebuild the virtual environment. Source and data can move, but the interpreter and binary dependencies must be reinstalled.

### 6.9 One-command migration tool: back up first, then push or package

Manual migration steps easily miss files. The repository now provides `deploy/migrate/`, which writes migration packages to `migrations/` in the root by default (Git-ignored) and never touches source or `.venv`.

Run from the repository root:

```bash
# 1. Back up and package only: produces migrations/caos-migrate-*.tar.gz
python -m deploy.migrate backup

# 2. See what is inside
python -m deploy.migrate inspect migrations/caos-migrate-xxx.tar.gz

# 3. Restore locally (overwrites dd/, faces and uploads; restores edge.ini / cloud.ini by default)
python -m deploy.migrate restore migrations/caos-migrate-xxx.tar.gz --yes

# 4. Push to the target machine and restore remotely
python -m deploy.migrate push pi@192.168.1.20 --apply --target-dir /home/pi/venvs
```

`push` order is "package locally first, then scp". So when the target's SSH/SCP is unreachable, there is no network, or the target's code is too old, a complete migration package still remains locally — there is never a "migration failed and no backup" situation. Failure output includes the manual restore command.

Preconditions for restoring on the target:

- The target has cloned the same repository including `deploy/migrate/`; update older versions first;
- The target's services are stopped, or add `--stop-remote` so the tool runs `deploy/pi/stop_all.sh` first;
- Linux targets default to `python3`; Windows can use `--remote-python python`;
- If an instance is still running on the target the tool reads the PID from `dd/instance.json` and refuses to overwrite, protecting the live database.

Restore takes a `migrations/caos-rollback-*.tar.gz` snapshot of the target first by default, then verifies sha256 from `manifest.json` before replacing data. Add `--no-config` when the target's identity must not be overwritten, which suits a "new device, new identity" edge migration.

The package contains: `edge.ini` and `cloud.ini` (present split ini files; legacy `config.ini` only as fallback), `dd/`, `sideUI/dd/`, `sideUI/face_images/`, `web_admin/uploads/`. When split ini files are restored and the target has an extra ini file absent from the package, that stale ini is moved to `migrations/retired-config-*/` (not deleted) so a leftover `edge.ini` cannot hijack `node_config_path()`. It excludes: source, `.venv/`, `dd/instance.lock`, `dd/instance.json`, `dd/launcher_blocked.json`; `logs/` is excluded by default and included with `--include-logs`.

**Note**: `edge.ini` / `cloud.ini` contains `[Security] encryptionkey`, the sync secret and database passwords, so migration packages must be stored as sensitive files — never commit them to Git or post them in public groups. MySQL and R2/S3 are still backed up separately per 6.8; this tool does not replace `mysqldump` or object-storage sync.

---

## 7. Day-to-day use

### 7.1 Production terminal UI

Default layout:

- The recognition view fills the screen;
- A bottom status bar: device name / three lamps / version and FPS;
- "Administrator" and "Exit" buttons in the bottom-right corner.

The three lamps:

| Lamp | Green | Grey |
|---|---|---|
| Face | Face model loaded | Model not loaded / failed |
| Camera | Camera delivering frames | No camera, picture is the demo state |
| Cloud | Cloud-edge channel connected | No cloud configured or not connected; local access still works |

Two green and one grey is common and does not affect local unlocking.

### 7.2 Entering the admin console

1. Hold "Administrator" for about 1.1 seconds;
2. Enter the PIN;
3. The console opens with pages: overview, people, attendance, parameters, appearance, system;
4. "Lock and return to recognition" is at the top right.

![Terminal console overview](screenshots/terminal/07-admin-overview.png)

Exiting the program:

- Short press "Exit" → enter the PIN;
- Hold "Exit" for 10 seconds → force quit (the button shows a yellow progress bar).

### 7.3 Adding a person on the terminal

1. Console → People;
2. Enter a name;
3. Click "Enrol face";
4. Face the camera and follow the prompts;
5. Save.

If it reports poor quality: dim lighting, a face that is too small, or too large an angle all fail. Move to a frontal, evenly lit environment.

### 7.4 Adding a person in the web console

1. Log into the console;
2. "Face management" on the left;
3. "Add face" at the top right;
4. Enter the name;
5. Choose the owning device:
   - "Global (all devices)" suits centrally managed people;
   - A specific device suits a person only one door machine should know;
6. Choose the business group (attendance/access) and list type;
7. Upload a photo with **exactly one frontal face**;
8. Save.

Note: in this version the edge treats its local database as authoritative. **To have a door machine recognise someone immediately, add the person in that edge's own console/terminal**; the cloud global database is mainly for aggregation, auditing and later distribution.

### 7.5 Switching camera positions

In the terminal console:

1. Console → Parameters;
2. Find "Camera position";
3. Click "Re-detect";
4. Pick one in the dropdown and check the small preview first;
5. Click "Apply this camera".

Capture restarts in a background thread and recognition pauses for about 1–2 seconds. Never run two programs fighting over the same camera.

### 7.6 Attendance mode

1. Console → Attendance;
2. Set operating purpose to "Attendance";
3. Choose fixed/flexible/hybrid;
4. Set the in-window, latest check-in, out-window and required hours;
5. Saving takes effect immediately.

Access events live in `dd/kiosk_events.db` and attendance in `dd/attendance.db`; the two are independent.

### 7.7 Records and statistics

Left side of the console:

- Record query: passes, rejects, strangers, alarms, etc.;
- Data statistics: aggregated by time/person;
- Runtime logs: backend logs.

### 7.8 Mobile

Open in a browser on the same LAN:

```text
http://<console-IP>:6100/m/
```

This is the PWA page, installable via "Add to Home screen". Public use requires HTTPS.

### Biometric and credential security rules (voice / signature / NFC — must read)

Unlike passwords, leaked biometric traits cannot simply be changed. Follow these rules on site:

1. **Voice = numeric challenge only**:
   - The only voice auth factor is **`voice_challenge`** (speak a freshly shown random numeric string — replayed recordings fail);
   - Free-reading **`voiceprint`** is for template storage only and is **forbidden** as an auth or web-login factor (saving such a policy returns an error);
   - **Edge voice must be captured live by a physical microphone** — neither the edge UI nor edge APIs allow importing WAV files. WAV import exists **only on Web cloud enrollment pages**;
   - If no microphone is plugged in, the system reports microphone unavailable honestly — it never records silence as a template. HDMI audio outputs on Raspberry Pi (`vc4hdmi*`) are playback devices, **not microphones**.
2. **Speakers only play prompts**: speakers output prompts/alerts and can be tested in the hardware panel; they are not an auth factor.
3. **Signatures use 4 separate input channels**:
   - Channels are **`mouse`**, **`touchpad`**, **`touch`** (finger / capacitive stylus on a touchscreen) and **`pen`** (pressure/EMR stylus) — samples are never mixed across channels;
   - Signing on a phone touchscreen in a Web browser belongs to the **`touch`** channel (not `mouse`);
   - Mouse strokes are faster and smoother while touchpad strokes pause more — **enroll 3 samples on the device you actually sign with**, and run calibration; do not expect templates enrolled with a mouse to accept touchpad handwriting blindly;
   - Natural pauses, thinking time, or redoing a stroke with a mouse are normal and will not force you to discard a finished signature.
4. **NFC is an auxiliary possession factor only**:
   - Ordinary IC card UIDs can be cloned by cards or simulated by phone NFC — NFC is **not** a biometric;
   - Allowed: `all` combinations pairing NFC with a biometric, such as **face + NFC**, **signature + NFC**, or **numeric voice challenge + NFC**;
   - **Forbidden**: standalone NFC-only unlock, entering/pasting a card number by hand as NFC proof, or putting NFC in an `any` rule — all rejected by server-side policy validation.
5. **Probe hardware before enrollment**: the Web biometrics/multi-modal panel shows what edge hardware is reported (camera, microphone, speaker, NFC reader, touch/input capabilities). Do not force hardware reported as absent/unsupported into live access policies, or on-site users will be locked out.

---

## 8. Operations

### 8.1 Start / stop / restart

**One-click start (recommended):**

```powershell
python deploy\start.py --check   # shows role and config errors only (no port check)
python deploy\start.py           # starts after preflight passes
```

`start.py` only does "preflight + start + single-instance lock"; it never installs dependencies, changes configuration or deletes data by itself.

**Direct start:**

```powershell
python deploy\launch.py
```

Closing the window stops it. To run in the background use `pythonw` or autostart; beginners should not hand-roll a service.

**Linux (non-Raspberry Pi):**

```bash
python deploy/start.py          # preflight + start
# restart by stopping this repo's old launch.py PID and running python deploy/start.py again
# (only if you hand-wrote caos-cloud.service yourself: sudo systemctl restart caos-cloud)
```

**Raspberry Pi all-in-one scripts:**

```bash
bash deploy/pi/run_all.sh     # start
bash deploy/pi/stop_all.sh    # stop
bash deploy/pi/wake.sh        # clear the breaker + restart
```

**Pure cloud:**

```bash
python autostart.py status
pgrep -af "[d]eploy/launch.py"
# Restart: stop the old launch.py PID belonging to this repo, then run python deploy/start.py
# (sudo systemctl restart caos-cloud works ONLY if you created that system unit manually)
```

**The console's one-click wake has been removed:**

The old button existed for the all-in-one dual-service case and easily misled people into thinking it could "wake an offline cloud from the edge". Now that `services` is explicit, the console offers no whole-stack restart and never wakes another machine.

When a restart is needed:

- Linux: SSH into the machine and run `bash deploy/pi/wake.sh` (local emergency restart only, not remote wake);
- Windows: close the launch window and run `python deploy\start.py` again;
- Pure cloud: stop the old launch.py PID belonging to this repo and run `python deploy/start.py` again (`sudo systemctl restart caos-cloud` only if you hand-created that unit);
- The whole service is unreachable: only SSH can help; console buttons were never able to.

### 8.2 Autostart on boot

The official no-sudo tool is **`autostart.py`** at the repo root (`deploy/install.py --autostart` / `--no-autostart` call the same mechanism):

```bash
python autostart.py enable     # enable autostart, prints JSON status
python autostart.py status     # inspect where autostart is installed
python autostart.py disable    # remove autostart entry
```

Where it installs per system (**never pass `--help`** to `autostart.py` — it has no argparse and treats it as `status`):
- Windows: `CaosBioGuard.cmd` in the user's Startup folder;
- Raspberry Pi / labwc: a managed block in `~/.config/labwc/autostart` (**keep it enabled, never comment it out**; on labwc autostart also brings up the local 8443 HTTPS proxy when certs exist);
- Other Linux desktops: XDG `~/.config/autostart/caos-bioguard.desktop`;
- Headless Linux servers: user-level `systemctl --user` service `caos-bioguard.service` + `loginctl enable-linger` (no sudo needed).

### 8.3 Three-layer status check

```bash
# 1. Configuration layer
python deployment.py

# 2. Runtime layer
curl -s http://127.0.0.1:6100/api/health

# 3. Startup log
grep '\[launch\]' logs/launcher.log | tail -1
```

The three must agree:

- `deployment.py` says `cloud` but `health` says `["cloud","edge"]`: you changed configuration but did not restart;
- `health` does not open: the backend is not up;
- No `ui=` in the log: only the backend started, no UI.

### 8.4 Where the logs are

| File | Content |
|---|---|
| `logs/launcher.log` | Launcher log (Raspberry Pi `run_all.sh` redirect) |
| `logs/web_admin.log` | Backend log, initial password, error stacks |
| `logs/run_all.log` | Raspberry Pi startup script log |
| `logs/selftest.log` | Self-check log (if present) |

When started manually on Windows the launcher writes to the console and the backend to `logs/web_admin.log`.

### 8.5 Upgrading

Always back up before upgrading.

```bash
# 1. Stop services
bash deploy/pi/stop_all.sh

# 2. Back up
tar czf ~/caos-backup-$(date +%Y%m%d).tar.gz \
  edge.ini cloud.ini dd sideUI/face_images web_admin/uploads

# 3. Pull code
git pull --ff-only

# 4. Add dependencies
.venv/bin/pip install -r requirements/requirements-edge.txt \
  -r requirements/requirements-web.txt

# 5. Validate
.venv/bin/python deployment.py

# 6. Start
bash deploy/pi/run_all.sh
```

On Windows replace the commands with `.\.venv\Scripts\python.exe` and `Compress-Archive`.

If `git pull` reports a conflict: **do not `git reset --hard`**; first check whether someone edited source on a production machine. Production machines should never have source edits.

### 8.6 Backup and restore

Back up:

```text
edge.ini
cloud.ini
dd/
sideUI/face_images/
web_admin/uploads/
```

Restore:

1. Stop services;
2. Use the same code version;
3. Put those four items back in place;
4. `python deployment.py`;
5. Start;
6. Log into the console and spot-check people, records and sync statistics.

`dd/` holds SQLite, so stop services before copying to avoid WAL inconsistency.

### 8.7 Disk and logs

Logs grow forever. Clean them periodically:

```bash
# Sizes only
du -sh logs dd sideUI/face_images

# Truncate logs (do not delete the directory)
: > logs/web_admin.log
: > logs/launcher.log
```

Never delete `dd/`; that is the database.

### 8.8 Time synchronisation

HMAC signatures allow ±300 seconds. A clock difference above 5 minutes makes sync return 401.

Linux:

```bash
sudo timedatectl set-ntp true
timedatectl status
```

Windows: Settings → Time & language → Set time automatically.

---

## 9. FAQ (look up by symptom)

### Q1: `python` is not recognised

Tick "Add Python to PATH" when installing Python, or use `py -3.11`.

### Q2: PowerShell refuses to activate the venv

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

This only affects the current window.

### Q3: `pip install` hangs or times out

Upgrade pip first, then switch to a domestic mirror. Do not run several pips at once. Compiled packages are very slow on Raspberry Pi; prefer system packages.

### Q4: Model files are only a hundred-odd bytes

They are Git LFS pointers, not models:

```bash
git lfs install
git lfs pull
```

**If you cloned from Gitee**: free Gitee repos do not serve LFS downloads, so `git lfs pull` fails with a permission message. Use either fix:

```bash
# Fix 1: pull models directly from GitHub (requires GitHub access)
git lfs pull https://github.com/mxwz/CaosBioGuard.git main

# Fix 2 (most reliable in China): copy the whole models/ directory from an already-deployed machine (e.g. a Raspberry Pi) into the project root
```

Finally run `.venv/bin/python deploy/install.py` and confirm it prints `[ok] 人脸模型就绪` rather than `[!!]`.

### Q5: Startup reports `ModuleNotFoundError`

Dependencies are incomplete, or only part of the files were copied during deployment. First:

```bash
python deploy/install.py --install-deps
```

If that does not help, check `logs/web_admin.log` for the missing module and add the file/dependency. **Never copy only `app.py` without the modules it newly imports.**

### Q6: Black screen / no picture

Check the camera lamp first:

- Grey: no camera or no frames, so the system falls back to the demo picture;
- Green but black picture: the camera is held by another program, or permissions are insufficient.

On Linux check:

```bash
ls -l /dev/video*
groups
```

Make sure the user is in the `video` group and no other program holds the camera.

### Q7: No UI after starting over SSH on Raspberry Pi

`run_all.sh` detects `DISPLAY`. Confirm:

```bash
echo $DISPLAY
ls /tmp/.X11-unix/
```

For a headless SSH session set:

```bash
export DISPLAY=:0
export XAUTHORITY=$HOME/.Xauthority
```

then run `run_all.sh`. Never start a GUI with `sudo`.

### Q8: The browser cannot open port 6100

Check in order:

1. Whether the backend runs: `curl http://127.0.0.1:6100/api/health`;
2. Whether configuration says `host=0.0.0.0` rather than `127.0.0.1`;
3. Whether the firewall allows 6100;
4. Whether you are visiting this machine's LAN IP.

Allow it on Windows (administrator PowerShell):

```powershell
New-NetFirewallRule -DisplayName "Caos 6100" -Direction Inbound -LocalPort 6100 -Protocol TCP -Action Allow
```

Linux:

```bash
sudo ufw allow 6100/tcp
```

### Q9: I do not know the console password

See 5.3: delete `Token`/`Salt` under `[WebAdmin]`, restart, and look for the new password in `logs/web_admin.log`.

### Q10: Login keeps saying the password is wrong

- Check for stray spaces;
- Confirm you edited **this machine's** `cloud.ini`;
- If you just changed the password, restart the backend and retry;
- Consecutive failures lock for 15 minutes; wait or restart the backend.

### Q11: The edge's "cloud" lamp is grey

Depends on the case:

- Edge-only offline: normal, there is no cloud;
- Same host: check whether `[Sync] endpoint` is loopback and the backend is up;
- Extra edge: check `[Cloud] enabled=true`, whether `curl` reaches the endpoint, and whether the secrets match.

### Q12: Sync returns 401 / signature error

Check in order:

1. Whether both `[Sync] secret` values are identical (spaces and newlines count);
2. Whether the two machines' clocks differ by more than 5 minutes;
3. Whether the endpoint path is `/api/sync/events`;
4. Whether the cloud's `[Sync] secret` is empty (an empty one returns 503 immediately).

### Q13: Events exist on the edge but not in the cloud

1. Whether the edge's `[Cloud] enabled` is `true`;
2. Whether `[Sync] endpoint` points at the cloud rather than `127.0.0.1`;
3. Whether cloud port 6100 is reachable from the edge;
4. Whether the edge log shows the outbox retrying;
5. Whether `device_id` is duplicated.

### Q14: What happens if two edges share a `device_id`

Events, conflicts and commands get mixed and the cloud cannot tell them apart. Every edge must be unique.

### Q15: The conflict page stays on "waiting for edge execution"

That means the command is queued but the edge has not taken it or not acknowledged:

- The edge's `[Cloud] enabled` must be `true`;
- The edge must be able to reach the cloud;
- Check the edge log for `sync/commands` polling;
- Check both machines' clocks.

Same-host deployments generally produce no cloud conflicts because there is only one database.

### Q16: The backend keeps crashing and will not start

The launcher has a breaker: 5 backend crashes or 6 terminal crashes within 10 minutes stop automatic restarts and write `dd/launcher_blocked.json`.

Handle it:

```bash
bash deploy/pi/wake.sh
```

or delete `dd/launcher_blocked.json` and restart. Read the last error in `logs/web_admin.log` first; do not restart blindly.

### Q17: Port 6100 is already in use

```bash
# Linux
ss -lntp | grep 6100

# Windows
netstat -ano | findstr :6100
```

Stop the old instance first, then start. Never run two backends at once.

### Q18: The cloud camera page will not open

The cloud has no local camera; it must reach the edge:

- The edge must be online;
- The edge must have reported its IP;
- Port 6100 must be reachable from cloud to edge;
- It usually does not work across NAT/public networks; a leased line/VPN or the planned command queue is needed.

### Q19: Chinese input does not work on Raspberry Pi

`run_all.sh` already sets the fcitx variables. If it still fails, check:

```bash
pgrep -x fcitx
echo $QT_IM_MODULE
```

It should be `fcitx`. Keep these variables when starting a GUI over SSH.

### Q20: A 500 after upgrading, the log says a module is missing

Usually only `app.py` was replaced without the modules it newly imports. Fix by deploying the whole package / updating the whole repository, or copying the missing files into place, then `wake.sh`.

### Q21: `services` is written incorrectly

The only legal values are:

```ini
services = cloud
services = edge
services = cloud,edge
```

Case-insensitive, but never `integrated` / `separated`. The old `topology` no longer controls startup.

### Q22: Does a pure cloud need MySQL / R2?

Not for the first run. Local SQLite starts it fine. Configure MySQL/R2 in the console only when scale grows, several clouds must share a database, or you need object storage. Do not treat "optional" as "required".

### Q23: Can one machine simulate several edges?

Not recommended. One `services=edge` is one local database and one `device_id`. For multiple edges use multiple machines/VMs with unique `device_id`s.

### Q24: Can the cloud edit an edge's configuration file (`edge.ini`) directly?

No. The cloud never touches edge files. Cross-side actions go through sync commands that the edge acknowledges. To change camera position/configuration, prefer the edge's local console.

### Q25: Startup says "a CaosBioGuard instance is already running on this machine"

That means `dd/instance.lock` is held by another process. Check the PID in the message and `cat dd/instance.json`, then stop the old instance:

```bash
bash deploy/pi/stop_all.sh
bash deploy/pi/wake.sh
```

Do not delete the lock file directly. The lock is held by the OS; deleting the file while the process lives does not release it.

### Q26: Two machines are both running `services=cloud`

That means two clouds. The system neither elects a primary nor merges. Stop one, keep the one with the most complete data as the official cloud, point every edge's `endpoint` and `secret` at it, and keep the old cloud's `dd/` for now without overwriting it online. See 6.5.

---

## 10. Pre-launch checklist

### Demo acceptance

- [ ] `python deploy/install.py` is all green
- [ ] `python deployment.py` reports `ok=true`
- [ ] The terminal UI opens
- [ ] With no camera the demo picture shows and the camera lamp is grey
- [ ] `http://127.0.0.1:6100/` allows login
- [ ] A face can be added and appears in the list

### Edge only

- [ ] `services=edge`
- [ ] `[Cloud] enabled=false`
- [ ] `endpoint` empty
- [ ] Offline, recognition, recording and unlocking still work
- [ ] The local console can add and delete people
- [ ] `dd/` and `sideUI/face_images/` are backed up

### Cloud only

- [ ] `services=cloud`
- [ ] Management port 6100 restricted to required subnets via firewall/security group (Waitress listens on `0.0.0.0`; do not rely on `host=` to narrow it)
- [ ] 6100 is open only to necessary subnets
- [ ] `[Sync] secret` is set
- [ ] `health` returns `["cloud"]`
- [ ] The initial password has been changed
- [ ] systemd hosts `web_admin.app`, not `launch.py`

### Same host

- [ ] `services=cloud,edge`
- [ ] `[Cloud] enabled=false`
- [ ] endpoint is loopback
- [ ] `health` returns `["cloud","edge"]`
- [ ] The log has `ui=terminal`
- [ ] Cloud pages and the terminal work at the same time

### Mixed

- [ ] Exactly one global cloud
- [ ] Every edge's `device_id` is unique
- [ ] All machines share an identical secret
- [ ] Edge endpoints point at the cloud, not loopback
- [ ] Edge `[Cloud] enabled=true`
- [ ] Cloud port 6100 is reachable from edges
- [ ] All machine clocks are synchronised
- [ ] Offline → recover → re-upload drill passed
- [ ] Conflict adjudication → edge ack drill passed
- [ ] Only one instance per machine (`dd/instance.lock`)
- [ ] No second machine runs `services=cloud`

### Production security

- [ ] Initial web password changed
- [ ] Terminal PIN changed
- [ ] Default HMAC secret changed
- [ ] Public access uses HTTPS
- [ ] 6100 and 22 are not exposed directly to the internet
- [ ] R2/database keys never enter Git
- [ ] `dd/`, images, `edge.ini` and `cloud.ini` are backed up regularly

---

## 11. Command cheat sheet

```bash
# Install and self-check
python deploy/install.py
python deploy/install.py --install-deps
python deploy/install.py --autostart
python deployment.py

# Start
python deploy/start.py --check
python deploy/start.py
python deploy/launch.py
python deploy/launch.py --ui kiosk
python deploy/launch.py --ui terminal
python deploy/launch.py --no-web

# Raspberry Pi
bash deploy/pi/run_all.sh
bash deploy/pi/stop_all.sh
bash deploy/pi/wake.sh

# Status
curl -s http://127.0.0.1:6100/api/health
tail -50 logs/web_admin.log
tail -50 logs/launcher.log

# Backup
tar czf caos-backup-$(date +%Y%m%d).tar.gz edge.ini cloud.ini dd sideUI/face_images web_admin/uploads
```

---

## 12. Appendix

### 12.1 Split `edge.ini` and `cloud.ini` (same host example)

Since v0.5.4-dev configuration is physically split into two files at the project root, and **legacy `config.ini` is never read**:

- `edge.ini`: terminal Qt UI, camera, `Kiosk`, startup, deployment role, local edge `[Sync]`, terminal settings and `[Security] encryptionkey`. **Qt reads this file.**
- `cloud.ini`: Web console, MySQL/S3, templates, enums, WebAdmin login settings, deployment role, `[Sync] secret` and `[Security] encryptionkey`/`flask_secret_key`. **The Web process on a split-ini node reads this file.**

On the **first run** (`install.py` / `start.py`), if neither exists, `ensure_runtime_configs()` **creates both files with `services = cloud,edge` by default**, generates one shared `Sync.secret` and one shared `encryptionkey` for the same-host pair, and `chmod 0o600`s them. `deployment.py` / `deploy/start.py` / `deploy/launch.py` resolve the node config via `node_config_path()` (**prefers `edge.ini` if present**, otherwise `cloud.ini`). Therefore:
- On **pure cloud** hosts: set `services = cloud` in `cloud.ini` and **back up and remove `edge.ini`** so the node is not launched as an edge/Qt terminal.
- On **pure edge** hosts: set `services = edge` in `edge.ini` and also set `cloud.ini`'s `services = edge` (or move `cloud.ini` aside if the local backend still needs its own `cloud.ini` port — normally keeping both at `edge` is right, and `launch.py` still runs the local web backend for `services=edge`!).
- On **combined** (`cloud,edge`) hosts: keep `services = cloud,edge` in both.

`edge.ini` key sections (example):

```ini
[Deployment]
services = cloud,edge

[UI]
theme = obsidian
app = terminal
cursor_hide_timeout_ms = 5000

[Kiosk]
device_id = caos-main-01

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
device_id = caos-main-01
secret = put-your-shared-long-random-string-here

[Camera]
backend = auto
index = 0
width = 1280
height = 720

[Security]
encryptionkey = base64-fernet-key-aligned-with-cloud-ini
```

`cloud.ini` key sections (example):

```ini
[Deployment]
services = cloud,edge

[WebAdmin]
host = 0.0.0.0
port = 6100
protocol = http
token = set-on-first-start-do-not-share

[Sync]
secret = put-your-shared-long-random-string-here

[Cloud]
enabled = false

[Security]
encryptionkey = same-as-edge-ini-on-same-host
flask_secret_key = generated-randomly

[MySQL]
host =
user =
password =
```

Key rules:
- `device_id` on an edge: **change both `[Kiosk] device_id` and `[Sync] device_id` to the same unique value** (Qt terminal reads `Kiosk`, sync client reads `Sync`).
- `Sync.secret` must match on the cloud (`cloud.ini`) and on every edge (`edge.ini` / local `cloud.ini`). Sync uses HMAC **V2** signatures (method + normalized path/query + timestamp + body sha256) plus a one-time `nonce` (anti-replay, ±300 s clock window) and **rejects V1 by default**. Across machines, `Sync.secret` must be equal while each machine's `encryptionkey` may differ during online sync (same-host shared SQLite and whole-DB file migration require identical `encryptionkey`).
- `WebAdmin` listens on `0.0.0.0:6100` via Waitress (restrict exposure with a firewall/security group, not `host=`). Initial 24-char admin password is generated when `[WebAdmin]` `token`/`salt` are empty and printed once to `logs/web_admin.log` as `WEB ADMIN INITIAL PASSWORD: ...`.
- Override paths only if you know why: `CAOS_EDGE_CONFIG` (`edge.ini` path), `CAOS_CONFIG_PATH` (`cloud.ini` path), `CAOS_NODE_CONFIG` (path used by preflight/launcher checks).
- Old single-file `config.ini` migration: `python deploy/split_config.py` (flags `--source`, `--edge`, `--cloud`, `--force`).

### 12.2 What can and cannot be touched in the tree

| Path | Deletable? | Notes |
|---|---|---|
| `sideUI/` | Not on an edge | Terminal UI |
| `web_admin/` | No | Backend for cloud and edge |
| `biometrics/` | No | Recognition and sync |
| `managers.py` | No | Data layer |
| `models/` | No | Face models |
| `dd/` | No | Database/queues |
| `logs/` | Can be truncated | Logs |
| `edge.ini` / `cloud.ini` | No | Role, secrets and addresses (split config files) |
| `docs/` | Yes | Documentation |
| `tests/` | Yes | Tests |

### 12.3 Glossary

| Term | Meaning |
|---|---|
| Edge | Door machine; captures, recognises and unlocks |
| Cloud | Central console; aggregates, audits and issues commands |
| A | The edge's Qt UI process |
| B | The web backend process (shared by cloud and edge) |
| `services` | The service combination enabled on this machine |
| `device_id` | Unique edge device identifier |
| `secret` | Cloud-edge HMAC signing key, must match on both sides |
| outbox | The edge's queue of events pending upload |
| ack | The edge's acknowledgement after executing a cloud command |
| Conflict | The same face modified on both cloud and edge, needing a human decision |

---

## 13. Optional peripherals: standby modes, presence radar, backlight and encrypted NFC cards (since v0.10.40-dev)

Everything in this section is **optional**. If you do not buy these accessories and change no config, the system keeps running with the default light-standby screensaver and plain NFC UID mode, and **deployment upgrades never modify your existing `edge.ini` or `cloud.ini`**.

### 13.1 The three standby modes

In the local Qt admin console on the edge screen, open the standby mode dropdown (`edge.ini` → `[Terminal] standby_mode`):

| Mode | What you see | When it is allowed |
| --- | --- | --- |
| **Light standby (`light`)** | Default. Full-screen dark animated light-trail screensaver (set `standby_anim = 0` for a static low-power clock). The camera stays on; approaching or interacting wakes the recognition view | Works on any machine with no extra sensors |
| **Deep standby (`standby`)** | Releases the camera, turns off backlight (when controllable) or shows a pure black screen with a dim clock. A person approaching wakes the display and camera (**display only — never unlocks the door and never records attendance**) | **Only selectable when an LD2410B mmWave sensor is connected and online.** Without hardware the option is greyed out; even if you hand-edit ini to `standby`, the program falls back in memory to `light` **without rewriting your ini**. If the radar drops offline mid-standby, camera and screen are restored immediately |
| **Always-on (`off`)** | Screen stays on showing the recognition view continuously | Always selectable |

> Plain external HDMI monitors usually do not expose backlight control to Linux (`/sys/class/backlight` is empty). That is **not a fault**: light standby covers the screen with dark pixels. With a compatible MIPI DSI panel whose driver exposes backlight, real dimming works automatically without code changes.

### 13.2 Wiring an LD2410B presence sensor (do this after the part arrives)

1. **Wiring**: power LD2410B from **5 V** (leave >200 mA peak headroom), connect **TX → Pi RX, RX → Pi TX**, and **share GND**. Signal level is 3.3 V, so either use the Pi UART pins or a **USB-to-TTL serial adapter** (shows up as `/dev/ttyUSB0`, etc.).
2. **Add a `[Presence]` section in `edge.ini`** (replace `port` with your real serial path):

   ```ini
   [Presence]
   port = /dev/serial/by-id/your-stable-usb-serial-path
   baudrate = 256000
   offline_sec = 3.0
   hold_sec = 1.0
   reconnect_sec = 5.0
   wake_max_gate = 8
   ```

3. **Never point it at a serial port used by something else**: if another project (such as an ADAS service) or a serial touchscreen / fingerprint / NFC module uses a serial port, leave it alone. The program has built-in anti-seizure protection: if another process already has the port open (or another ini device key uses it), it refuses to open it and explains why on the hardware panel — it **never force-opens or kills other programs**. After setting `port`, click "Redetect presence sensor" in the Qt admin console to verify the handshake.

### 13.3 Encrypted NFC cards (sector-key encryption)

- **Why**: ordinary NFC cards expose a public serial number (UID) that can be cloned by a blank card, emulated by a phone, or typed by hand. An encrypted card stores a **unique random secret inside a protected card sector**, and verification proves possession using a one-time random challenge (HMAC-SHA256 challenge-response).
- **What hardware you need (avoid cheap-reader traps)**:
  - A **PC/SC reader** (e.g. ACR122U; on Raspberry Pi install the `pcscd` system service and Python `pyscard` package) **or a PN532 UART module** (set `[NFC] uart_port` and `backend = pn532_uart` or `auto` in `edge.ini`), plus **MIFARE Classic S50 cards (M1, 1K, 4-byte UID)**.
  - **Cheap driver-free "USB keyboard readers" that type the card number like a keyboard CANNOT do sector encryption!** They only read the public UID. With only such a reader, use plain card mode and always combine it with face, signature or numeric voice challenge.
- **Setting the sector key**: in Web Admin → "Features / NFC", save a 12-hex-character private sector key (6 bytes; weak/factory keys like `FFFFFFFFFFFF` or `000000000000` are rejected), or set environment variable `CAOS_NFC_SECTOR_KEY` (takes priority and is recommended). Keep this key private.
- **Binding a card**: tick "Sector-key encrypted binding". For a brand-new blank M1 card, also tick "New blank card initialization" so the factory sector key is upgraded to your private key. If the target data block already holds non-empty data, by default **nothing is written to the card** (HTTP 409 protection) unless you explicitly allow overwrite. An encrypted card cannot later be silently downgraded back to plain UID binding (unbind first).
- **One person, one NFC card — lost card, re-enrollment and overwrite (mandatory since v0.10.42-dev)**:
  - **Each person can have at most ONE active NFC card at a time.** The moment a replacement card (plain UID or sector-encrypted) is **successfully committed to the database**, the system automatically revokes all previous NFC cards of that person inside the same database transaction — **the lost old card fails verification immediately**. So if a card is lost, **you can directly enroll a new card to automatically supersede the old one**; unbinding the old card first is no longer required.
  - **If the new card fails to save, your old card is NOT lost**: if card provisioning or database/capture persistence fails and rolls back, **the person's previous active card is restored intact and stays valid**. It never leaves both old and new cards unusable.
  - **Immediate revocation before a replacement arrives**: click "Unbind" next to the card in Web Admin's NFC bound-card list, or click "解绑/注销此卡" in the Qt admin console on the Pi. The person then has no active NFC card (other factors in `all` still apply, and NFC never opens doors alone). Permissions: non-admin employees cannot unbind themselves (ask an admin); a regular admin can unbind their own cards and regular employees' cards, but not the super-admin's or peer admins' cards. Revocation deletes the database record — it cannot remotely wipe bytes on a physical card that is absent, but that card can no longer pass verification.
  - **Card is still in your hand and you want to re-enroll / rotate its secret**: no need to unbind first — simply run encrypted binding again on the same card (same slot overwritten in place). If its trailer KeyA was already upgraded to the private key, **do NOT tick "New blank card initialization"; DO tick "Allow overwrite"** so a brand-new random secret replaces the old one in both card and database.
  - **Reassigning a card from person A to person B**: the system refuses to write a card already bound to A (409, card untouched). Unbind it from A first, then bind to B (tick "Allow overwrite" to issue a fresh secret).
  - **Damaged card / forgotten private sector KeyA**: KeyA is physically non-readable once written and is not stored in the database. If trailer access bits lock the sector or KeyA is forgotten, software cannot recover that sector — unbind the slot and re-initialize a fresh blank card. **Back up the private sector KeyA offline** (password manager or sealed paper); never share it in group chats.
  - **Commonly confused boundaries, explained once (must-read for admins)**:
    - **① In-place re-enrollment is NOT card replacement (3 distinct cases)**:
      - Editing the label of the same card in place, or **upgrading this plain card to an encrypted card in place**: it reuses the same slot, so it is **not a card change** (`replaced_count = 0`) and the person still holds exactly this one card.
      - Trying to **switch this same encrypted card back to plain UID binding on the same slot**: the system **rejects it with HTTP 409 (anti-downgrade)** (so someone who only knows your card number cannot downgrade your encrypted card) and **your encrypted card stays valid**! If you really want this physical card used in plain UID mode, either **manually unbind it first** and then enroll it as a plain card, or bring **another physical plain card**.
      - Bringing **another, different physical plain card** to replace the old encrypted card: this is a **normal card replacement** (different slot, anti-downgrade does not apply) and is **allowed directly**! Once the new card is committed, the old encrypted card is automatically revoked (`replaced_count = 1`) and the person still has exactly one active card.
    - **② Reassigning a card under person A to person B (the system never "steals" cards automatically)**: while the card is still bound to person A, enrolling it for person B returns **409** (card bytes are not modified and person A's card is unaffected). You **must unbind it from person A first**, then bind it to person B. Note: **binding it to B also revokes B's own previous card** (because B can only have one card too!). Conversely, an old card that was already revoked by a replacement (now ownerless) **can be recycled and re-issued** to someone else — no need to throw it away.
    - **③ Immediate revocation (replacement card has not arrived yet, block NFC right now)**: you don't have to wait for a new card — click "Unbind / Revoke this card" in Web or Qt admin and the person's NFC card count immediately drops to 0; their old card **fails on the spot**. Once a new card arrives, simply enroll it to restore access. Unbind permissions depend on the entry point: **in the "Features" detail dialog** self may unbind their own card and regular admins can unbind self and regular employees (not the super-admin or peer admins); **in the older Multi-factor panel below** unbinding still requires an admin session (non-admin employees cannot self-unbind there).
    - **④ What exactly does "only this card is valid" mean?**: it means **only the current single card is in an active state at any given moment** (old cards are revoked and only the just-bound card works) — **it does NOT mean "this card expires automatically on a specific calendar date"**. The database **does not currently have a per-card expiry date (`valid_until`) field**, so cards do **not** auto-expire by date.
    - **⑤ Where does card replacement take effect: cloud+edge on one machine vs separate machines / cross-linked?** (very important for multi-machine deployments):
      - **Cloud and edge on the same machine (same host, same project folder)**: the Qt screen UI and the local Web admin read and write **the exact same database file** (`dd/biometrics.db`). If you re-bind a card in Web, the Qt terminal on that machine **immediately** only accepts the new card, and one-card-per-person is strictly consistent across both interfaces.
      - **Across machines (cloud PC + multiple edge Raspberry Pis) — depends on which page you use (since v0.10.45-dev)**:
        - **Recommended: do card issuance, replacement, unbinding and scope changes in cloud Web "Features" (特征管理)**. Everything done there is cloud-authoritative and auto-synced: online edge Pis pull changes roughly **every 3 seconds**, so replacing Zhang's card in cloud Web automatically invalidates his old card on all online edge Pis — **it never "resurrects"**. Editing inside an edge Pi's own Web "Features" page also proxies the change to cloud and pulls it back (if cloud is unreachable it fails with 503 and leaves local data untouched).
        - **Writing an encrypted card on a locally plugged-in reader (the sector-bind panel below in Multi-factor, or general `/api/biometrics/enroll`)**: physical sector writing must happen on the machine holding the card. It writes locally and queues sync outbox entries so it converges with cloud and other edges once online; when an NFC upsert arrives at another edge, any conflicting local NFC row for that person is cleaned in the same transaction so each machine ends up with **exactly 1 card per person**.
        - **Direct enrollment on the local Qt on-screen panel (not via Web)** writes only that machine's local DB (face additionally mirrors via face sync) and is **not** auto-pushed via feature outbox to cloud. So for unified multi-machine issuance/loss-revocation, **always use cloud Web "Features"** rather than binding card X in cloud Web and independently enrolling card Y on Pi B's screen.
- **New "Features" management, password and voice login — plain-English guide for on-site admins (v0.10.45-dev)**
  - **Ways to log into the web console**
    - **Password**: every admin (built-in `admin` and any role admins) can sign in with username + password. The password tab has a "管理员账号 / 姓名" field (default `admin`); role admins type their own name/username. Passwords must be 8–128 characters with both letters and digits.
    - **Voice login — numeric challenge ONLY, free speech permanently disabled**: click the voice-challenge tab → "获取口令" to get random digits → read the digits into your microphone within 2 minutes. Each challenge is **single-use** (consumed on any attempt, pass or fail). Only v2 voice-challenge templates whose scope allows `WEB` and whose role enables `voice_challenge` can log in. Free-speech (`voiceprint`) login is hard-rejected by the server and never shown in the page.
    - **Face and signature**: unchanged; signature has four independent channels — mouse (`mouse`), trackpad (`touchpad`), touch (`touch`), stylus (`pen`). If a biological template is scoped to specific devices and does not include `WEB`, it will not be accepted for web console login.
  - **Password rules you must know**
    - **Revoking someone's admin role, or adding them to the blacklist, immediately deletes their password hash and evicts their already logged-in browser sessions on the very next request (API returns 401).**
    - **Re-granting admin later never restores the old password — a new password must be set.** Changing your password also logs out your other logged-in sessions (your current browser stays logged in).
    - Who can set/clear passwords? **The person themselves (only while they are an admin)** or **built-in super-admin `admin`**. Regular employees cannot have a console password; regular admins cannot change peer admins' or `admin`'s passwords.
  - **Deleting features and the anti-lockout safety net (409)**
    - You may delete your own individual modalities, individual signature channels or unbind your own NFC card, but **nobody can whole-person delete themselves or built-in `admin`**.
    - **Anti-lockout (HTTP 409)**: if deleting a feature would leave an admin with **neither** a remaining enrolled in-scope biometric login key (`face` / `voice_challenge` / `signature` in `login_modalities`) **nor** an admin password, the server refuses with 409. Set a password or keep one login factor first. Deleting a modality also removes it from `login_modalities`.
    - **Exact-source deletion**: if someone's signature was enrolled on two devices, deleting a row in the detail dialog deletes only that source (`device_id`) and keeps the other. Clicking `×` on a list chip deletes immediately when there is only 1 source; when multiple sources exist it asks whether to delete all sources (double confirmation) or open detail to pick one.
    - **Signature channels**: deleting `mouse` only removes the mouse model; **only deleting the last remaining channel deletes the whole signature row**.
    - **Sample versions**: versions `1` (active) and `0` (previous) are kept. "回滚到此版本" (rollback) **really writes that version back into the live matching template store** and syncs it to edges. Deleting a version renumbers the survivor to `version=1`; **you cannot delete the last remaining version (409)**.
    - **The detail dialog does everything**: exact-source delete, per-channel signature delete, version rollback/delete, NFC bind/unbind/scope, password set/clear (self or `admin`), grant/revoke admin role (`can_manage_role`, built-in `admin` only) and edit `login_modalities`, edit groups / list type / scope, and manual "立即同步" (sync now).
  - **Batch selection and smooth partial refresh**
    - Checkboxes in the leftmost column (header checkbox selects all currently filtered rows) reveal a batch bar: batch delete modality/channel, batch whole-person delete, batch group, batch list type (black/white; blacklisting an admin revokes password and sessions immediately), batch device scope (can target just one modality), and batch ZIP export (up to 500 people).
    - **Partial failures are reported per person**: e.g. batch group change including built-in `admin` succeeds for regular employees and fails for `admin` with its reason listed (`partial: true`), never rolling back others.
    - **No full-page reloads**: deleting, batch operations, detail edits and imports refresh only the table body, preserving **filter dropdowns, search keywords (including pinyin), scroll position and still-valid checkbox selections**. Stale detail responses cannot overwrite a newly opened person's dialog.
  - **Export ZIP and re-import (backup safety)**
    - **Never included in exports**: full NFC card numbers/UIDs, sector keys (`KeyA`/`card_secret`) or password hashes (`NFC绑定说明.json` is masked/redacted only; `信息.json` forces `is_admin: false`).
    - **Never restored on import**: **NFC card bindings** (`.b64` for NFC is skipped — always rebind with a reader on site), **passwords**, and **admin privileges** (importing a file never silently makes someone an admin). Non-super admins cannot export `admin` or peer admins.
  - **NFC card ↔ person ↔ machines**
    - **Bound to a person, one card per person**: card slots are stored as `nfc_<hash>` (full UID not stored as a plaintext key). Re-binding the **same card** in place keeps the slot (`replaced_count=0`); binding a **different card UID** atomically revokes that person's previous card; trying to bind someone else's still-active card to another person fails with **409 `card_owner_conflict`** (unbind first, then the card can be reassigned). In-place downgrading an encrypted card to plain UID returns **409**, while replacing it with a different plain card is allowed.
    - **Scope: global or specific machines**: `global` works on all edge machines; `devices` + `bound_devices` allows only selected machine IDs, **judged at the machine where you actually swipe**. Changing NFC scope syncs automatically — no need to reissue the physical card. NFC is strictly an **`all` auxiliary factor** (cannot open a door alone, never in `any`, never a web login key). "Only this card is valid" means only the current card is active right now — there is **no calendar expiry date (`valid_until`)**.
    - **Unbind permissions**: in the Features detail dialog, **self may unbind their own NFC**, regular admins may unbind self and regular employees, `admin` may unbind anyone. In the older Multi-factor page (`/api/biometrics/nfc/cards/delete`), only admin sessions can unbind (non-admin employees cannot self-unbind there). "Binding modality independence": adding face never prompts to overwrite an existing signature or NFC — overwrite prompts apply per `(person, modality)` only.
  - **On-site terminals react quickly**: once cloud changes reach an edge Pi's local DB, the Qt screen's face/card/multi-factor checks see blacklist, revocation and scope changes within **~0.5s** and deny unlock / attendance pass immediately (with caching so normal recognition stays fast and smooth).

- **Tip: Why does closing the fullscreen window or pressing Ctrl+Q on the Raspberry Pi desktop also make the web admin unreachable (443 / 8443 return 502)?**
  - The normal launcher `deploy/launch.py` manages both the Qt screen UI and the local Web backend on port 6100. By design, pressing `Ctrl+Q` or closing the window makes Qt exit normally (exit code 0), which the launcher treats as an intentional stop — so it **also stops its own local Web child on 6100 and exits, instead of restarting it like a crash**. The external HTTPS proxies on 443 and 8443 are still running, but their upstream 6100 is gone, hence 502.
  - **How to recover** (run in SSH or terminal so it stays running after SSH disconnects):
    ```bash
    cd /home/hakan/venvs
    setsid nohup .venv/bin/python deploy/launch.py --autostart >> logs/launcher.log 2>&1 < /dev/null &
    ```
    Wait ~15–30 seconds and both the UI and `http://127.0.0.1:6100`, HTTPS 443/8443 will recover together (**do not restart or stop `caos-https.service` or the 8443 proxy process — they are fine**).
- **Do not share a serial port with other devices**: for a PN532 on UART (`uart_port`), card read and write paths now automatically check path format, conflicts with other ini peripherals (presence radar, fingerprint, etc.) and other processes holding the port open on Linux (`/proc/<pid>/fd`). If misconfigured or occupied, they report a clear serial conflict (`port_config_conflict`) or port occupied (`port_occupied`) error and **never force-open the port or kill another program**. Give PN532 its own USB-to-TTL serial port.
- **Security baseline does not change**: MIFARE Classic's underlying Crypto-1 cipher is academically broken. Sector encryption defeats copied UIDs, phone UID emulation, typed card numbers and simple replay, **but is not unbreakable**. Therefore **NFC (plain or encrypted) can only be an auxiliary factor inside an `all` policy combined with face, signature or numeric voice challenge — NFC-only door opening is forbidden by the backend**.

### 13.4 Microphone, speaker and numeric voice challenge (after parts arrive)

- **Voice authentication only allows reading random on-screen digits** (`voice_challenge`); free-speech recordings (`voiceprint`) are not accepted as an authentication factor.
- **Edge voice enrollment uses the on-device microphone only** — importing WAV files is forbidden on the edge UI (WAV import is Web-only). Without a microphone connected, the UI honestly reports "microphone hardware not detected"; that is normal protection, not a freeze.

---

## 14. One last thing

If you just want it running:

```powershell
python deploy\install.py
python deploy\launch.py
```

Then open `http://127.0.0.1:6100/` and look up the initial password in the logs.

For a real multi-device deployment: copy the "main machine + one edge each" configuration in section 6.4 correctly first, and worry about the rest afterwards. Most "cloud-edge does not work" cases are not code problems — they are one wrong value among `services`, `endpoint`, `secret` and `device_id`.
