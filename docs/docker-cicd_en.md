# Docker and CI/CD (status: unverified · not recommended · retained for reference)

[**简体中文**](docker-cicd.md) | [**English**](docker-cicd_en.md)

> ## ⚠️ Status notice (as of v0.10.39-dev)
>
> **Source deployment is the recommended and only supported deployment path.** Docker / Compose has not been kept in sync with the codebase and cannot be verified in an environment here; it is **explicitly not recommended for deployment**.
>
> Read this page only to understand the Dockerfile / Compose / workflow files still kept in the repository:
>
> 1. **Use source deployment instead**: [README Quick start](../README_en.md#quick-start-source-deployment-recommended), the [Beginner guide](beginner-deployment-and-usage-guide_en.md), or the [Agent deployment manual](agent-deployment_en.md).
> 2. **Container configuration has drifted from the code**:
>    - `deploy/docker_entrypoint.py` defaults `CAOS_CONFIG_PATH` to `/data/cloud.ini` (older revisions of this page wrongly said `/data/cloud.ini`), generates a single ini and does not follow the current split `edge.ini` + `cloud.ini` + `launch.py` (`CAOS_NODE_SERVICES`) coordination;
>    - `docker-compose.yml` injects `CAOS_SERVICES` / `CAOS_CLOUD_ENABLED`, whereas `deployment.py` and `launch.py` now read `CAOS_NODE_SERVICES` and ini `[Deployment] services`;
>    - `deploy/Dockerfile.edge` defaults to `CMD ["python", "-m", "sideUI.kiosk.app"]` (legacy demo UI) rather than production `sideUI.terminal`.
> 3. **CI locked down — automatic Docker image push and Deploy Cloud are disabled (since v0.10.40-dev)**: per maintainer decision, the `docker` build/push job and `packages: write` permission have been removed from `.github/workflows/ci.yml`. CI now runs only lightweight unit tests (`test_docker_entrypoint.py`, `test_migration.py`, `test_runtime_lock.py`) and Python compile checks. `Deploy Cloud` (`deploy.yml`) has been **removed from `.github/workflows/` and disabled** (not listed in GitHub Actions and cannot be triggered; archived read-only at `deploy/ci/deploy.yml.disabled`). Do **not** pull legacy `caos-web:latest` for production and never restore `deploy.yml.disabled` into workflows.
> 4. **Do not containerise edge terminals**: cameras, serial locks and X11/Wayland sessions do not fit Docker Desktop pass-through. Deploy edges from source with `bash deploy/install.sh --deps` and `bash deploy/pi/run_all.sh` (or `python deploy/start.py`).

---

## Appendix: historical Docker / CI text (for understanding only; do not use in production)

## 1. Scope first

(Historical design intent — no longer recommended) Containerising the **cloud web backend** was originally intended as a starting point:

- Pure cloud `services=cloud`;
- The web part of a same-host `services=cloud,edge` can also run in a container;
- Real cameras, locks and X11/Wayland desktop terminals are better **deployed natively**; do not treat the edge container as the production default.

The reason is simple: the edge depends on `/dev/video*`, USB serial ports, a desktop session and Qt. Those are usually unavailable under Docker Desktop and need extra `--device`, X11 sockets and permissions on Linux. The cloud web has none of that hardware coupling, so it benefits most from containerisation.

All commands here run from the repository root.

## 2. Cloud Docker quick start

```bash
cp .env.example .env
# Edit .env: MySQL password, Fernet key, token, HMAC secret, cloud_id
docker compose up -d --build web
```

By default it binds localhost only:

```text
http://127.0.0.1:6100/
```

For LAN/external access, set in `.env`:

```ini
WEB_BIND_ADDRESS=0.0.0.0
```

and confirm the firewall/security group only allows necessary sources; for public access add an HTTPS reverse proxy in front.

Find the initial admin password after the first start:

```bash
docker compose logs web | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
# or logs/web_admin.log on the host
```

On first start `deploy/docker_entrypoint.py` generates `/data/cloud.ini` in the `caos_config` volume; recreating the container does not reset the admin password, database configuration or sync secret.

### Configuration and secrets

- Historically the config was not bind-mounted from the host; its in-container path is `/data/cloud.ini` (single ini, not aligned with the current split `edge.ini`/`cloud.ini` setup);
- `CAOS_CONFIG_PATH` controls that path (default `/data/cloud.ini`);
- Common MySQL, S3, WebAdmin and Sync entries are written from `.env` when the config is first generated;
- An existing config volume is never overwritten by environment variables, so a restart cannot change live configuration;
- `CAOS_ENCRYPTION_KEY`, `CAOS_FLASK_SECRET_KEY` and tokens are still injected as environment variables and never baked into the image.

To inspect the generated configuration:

```bash
docker compose exec web sed -n '1,120p' /data/cloud.ini
```

Do not paste this file into chat groups — it contains the database password and sync secret.

### MySQL and data

- `docker compose up` starts `mysql` by default, and web reaches it at `mysql:3306` over the internal network;
- MySQL data lives in the `mysql_data` volume;
- `dd/`, `sideUI/dd/`, `sideUI/face_images/` and `web_admin/uploads/` are still bind-mounted to the host for easy backup and migration;
- `logs/` is also mounted to the host so the initial password and backend errors are directly readable;
- Migration still uses `deploy/migrate/`, but MySQL needs `mysqldump` and the R2 bucket is synced separately.

## 3. Edge container (experimental)

```bash
export DISPLAY=:0
xhost +local:docker
docker compose --profile edge up -d --build edge
```

Prerequisites:

- A Linux host;
- `/dev/video0` exists;
- The X11 socket is accessible;
- The cloud `web` is running and the edge's `CAOS_SYNC_ENDPOINT` points at cloud port 6100;
- The edge web port defaults to 6101 to avoid clashing with cloud 6100.

Docker Desktop on Windows/macOS cannot pass cameras and desktop sessions through, so never use this path for a production edge. Production access terminals should use source deployment (`bash deploy/install.sh --deps` + `bash deploy/pi/run_all.sh` or `python deploy/start.py`). PyInstaller packages are only an optional offline-packaging path.

## 4. CI: GitHub Actions (current configuration)

> Current config (since v0.10.40-dev): `.github/workflows/ci.yml` keeps only the `test` job; `deploy/ci/ci.yml` is an identical template copy.

Current CI behaviour:

- Triggered on pushes to `main`, `v*` tags, pull requests and `workflow_dispatch`;
- Runs only `pytest` on `tests/test_docker_entrypoint.py`, `tests/test_migration.py`, `tests/test_runtime_lock.py`, then `python -m compileall -q deploy web_admin runtime_lock.py`;
- **No longer builds `deploy/Dockerfile.web` and never pushes images to GHCR**;
- `permissions` is `contents: read` only (`packages: write` removed), so the CI token cannot publish images.

## 5. CD: former manual deploy workflow (disabled)

The former `.github/workflows/deploy.yml` (`Deploy Cloud`, manual SSH `bash deploy/docker-update.sh`) **has been removed from `.github/workflows/` and disabled**:

- It no longer appears in GitHub Actions and has no manual or push trigger;
- Its historical content is kept read-only at `deploy/ci/deploy.yml.disabled` (`.disabled` extension is ignored by Actions);
- **Never copy `deploy/ci/deploy.yml.disabled` back into `.github/workflows/`** or rename it back to re-enable it, unless Docker dual-ini and `launch.py` compatibility is fully verified and explicitly approved by the maintainer.

(The snippets below are historical reference only for a self-maintained, independently verified Docker environment — not the recommended deployment path.)

```bash
cd /opt/CaosBioGuard
# If you maintain your own verified image, pin an immutable tag, never `latest`:
# CAOS_WEB_IMAGE=ghcr.io/<owner>/<repo>/caos-web:<fixed-tag>
```

Historically `deploy/docker-update.sh web` ran:

```bash
docker compose pull web
docker compose up -d --remove-orphans web
```

## 6. Rollback and release discipline

- Pin the production `.env` to an explicit version, e.g. `CAOS_WEB_IMAGE=...:v0.4.32-dev`; do not run `latest` indefinitely;
- Rolling back means switching to the previous tag and running `deploy/docker-update.sh web` again;
- Run `docker compose config` before releasing to check that all variables are present;
- After release check `docker compose ps`, `curl /api/health`, login, the person count and sync statistics;
- Back up `mysql_data` or run `mysqldump` before any schema change;
- Never use `docker compose down -v` against production data.

## 7. FAQ

**Q: The container keeps restarting.**

```bash
docker compose logs --tail=100 web
```

The usual cause is a missing `CAOS_ENCRYPTION_KEY`, `CAOS_FLASK_SECRET_KEY` or MySQL password in `.env`.

**Q: The login page opens but I do not know the password.**

```bash
docker compose logs web | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

If it is missing from the logs, the `caos_config` volume already has `Token/Salt`; keep using the pre-migration password. If it is genuinely lost, stop web, delete the `caos_config` volume and start again to generate a new password — but that also loses the other settings in the config volume, so back it up first.

**Q: Can the edge also be built as a CI image?**

It can be built, but deploying it by default is not advised. The edge needs hardware and a desktop session; an image solves Python dependencies but not cameras, locks or a display server.
