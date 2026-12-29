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
> 3. **CI 已收紧、Docker 镜像自动发布与云端自动部署均已关闭（v0.10.40-dev 起）**：按维护者决定，`.github/workflows/ci.yml` 已删除 `docker` 构建/推送 job 并去除 `packages: write` 权限，CI 现在只跑轻量单测（`test_docker_entrypoint.py`、`test_migration.py`、`test_runtime_lock.py`）与 Python 编译检查。同时 `Deploy Cloud`（`deploy.yml`）已**移出 `.github/workflows/` 彻底禁用**（GitHub Actions 中不再存在、无法手动触发，历史模板归档于 `deploy/ci/deploy.yml.disabled`）。
>    - GHCR 上历史遗留的 `:latest` 镜像不再自动更新，也**未经运行验证**；
>    - **请勿拉取 `ghcr.io/.../caos-web:latest` 部署生产，也不要恢复归档的 `deploy.yml.disabled` 或重新开启自动推镜像工作流**。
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

## 4. CI：GitHub Actions（当前配置）

> 当前生效配置（自 v0.10.40-dev 起）：`.github/workflows/ci.yml` 仅保留 `test` job；`deploy/ci/ci.yml` 为相同模板副本，修改时两边保持字节一致。

当前 CI 行为：

- push 到 `main`、打 `v*` tag、PR 与手动 `workflow_dispatch` 时触发；
- 只执行：安装 `pytest cryptography` → 运行 `tests/test_docker_entrypoint.py`、`tests/test_migration.py`、`tests/test_runtime_lock.py` → `python -m compileall -q deploy web_admin runtime_lock.py`；
- **不再构建 `deploy/Dockerfile.web`，不再向 GHCR 推送任何镜像**；
- `permissions` 只有 `contents: read`（已去掉 `packages: write`），即使仓库默认权限宽松，workflow 令牌也没有推送镜像权限。

## 5. CD：原手动部署工作流（已禁用）

原 `.github/workflows/deploy.yml`（名称 `Deploy Cloud`，手动触发后 SSH 到服务器执行 `bash deploy/docker-update.sh`）**已移出 `.github/workflows/` 禁用**：

- GitHub Actions 页面不再加载 `Deploy Cloud`，没有手动触发入口，也不会被 push 触发；
- 历史内容仅作为只读归档保存在 `deploy/ci/deploy.yml.disabled`（非 `.yml` 扩展名，Actions 忽略）；
- **禁止把 `deploy/ci/deploy.yml.disabled` 复制回 `.github/workflows/`**，也不要修改后缀重新启用，除非未来 Docker 双 ini 与 `launch.py` 适配已完成并经维护者显式审批。

（以下为历史遗留服务器 `.env` / `deploy/docker-update.sh` 用法参考，仅适用于用户自行维护且已验证过的私有 Docker 环境，非本项目推荐部署路径。）

```bash
cd /opt/CaosBioGuard
# 若自行使用已验证镜像，请固定不可变版本 tag，切勿使用 latest
# CAOS_WEB_IMAGE=ghcr.io/<owner>/<repo>/caos-web:<fixed-tag>
```

历史上 `deploy/docker-update.sh web` 会执行：

```bash
docker compose pull web
docker compose up -d --remove-orphans web
```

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
