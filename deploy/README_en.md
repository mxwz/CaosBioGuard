# Docker / Compose deployment

Full documentation is in [docs/docker-cicd_en.md](../docs/docker-cicd_en.md). This page keeps only the shortest entry points.

[**简体中文**](README.md) | [**English**](README_en.md)

## Cloud web

```bash
cp .env.example .env
# Edit .env: MySQL password, Fernet key, token, HMAC secret, cloud_id
docker compose up -d --build web

# Initial login password
docker compose logs web | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

It is reachable at `http://127.0.0.1:6100/` by default. For LAN/external access, set `WEB_BIND_ADDRESS` in `.env` to `0.0.0.0` and allow only necessary sources; add an HTTPS reverse proxy for public access.

The in-container configuration is `/data/cloud.ini` (cloud) or `/data/edge.ini` (edge), persisted in the `caos_config` volume; an existing config is never overwritten by environment variables. `dd/`, face images, uploads and logs are still bind-mounted to the host.

## Edge (experimental)

```bash
export DISPLAY=:0
xhost +local:docker
docker compose --profile edge up -d --build edge
```

For real cameras, locks and X11/Wayland desktop terminals, prefer native deployment and do not rely on Docker Desktop pass-through. Production edges use `deploy/pi/run_all.sh` or the PyInstaller package.

## Common commands

```bash
docker compose logs -f web
docker compose exec web sed -n '1,120p' /data/cloud.ini
docker compose down          # keeps mysql_data / caos_config / dd
docker compose down -v       # also deletes the database and config volumes (careful)
```

## CI/CD

- `.github/workflows/ci.yml`: unit tests + build the cloud image + push to GHCR;
- `.github/workflows/deploy.yml`: manually triggered SSH update of the server;
- `deploy/docker-update.sh`: server-side pull + up.

Log in once on the server before pulling from GHCR, and set
`CAOS_WEB_IMAGE=ghcr.io/<owner>/<repo>/caos-web:<tag>` in `.env`.

