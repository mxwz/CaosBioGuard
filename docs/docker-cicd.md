# Docker 与 CI/CD（状态：未验证 · 不推荐 · 仅保留历史文件）

[**简体中文**](docker-cicd.md) | [**English**](docker-cicd_en.md)

> ## ⚠️ 重要状态声明（截至 v0.10.39-dev）
>
> **本项目推荐且仅推荐源码部署。Docker / Compose 因长期未同步更新、且当前无环境验证有效性，明确不作为推荐部署方式。**
>
> 本文保留只是为了解释仓库里仍存在的 Dockerfile / Compose / workflow 文件，正文是历史配置说明，**不要照此部署生产**：
>
> 1. **推荐部署入口**：[README 快速开始（源码部署）](../README.md#快速开始推荐源码部署)、[小白部署指南](小白部署与使用指南.md) 或 [Agent 部署手册](agent-deployment.md)。
> 2. **容器配置已与当前代码脱节**：
>    - `deploy/docker_entrypoint.py` 默认 `CAOS_CONFIG_PATH` 是 `/data/cloud.ini`（历史正文曾混写 `/data/config.ini`，已按代码修正），只生成单份 ini，不按当前 `edge.ini` + `cloud.ini` + `launch.py`（`CAOS_NODE_SERVICES`）双 ini 机制协调角色；
>    - `docker-compose.yml` 给服务传的是 `CAOS_SERVICES` / `CAOS_CLOUD_ENABLED` 等环境变量，而当前 `deployment.py` / `launch.py` 读取的是 `CAOS_NODE_SERVICES` 与 ini 里的 `[Deployment] services`；
>    - `deploy/Dockerfile.edge` 默认启动命令是 `python -m sideUI.kiosk.app`（旧演示界面），不是当前默认的生产 `sideUI.terminal`。
> 3. **CI 绿灯 ≠ Docker 可用**：`.github/workflows/ci.yml` 的 `docker` job 目前在每次 push 到 `main` 时仍会执行并**成功构建、推送** `ghcr.io/<owner>/<repo>/caos-web:latest`（实测 GitHub Actions 最近多次运行状态为 `success`）。但 CI 的 `test` job 只跑 3 个轻量测试文件（`test_docker_entrypoint.py`、`test_migration.py`、`test_runtime_lock.py`），**不做容器启动后的功能验证**。因此：
>    - **严禁因为 GHCR 上 `:latest` 镜像在自动更新就以为 Docker 路径已维护可用**；
>    - **请勿拉取 `ghcr.io/.../caos-web:latest` 部署生产，也不要在 GitHub Actions 页面手动触发 `Deploy Cloud` 工作流**（该 workflow 是 `workflow_dispatch` 手动触发，不会随 push 自动跑）。
> 4. **边缘端更不应使用 Docker**：真实摄像头、USB 串口电锁、X11/Wayland 会话都不适合 Docker Desktop 透传。边缘源码部署用 `bash deploy/install.sh --deps` + `bash deploy/pi/run_all.sh`（或 `python deploy/start.py`）。

---

## 附录：历史 Docker / CI 配置原文（仅供理解与日后重构参考，不建议执行）

## 1. 先划清范围（历史设想，现已不作推荐）

原本设想推荐先容器化**云端 Web 后台**：

- 纯云端 `services=cloud`；
- 同机 `services=cloud,edge` 的 Web 部分也可以跑容器；
- 真实摄像头、电锁、X11/Wayland 桌面终端，优先**原生部署**，不要把边缘容器当成生产默认方案。

原因很直接：边缘端依赖 `/dev/video*`、USB 串口、桌面会话和 Qt；这些在 Docker Desktop 上通常不可用，在 Linux 上也要额外 `--device`、X11 socket 和权限。云端 Web 没有这些硬件耦合，容器化收益最大。

本文的命令都在仓库根目录执行。

## 2. 云端 Docker 快速开始

```bash
cp .env.example .env
# 编辑 .env：MySQL 密码、Fernet key、Token、HMAC secret、cloud_id
docker compose up -d --build web
```

默认只绑定本机：

```text
http://127.0.0.1:6100/
```

需要局域网/外部访问时，把 `.env` 改成：

```ini
WEB_BIND_ADDRESS=0.0.0.0
```

并确认防火墙/安全组只放行必要来源；公网访问前面再加 HTTPS 反向代理。

首次启动后查管理员初始密码：

```bash
docker compose logs web | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
# 或宿主机 logs/web_admin.log
```

容器首次启动会由 `deploy/docker_entrypoint.py` 生成 `/data/cloud.ini`，放在 `caos_config` 卷里；重建容器不会重置管理员密码、数据库配置和同步密钥。

### 配置和密钥

- 历史设计：不要求从宿主机挂载配置文件，容器内 ini 路径是 `/data/cloud.ini`（未适配当前双 ini 拆分机制）；
- `CAOS_CONFIG_PATH` 控制该路径，默认 `/data/cloud.ini`；
- MySQL、S3、WebAdmin、Sync 的常用项由 `.env` 在首次生成配置时写入；
- 已有配置卷不会被环境变量覆盖，避免重启时把线上配置改掉；
- `CAOS_ENCRYPTION_KEY`、`CAOS_FLASK_SECRET_KEY`、Token 仍通过环境变量注入，不写入镜像。

如果要查看生成后的配置：

```bash
docker compose exec web sed -n '1,120p' /data/cloud.ini
```

不要把这个文件贴到群里，里面有数据库密码和同步密钥。

### MySQL 与数据

- `docker compose up` 默认会启动 `mysql`，Web 通过内部网络访问 `mysql:3306`；
- MySQL 数据在 `mysql_data` 卷；
- `dd/`、`sideUI/dd/`、`sideUI/face_images/`、`web_admin/uploads/` 仍然 bind mount 到宿主机，方便备份和迁移；
- `logs/` 也挂到宿主机，初始密码和后台报错可直接查；
- 迁移仍用 `deploy/migrate/`，但 MySQL 要用 `mysqldump`，R2 桶单独同步。

## 3. 边缘端容器（实验性）

```bash
export DISPLAY=:0
xhost +local:docker
docker compose --profile edge up -d --build edge
```

前提：

- Linux 宿主机；
- `/dev/video0` 存在；
- X11 socket 可访问；
- 云端 `web` 已启动，边缘的 `CAOS_SYNC_ENDPOINT` 指向云端 6100；
- 边缘 Web 端口默认 6101，避免和云端 6100 冲突。

Windows/macOS Docker Desktop 不支持直接透传摄像头和桌面会话，不要用这条路径做生产边缘。生产门禁终端请使用**源码部署**（`bash deploy/install.sh --deps` + `bash deploy/pi/run_all.sh` 或 `python deploy/start.py`），PyInstaller 打包仅作特定离线场景备选。

## 4. CI：GitHub Actions

> 2026-12-08 已启用。`.github/workflows/ci.yml` 和 `.github/workflows/deploy.yml` 已提交并运行；`deploy/ci/` 保留模板副本，修改时两边同步。

新增 `.github/workflows/ci.yml`：

- push 到 `main`、打 `v*` tag、PR、手动触发都会跑；
- 先跑轻量单测：Docker 配置引导、迁移工具、运行时锁；
- 再构建 `deploy/Dockerfile.web`；
- 非 PR 构建推送到 GHCR：
  `ghcr.io/<owner>/<repo>/caos-web`；
- 标签包括分支名、tag、`sha-...`、默认分支的 `latest`；
- 构建参数 `CAOS_VERSION` 从 `version.py` 读取。

第一次跑之前确认：

1. 仓库 Settings → Actions → General 允许 Actions；
2. Workflow permissions 允许 `Read and write permissions`，或依赖 workflow 里的 `packages: write`；
3. GHCR 包默认可能是 private，服务器拉取要登录。

CI 只构建 `linux/amd64` 云端镜像。要支持 arm64 云端，再加 QEMU 和 `linux/arm64`，构建时间和镜像体积都会明显增加；边缘镜像不要盲目 multi-arch。

## 5. CD：手动触发的服务器更新

新增 `.github/workflows/deploy.yml`，只支持手动触发，不随每次 push 自动上线。

先准备服务器：

```bash
# 服务器只需要 Docker + Compose，不需要源码之外的工具链
cd /opt/CaosBioGuard
cp .env.example .env
# 填入真实密钥，并设置：
# CAOS_WEB_IMAGE=ghcr.io/<owner>/<repo>/caos-web:latest

# 用有 read:packages 权限的 PAT 登录一次
echo "<PAT>" | docker login ghcr.io -u <github-user> --password-stdin
```

GitHub 仓库 Secrets：

| Secret | 用途 |
|---|---|
| `DEPLOY_HOST` | 服务器 IP/域名 |
| `DEPLOY_USER` | SSH 用户 |
| `DEPLOY_PATH` | 仓库目录，例如 `/opt/CaosBioGuard` |
| `DEPLOY_SSH_KEY` | 部署私钥 |

**（不推荐执行，仅为历史行为说明）** 手动触发是在 Actions 里运行 **Deploy Cloud**，选择 `web` 或 `edge`，它会 SSH 到服务器执行 `deploy/docker-update.sh`：

```bash
docker compose pull web
docker compose up -d --remove-orphans web
```

服务器必须先 `docker login ghcr.io`，否则 pull 会 401。

## 6. 回滚与发布纪律

- 生产 `.env` 建议固定版本号，例如 `CAOS_WEB_IMAGE=...:v0.4.32-dev`，不要长期用 `latest`；
- 回滚就是改回上一个 tag，再执行 `deploy/docker-update.sh web`；
- 发布前先 `docker compose config` 检查变量是否齐全；
- 发布后查 `docker compose ps`、`curl /api/health`、登录、人员数、同步统计；
- 数据库结构变更前先备份 `mysql_data` 或 `mysqldump`；
- 不要用 `docker compose down -v` 清生产数据。

## 7. 常见问题

**Q：容器一直重启？**

```bash
docker compose logs --tail=100 web
```

常见原因是 `.env` 少了 `CAOS_ENCRYPTION_KEY`、`CAOS_FLASK_SECRET_KEY` 或 MySQL 密码。

**Q：登录页能开，但密码不知道？**

```bash
docker compose logs web | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

如果日志没有，说明 `caos_config` 卷里已有 `Token/Salt`；继续用迁移前的密码。确实忘了，停 Web、删除 `caos_config` 卷再启动会生成新密码，但会同时丢失配置卷里的其他设置，先备份。

**Q：能不能把边缘也做成 CI 镜像？**

可以构建，但不建议默认部署。边缘需要硬件和桌面会话，镜像只能解决 Python 依赖，解决不了摄像头、电锁和显示服务器。
