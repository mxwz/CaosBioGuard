# 环境安装与配置说明

[**简体中文**](environment-setup.md) | [**English**](environment-setup_en.md)

本文面向管理员和部署人员，说明 CaosBioGuard 的虚拟环境、依赖、密钥、端口和运行配置。普通用户通常只需要访问管理员提供的 Web/PWA/小程序地址，不需要自行安装 Python 环境。

## 1. 部署要求

硬件性能（CPU、内存、磁盘、显示、摄像头、外设）、软件版本（系统、Python、MySQL、Docker、浏览器）、端口和容量估算，统一以 [部署硬件与软件要求](deployment-requirements.md) 为准。

本文只讲**装环境这一步**需要的前提：

- 64 位操作系统，具备管理员/`sudo` 权限；
- 至少 10 GB 可用磁盘（源码 + 虚拟环境 + 模型约 2 GB）；
- 能访问 pip 源；离线安装需提前准备 wheel 包；
- 边缘端需要可用的图形会话（本机屏幕或 X11/Wayland），纯无头机器只能跑云端后台；
- 部署前确认 `[Deployment] services`，再按角色安装依赖（edge / web / all）。

## 2. Python 与虚拟环境

当前推荐 Python 3.13。不要复用从其他机器迁移来的 `.venv`，应重新创建。

### 一键安装（推荐）

项目提供自动识别操作系统与 CPU 架构的安装脚本，会自动创建或复用 `.venv`，并按角色安装 `requirements/` 下的依赖。

Windows PowerShell：

```powershell
cd C:\Users\yourname\Documents\work\py\CaosBioGuard
.\scripts\install_deps.ps1              # 边缘 Kiosk（默认角色）
.\scripts\install_deps.ps1 -Role web    # Web 服务端
.\scripts\install_deps.ps1 -Role all    # 全部依赖
```

Linux / macOS：

```bash
cd /path/to/CaosBioGuard
bash scripts/install_deps.sh            # 边缘 Kiosk（默认角色）
bash scripts/install_deps.sh web        # Web 服务端
bash scripts/install_deps.sh all        # 全部依赖
```

依赖角色对应关系：

| 角色 | 依赖文件 | 适用场景 |
|---|---|---|
| edge | requirements-edge.txt | 边缘 Kiosk、PySide6 桌面端 |
| web | requirements-web.txt | Web 管理后台（Flask） |
| build | requirements-build.txt | PyInstaller 打包工具 |

### 手动安装

Windows PowerShell：

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip setuptools wheel
pip install -r requirements/requirements-edge.txt
```

如果 PowerShell 阻止激活脚本，可执行：

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

Linux/macOS：

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip setuptools wheel
pip install -r requirements/requirements-edge.txt
```

## 3. 密钥与敏感配置

禁止把真实密码、Token、HMAC Secret、云存储密钥写入代码或模板文件。使用本机未入库的 `edge.ini` / `cloud.ini`（保持 `chmod 600`）或下列环境变量（代码中实际读取的变量如下，优先于对应 ini 值）：

### 主要环境变量

| 变量 | 用途 |
|---|---|
| `CAOS_FLASK_SECRET_KEY` | Flask 会话签名密钥 |
| `CAOS_SYNC_TOKEN` | 云边同步 Bearer Token |
| `CAOS_AGENT_TOKEN` | Agent 接口 Bearer Token |
| `CAOS_HMAC_SECRET` / `CAOS_SYNC_HMAC_SECRET` | 同步请求 HMAC 签名密钥（高于 `Sync.secret` 等 ini 项） |
| `CAOS_NODE_SERVICES` | 本机角色 `services` 覆盖（`launch.py` 会自动注入给子进程） |
| `CAOS_NODE_CONFIG` / `CAOS_EDGE_CONFIG` / `CAOS_CONFIG_PATH` | 分别覆盖启动器节点 ini、`edge.ini`、`cloud.ini` 的文件路径（默认根目录对应文件） |
| `CAOS_ENCRYPTION_KEY` | 生物模板和原始采集样本加密密钥 |

生成 Fernet 密钥：

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

生产环境缺少 Flask 密钥或模板加密密钥时，系统应拒绝启动或拒绝写入，不允许静默降级为明文。

## 4. 端口配置

Web 管理端默认使用非常用端口：

- 默认端口：`6100`
- 默认地址：`http://127.0.0.1:6100`

可在 `[WebAdmin]` 中修改：

```ini
[WebAdmin]
host = 0.0.0.0
port = 6100
protocol = http
```

局域网访问时可监听 `0.0.0.0`，但应配合防火墙、登录限速和强 Token。公网访问建议使用 HTTPS 反向代理，并在云安全组或防火墙中限制来源。

## 5. 常用运行方式

### 边缘 Kiosk

```powershell
python -m sideUI.kiosk.app
```

### Web 管理端

```powershell
python -m web_admin.app
```

### 运行测试

```powershell
python -m pytest -q
python -m compileall -q .
python -m pip check
```

### 部署模式校验

```powershell
python deployment.py --validate
```

### Docker Compose

```powershell
Copy-Item .env.example .env
# 编辑 .env，填入强密码、Token 和 Fernet key
docker compose config
docker compose up -d --build web
```

Docker 模式下 MySQL 不向宿主机发布 3306，Web 默认只绑定 `127.0.0.1:6100`。需要局域网访问时，将 `.env` 中的 `WEB_BIND_ADDRESS` 改为 `0.0.0.0`，并确认防火墙策略。

> **Docker 未验证、不推荐（v0.10.39-dev 起）**：以下容器说明仅作历史参考。`deploy/docker_entrypoint.py` 在 `caos_config` 卷生成的默认单 ini 实际是 `/data/cloud.ini`（不是旧文档写的 `/data/config.ini`），且未适配当前 `edge.ini` + `cloud.ini` 双 ini 机制；历史遗留的 `caos-web:latest` 镜像不代表可运行（CI 已关闭自动推送，只跑测试），**不要据此部署生产**。完整历史说明与 CI/CD 见 [docker-cicd.md](docker-cicd.md)（推荐只看源码部署 [小白指南](小白部署与使用指南.md)）。

## 6. HTTPS 与反向代理

局域网测试可以使用 HTTP；公网模式应启用 HTTPS。HTTPS 可作为可选项接入，不与应用强绑定。

常见方式：

- Cloudflare 证书或腾讯云免费证书
- Nginx / Caddy / Traefik 反向代理
- 后端继续监听 `127.0.0.1:6100`
- 公网 443 端口转发到内部 `6100`

公网部署还应配置：

- 安全组仅放行必要端口
- 可选管理后台 IP 白名单
- 强密码和登录失败锁定
- HMAC/Bearer 机器接口鉴权
- 日志审计和定期备份

## 7. 配置检查清单

上线前至少确认：

- 已重新创建当前机器可用的 `.venv`
- `pip check` 无冲突
- 全量测试通过
- 真实密钥未写入代码
- 模板和原始采集样本已加密
- Web 端口不是默认弱配置或已做访问控制
- 公网模式已启用 HTTPS
- 离线、在线、局域网、公网、集成、分离模式均已按实际场景验证
- 备份、回退、注销封存和管理员锁定流程可正常使用
