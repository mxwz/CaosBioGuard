# Deployment Entry (source deployment recommended)

[**简体中文**](README.md) | [**English**](README_en.md)

> **Status (as of v0.10.39-dev)**: **Use source deployment.** Docker / Compose is not kept in sync with the main codebase and has not been verified in an environment here. It is **not recommended for deployment**. Docker snippets below are historical reference for retained files only — do not use them for production.

## 1. Source deployment (recommended)

Same commands on all operating systems (on Windows use `.venv\Scripts\python.exe` instead of `.venv/bin/python`):

```bash
# 1. Get source + models (run git lfs install first; Gitee free repos do NOT support LFS — fetch models from GitHub LFS or copy models/ from an existing host)
git clone https://github.com/mxwz/CaosBioGuard.git
cd CaosBioGuard
git lfs pull

# 2. Dependencies and self-check (Linux desktop/RPi: use bash deploy/install.sh --deps to install apt runtime libs)
#    Windows: deploy\install.cmd --deps
bash deploy/install.sh --deps

# 3. NOTE: first run auto-creates BOTH edge.ini and cloud.ini with services=cloud,edge — on pure cloud set cloud.ini to services=cloud and move edge.ini away; on an edge change device_id in BOTH [Kiosk] and [Sync].
# 3. Edit [Deployment] services in edge.ini / cloud.ini (never legacy config.ini)
# 4. Preflight and start
.venv/bin/python deploy/start.py --check
.venv/bin/python deploy/start.py

# 5. Boot autostart (official per-user script, no sudo)
.venv/bin/python autostart.py enable
```

Further reading:

- Step-by-step beginner guide: [docs/beginner-deployment-and-usage-guide_en.md](../docs/beginner-deployment-and-usage-guide_en.md)
- AI Agent deployment & operations manual: [docs/agent-deployment_en.md](../docs/agent-deployment_en.md)
- Raspberry Pi one-command deployment: [deploy/pi/README_en.md](pi/README_en.md)
- Machine-to-machine migration (packs/restores `edge.ini`, `cloud.ini` and local data): [deploy/migrate/README_en.md](migrate/README_en.md)
- Service combinations and file layout: [docs/deployment-modes_en.md](../docs/deployment-modes_en.md)

## 2. Docker / Compose (unverified · not recommended · historical reference only)

Full historical notes: [docs/docker-cicd_en.md](../docs/docker-cicd_en.md). **Do not deploy production this way and do not trigger the `Deploy Cloud` GitHub Actions workflow.**

Known mismatches with the current codebase (non-exhaustive):

- `deploy/docker_entrypoint.py` writes a single ini (default `/data/cloud.ini`) and does not coordinate the split `edge.ini` + `cloud.ini` model via `launch.py` / `CAOS_NODE_SERVICES`;
- `docker-compose.yml` passes `CAOS_SERVICES`, whereas current role resolution uses `CAOS_NODE_SERVICES` and ini `[Deployment] services`;
- `deploy/Dockerfile.edge` defaults to `CMD ["python", "-m", "sideUI.kiosk.app"]` (legacy demo UI) instead of production `sideUI.terminal`;
- The `docker` job in `.github/workflows/ci.yml` still builds and pushes `ghcr.io/<owner>/<repo>/caos-web:latest` on every push to `main`. **A green image build does not mean the container works.** Do not run `caos-web:latest` in production.

Legacy reference commands (for reading the retained files only):

```bash
cp .env.example .env
docker compose config
docker compose logs web | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

Source deployment HTTPS notes: [docs/https-and-certificates.md](../docs/https-and-certificates.md).
