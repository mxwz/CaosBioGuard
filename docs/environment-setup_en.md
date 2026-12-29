# Environment Setup and Configuration

This document is for administrators and deployment staff. It covers the CaosBioGuard virtual environment, dependencies, secrets, ports and runtime configuration. Ordinary users normally only need the web/PWA/Mini Program address provided by their administrator and never install a Python environment themselves.

[**简体中文**](environment-setup.md) | [**English**](environment-setup_en.md)

## 1. Deployment requirements

Hardware capacity (CPU, memory, disk, display, camera, peripherals), software versions (OS, Python, MySQL, Docker, browser), ports and capacity estimates all follow [Deployment Hardware and Software Requirements](deployment-requirements_en.md).

This document only covers what **installing the environment** requires:

- A 64-bit operating system with administrator/`sudo` rights;
- At least 10 GB of free disk (source + virtual environment + models is roughly 2 GB);
- Access to a pip index; offline installs need wheel packages prepared in advance;
- The edge needs a usable graphical session (local screen or X11/Wayland); a purely headless machine can only host the cloud backend;
- Decide `[Deployment] services` before installing, then install dependencies per role (edge / web / all).

## 2. Python and the virtual environment

Python 3.13 is currently recommended. Never reuse a `.venv` migrated from another machine — recreate it.

### One-command install (recommended)

The project ships install scripts that detect the OS and CPU architecture, create or reuse `.venv`, and install the dependencies under `requirements/` for the chosen role.

Windows PowerShell:

```powershell
cd C:\Users\yourname\Documents\work\py\CaosBioGuard
.\scripts\install_deps.ps1              # edge kiosk (default role)
.\scripts\install_deps.ps1 -Role web    # web server
.\scripts\install_deps.ps1 -Role all    # all dependencies
```

Linux / macOS:

```bash
cd /path/to/CaosBioGuard
bash scripts/install_deps.sh            # edge kiosk (default role)
bash scripts/install_deps.sh web        # web server
bash scripts/install_deps.sh all        # all dependencies
```

Role-to-file mapping:

| Role | Requirement file | Applies to |
|---|---|---|
| edge | requirements-edge.txt | Edge kiosk, PySide6 desktop |
| web | requirements-web.txt | Web admin console (Flask) |
| build | requirements-build.txt | PyInstaller packaging tools |

### Manual install

Windows PowerShell:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools wheel
pip install -r requirements/requirements-edge.txt
```

If PowerShell blocks the activation script:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

Linux/macOS:

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip setuptools wheel
pip install -r requirements/requirements-edge.txt
```

## 3. Secrets and sensitive configuration

Never put real passwords, tokens, HMAC secrets or cloud-storage keys into code or template files. Use local uncommitted `edge.ini` / `cloud.ini` (`chmod 600`) or the environment variables below (all verified to be read by the code and taking precedence over ini values):

### Main environment variables

| Variable | Purpose |
|---|---|
| `CAOS_FLASK_SECRET_KEY` | Flask session signing key |
| `CAOS_SYNC_TOKEN` | Cloud-edge sync bearer token |
| `CAOS_AGENT_TOKEN` | Agent API bearer token |
| `CAOS_HMAC_SECRET` | HMAC signing key for sync requests |
| `CAOS_SYNC_HMAC_SECRET` | Sync HMAC secret alias (highest ini-independent env priority with `CAOS_HMAC_SECRET`) |
| `CAOS_NODE_SERVICES` | Node `services` role override (injected to children by `launch.py`) |
| `CAOS_NODE_CONFIG` / `CAOS_EDGE_CONFIG` / `CAOS_CONFIG_PATH` | Override paths of launcher node ini, `edge.ini` and `cloud.ini` respectively |
| `CAOS_ENCRYPTION_KEY` | Encryption key for biometric templates and raw captured samples |

Generating a Fernet key:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

In production, missing the Flask secret or template encryption key must make the system refuse to start or refuse to write — silent fallback to plaintext is not allowed.

## 4. Port configuration

The web admin console uses a non-default port:

- Default port: `6100`
- Default address: `http://127.0.0.1:6100`

Change it under `[WebAdmin]`:

```ini
[WebAdmin]
host = 0.0.0.0
port = 6100
protocol = http
```

For LAN access you can listen on `0.0.0.0`, combined with a firewall, login rate limiting and a strong token. Public access should use an HTTPS reverse proxy and restrict source addresses in the cloud security group or firewall.

## 5. Common ways to run

### Edge kiosk

```powershell
python -m sideUI.kiosk.app
```

### Web console

```powershell
python -m web_admin.app
```

### Running tests

```powershell
python -m pytest -q
python -m compileall -q .
python -m pip check
```

### Deployment mode validation

```powershell
python deployment.py --validate
```

### Docker Compose

```powershell
Copy-Item .env.example .env
# Edit .env and fill in strong passwords, tokens and the Fernet key
docker compose config
docker compose up -d --build web
```

In Docker mode MySQL does not publish 3306 to the host, and web binds `127.0.0.1:6100` by default. For LAN access, change `WEB_BIND_ADDRESS` in `.env` to `0.0.0.0` and confirm your firewall policy.

> **Docker is unverified and NOT recommended (since v0.10.39-dev)** — kept as historical reference only. `deploy/docker_entrypoint.py` generates a single ini at `/data/cloud.ini` by default (not `/data/config.ini` as older docs claimed) and does not coordinate split `edge.ini` + `cloud.ini`. Legacy `caos-web:latest` images do not imply deployability — CI no longer pushes images (tests only) and `Deploy Cloud` is disabled. See [docker-cicd_en.md](docker-cicd_en.md) for historical details; use source deployment per the [Beginner Guide](beginner-deployment-and-usage-guide_en.md).

## 6. HTTPS and reverse proxies

HTTP is acceptable for LAN testing; public mode should use HTTPS. HTTPS is optional and not hard-wired into the application.

Common approaches:

- Cloudflare certificates or Tencent Cloud free certificates
- Nginx / Caddy / Traefik reverse proxy
- Keep the backend listening on `127.0.0.1:6100`
- Forward public 443 to the internal `6100`

Public deployments should also configure:

- Security groups that only open the necessary ports
- An optional IP allowlist for the admin console
- Strong passwords and login lockout on failure
- HMAC/bearer authentication for machine APIs
- Log auditing and regular backups

## 7. Configuration checklist

Before going live, at least confirm:

- A working `.venv` has been recreated on this machine
- `pip check` reports no conflicts
- The full test suite passes
- No real secrets are committed in code
- Templates and raw captured samples are encrypted
- The web port is not a weak default, or access control is in place
- HTTPS is enabled in public mode
- Offline, online, LAN, public, integrated and split modes have each been verified against real scenarios
- Backup, rollback, de-registration/sealing and admin lockout flows work
