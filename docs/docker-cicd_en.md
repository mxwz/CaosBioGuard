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
> 3. **CI green ≠ Docker works**: the `docker` job in `.github/workflows/ci.yml` still runs and **successfully builds and pushes** `ghcr.io/<owner>/<repo>/caos-web:latest` on every push to `main` (recent GitHub Actions runs are `success`). However, the CI `test` job only runs three lightweight unit-test files (`test_docker_entrypoint.py`, `test_migration.py`, `test_runtime_lock.py`) and **never boots a container to verify functionality**. Do **not** pull `caos-web:latest` for production and do **not** manually trigger the `Deploy Cloud` workflow (`workflow_dispatch` only; never runs on push).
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

## 4. CI: GitHub Actions

> Enabled on 2026-12-08. `.github/workflows/ci.yml` and `.github/workflows/deploy.yml` are committed and running; `deploy/ci/` keeps template copies, so keep both in sync when editing.

`.github/workflows/ci.yml`:

- Runs on pushes to `main`, `v*` tags, pull requests and manual dispatch;
- First runs lightweight unit tests: Docker config bootstrap, migration tool, runtime lock;
- Then builds `deploy/Dockerfile.web`;
- Non-PR builds are pushed to GHCR:
  `ghcr.io/<owner>/<repo>/caos-web`;
- Tags include the branch name, tag, `sha-...`, and `latest` for the default branch;
- The build argument `CAOS_VERSION` is read from `version.py`.

Before the first run, confirm:

1. Repository Settings → Actions → General allows Actions;
2. Workflow permissions allow `Read and write permissions`, or the workflow relies on `packages: write`;
3. GHCR packages may be private by default, so servers must log in before pulling.

CI builds only the `linux/amd64` cloud image. Supporting an arm64 cloud means adding QEMU and `linux/arm64`, which noticeably increases build time and image size; do not blindly multi-arch the edge image.

## 5. CD: manually triggered server update

`.github/workflows/deploy.yml` supports manual triggering only and never deploys on every push.

Prepare the server first:

```bash
# The server only needs Docker + Compose, no toolchain beyond the source
cd /opt/CaosBioGuard
cp .env.example .env
# Fill in real secrets and set:
# CAOS_WEB_IMAGE=ghcr.io/<owner>/<repo>/caos-web:latest

# Log in once with a PAT that has read:packages
echo "<PAT>" | docker login ghcr.io -u <github-user> --password-stdin
```

GitHub repository secrets:

| Secret | Purpose |
|---|---|
| `DEPLOY_HOST` | Server IP/domain |
| `DEPLOY_USER` | SSH user |
| `DEPLOY_PATH` | Repository directory, e.g. `/opt/CaosBioGuard` |
| `DEPLOY_SSH_KEY` | Deployment private key |

(**Not recommended** — historical behaviour only) Previously you would run **Deploy Cloud** manually in Actions and choose `web` or `edge`. It executes `deploy/docker-update.sh`:

```bash
docker compose pull web
docker compose up -d --remove-orphans web
```

The server must `docker login ghcr.io` first, otherwise the pull returns 401.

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
