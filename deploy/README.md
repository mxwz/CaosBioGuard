# 部署入口说明（推荐源码部署）

[**简体中文**](README.md) | [**English**](README_en.md)

> **当前推荐结论（v0.10.39-dev 起明确）**：**只推荐源码部署**。Docker / Compose 未随主线同步更新，且当前无环境验证有效性，**不推荐用于任何实际部署**（下面的 Docker 命令仅为保留文件的历史参考，不要照此上生产）。

## 1. 源码部署（推荐）

统一入口对所有操作系统一致（Windows 把 `.venv/bin/python` 换成 `.venv\Scripts\python.exe`，或直接激活 venv 后用 `python`）：

```bash
# 1. 拉源码 + 模型（首次必须先 git lfs install；Gitee 免费仓库不支持 LFS，模型需另拉或从已部署机器拷 models/）
git clone https://github.com/mxwz/CaosBioGuard.git
cd CaosBioGuard
git lfs pull

# 2. 安装依赖与自检（Linux 桌面/树莓派推荐 bash deploy/install.sh --deps 自动装 apt 运行库）
#    Windows: deploy\install.cmd --deps
bash deploy/install.sh --deps

# 3. 按本机角色修改 edge.ini / cloud.ini 的 [Deployment] services（不要改废弃的 config.ini）
#    注意：首次会自动生成两份 ini 且默认 services=cloud,edge —— 纯云端必须改 cloud.ini 为 services=cloud 并把 edge.ini 备份移走；
#    边缘改设备号要同时改 edge.ini 的 [Kiosk] device_id 和 [Sync] device_id。
# 4. 预检与启动
.venv/bin/python deploy/start.py --check
.venv/bin/python deploy/start.py

# 5. 开机自启（官方脚本，当前用户级，免 sudo）
.venv/bin/python autostart.py enable
```

更多文档入口：

- 从零图文部署（小白必读）：[docs/小白部署与使用指南.md](../docs/小白部署与使用指南.md)
- AI Agent 执行部署与运维（推荐源码、含安全红线）：[docs/agent-deployment.md](../docs/agent-deployment.md)
- 树莓派一键部署：[deploy/pi/README.md](pi/README.md)
- 整机迁移（自动打包/恢复 `edge.ini`、`cloud.ini` 与本地数据）：[deploy/migrate/README.md](migrate/README.md)
- 本机角色与服务规划：[docs/deployment-modes.md](../docs/deployment-modes.md)

## 2. Docker / Compose（未验证 · 不推荐 · 仅历史参考）

完整历史说明见 [docs/docker-cicd.md](../docs/docker-cicd.md)。**不要据此部署生产，也不要手动触发 GitHub Actions 的 `Deploy Cloud` 工作流。**

已知与主线不一致点（仅列举，不代表穷尽）：

- 容器入口 `deploy/docker_entrypoint.py` 生成单份 ini（默认 `/data/cloud.ini`），未按 `launch.py` 的双 ini + `CAOS_NODE_SERVICES` 协调机制工作；
- `docker-compose.yml` 注入 `CAOS_SERVICES` 等变量，而当前角色解析读 `CAOS_NODE_SERVICES` 与 ini 的 `[Deployment] services`；
- `deploy/Dockerfile.edge` 默认 `CMD` 是旧演示 `sideUI.kiosk.app`，不是生产 `sideUI.terminal`；
- `.github/workflows/ci.yml` 的 `docker` job 目前每次 push `main` 仍会构建并推送 `ghcr.io/<owner>/<repo>/caos-web:latest`：**构建成功 ≠ 部署可用**，请勿拉取 `:latest` 用于生产。

若确需查看历史容器用法（仅用于理解遗留文件）：

```bash
cp .env.example .env
docker compose config
docker compose logs web | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

生产服务器源码部署的 HTTPS 反代参考：[docs/https-and-certificates.md](../docs/https-and-certificates.md)。
