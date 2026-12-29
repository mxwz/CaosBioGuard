# 运行流程与模式切换说明

[**简体中文**](run-modes.md) | [**English**](run-modes_en.md)

> 历史参考：部署方式已改为 `[Deployment] services`。新手部署、四种场景和常见问题请看
> [从零部署与使用指南](小白部署与使用指南.md)；本文只保留旧命令与环境准备片段。

## 1. 首次环境准备

在项目根目录执行。

### Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements/requirements-edge.txt
```

Web 后台额外依赖：

```powershell
pip install -r requirements/requirements-web.txt
```

验证：

```powershell
python -m pytest -q
python deployment.py
```

### Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements/requirements-edge.txt
python -m pytest -q
python deployment.py
```

## 2. 源码运行入口

### 2.1 边缘 Kiosk

```powershell
python -m sideUI.kiosk.app
```

职责：摄像头采集、人脸/多模态识别、活体检测、本地模板库、事件记录、硬件继电器控制。

### 2.2 Web 后台

开发模式：

```powershell
$env:FLASK_ENV='development'
$env:FLASK_PORT='6100'
python -m web_admin.app
```

生产模式：

```powershell
$env:FLASK_ENV='production'
$env:FLASK_PORT='6100'
python -m web_admin.app
```

生产模式使用 Waitress；公网部署仍需 Nginx/Caddy/Traefik 终止 HTTPS。

### 2.3 PWA 手机端

1. 启动 Web 后台。
2. 浏览器打开 `http://<边缘机IP>:6100/mobile/`。
3. 浏览器菜单选择“添加到主屏幕”。

### 2.4 微信小程序

1. 用微信开发者工具打开 `mobile/miniprogram/`。
2. 在 `mobile/miniprogram/utils/api.js` 中配置 API 地址。
3. 真机上线需要 AppID、HTTPS 域名和合法服务器域名。

## 3. 部署组合运行流程（按 [Deployment] services）

### 模式 A：离线 + 局域网 + 服务边缘集成

配置：

```ini
[General]
networkmode=offline

[Deployment]
operation_mode=offline
network_scope=lan
services=cloud,edge

[Cloud]
enabled=false

[Hardware]
enabled=true
mode=simulator
```

运行：

```powershell
python -m sideUI.kiosk.app
```

流程：本地采集 → 本地质量门控 → 本地模型/SDK 模板匹配 → 本地事件库 → 继电器开门。断网可用，事件进入 outbox。

### 模式 B：离线 + 局域网 + 服务边缘分离

```ini
[General]
networkmode=offline

[Deployment]
operation_mode=offline
network_scope=lan
services=edge

[Cloud]
enabled=true

[Sync]
endpoint=https://center.example.com/api/sync/events
secret=long-hmac-secret
```

运行：

```powershell
python -m sideUI.kiosk.app
```

流程：边缘端使用本地缓存继续识别；离线期间事件写入 outbox；网络恢复后按 HMAC、幂等键和重试策略补传中心服务。

### 模式 C：在线 + 局域网 + 集成

```ini
[General]
networkmode=online

[Deployment]
operation_mode=online
network_scope=lan
services=cloud,edge

[Cloud]
enabled=false
```

运行：

```powershell
python -m sideUI.kiosk.app
$env:FLASK_ENV='production'; python -m web_admin.app
```

适合同机 Web 管理、局域网 PWA、小规模单点位。

### 模式 D：在线 + 局域网 + 分离

```ini
[General]
networkmode=online

[Deployment]
operation_mode=online
network_scope=lan
services=edge

[Cloud]
enabled=true

[Sync]
endpoint=http://center.lan:6100/api/sync/events
secret=long-hmac-secret
```

运行：

1. 中心服务器启动 Web 后台和数据库。
2. 各边缘终端启动 Kiosk。
3. 边缘终端通过内网同步模板和事件。

### 模式 E：在线 + 公网 + 分离

```ini
[General]
networkmode=online

[Deployment]
operation_mode=online
network_scope=public
services=edge
public_base_url=https://guard.example.com

[WebAdmin]
protocol=https
cors_origins=https://app.example.com

[Cloud]
enabled=true

[Sync]
endpoint=https://guard.example.com/api/sync/events
secret=long-hmac-secret
```

运行：

1. 中心服务监听内网端口，例如 `127.0.0.1:6100`。
2. 反向代理配置 HTTPS 证书并转发到 Web 服务。
3. 边缘 Kiosk 启动并保留本地缓存。
4. PWA/小程序通过 HTTPS 访问。

## 4. Docker 运行

```bash
cp .env.example .env
# 填 MySQL 密码、Fernet key、Token、HMAC secret、CAOS_CLOUD_ID
docker compose up -d --build web
```

> **Docker 未验证、不推荐（v0.10.39-dev 起）**：推荐所有角色（含中心 Web 云端）均使用**源码部署**（见 [小白部署与使用指南](小白部署与使用指南.md) 与 [Agent 部署手册](agent-deployment.md)）。旧容器入口首次启动会在 `caos_config` 卷生成单份 `/data/cloud.ini`（非 `/data/config.ini`），未对齐当前双 ini 与 `CAOS_NODE_SERVICES` 机制；CI 已关闭自动推 `caos-web:latest` 并禁用 `Deploy Cloud`（CI 只跑测试），仓库遗留的 `:latest` 镜像不代表可运行。以下 Docker 段落仅作遗留历史参考，切勿用于生产部署。

完整命令、CI/CD 和排障见 [docker-cicd.md](docker-cicd.md)。

## 5. Windows 打包

### 5.1 构建 exe

```powershell
pip install -r requirements/requirements-edge.txt -r requirements/requirements-build.txt
.\packaging\build_windows.ps1 -Clean
```

产物：

```text
dist/CaosBioGuardKiosk/CaosBioGuardKiosk.exe
```

这是 PyInstaller 单目录包，不是单文件 exe。单目录启动更快，也更适合模型、Qt 和硬件依赖。

### 5.2 Inno Setup 安装包

推荐使用自动查找编译器的脚本：

```powershell
.\packaging\build_installer.ps1
```

如果 Inno Setup 已加入 PATH，也可以直接执行：

```powershell
ISCC packaging/windows_installer.iss
```

产物：

```text
dist/installer/CaosBioGuardKioskSetup.exe
```

仓库已提供 `packaging/windows_installer.iss`。如果当前机器未安装 Inno Setup，只能生成 PyInstaller 目录，不能生成安装程序。

## 6. Android APK 说明

当前项目的边缘端是 PySide6，PyInstaller 不能直接生成 APK。手机端当前形态是 PWA 和微信小程序。

若需要原生 APK，推荐低成本路线：Capacitor 包装现有 `mobile/` Web/PWA。

条件：

- Node.js/npm；
- JDK 17；
- Android Studio；
- Android SDK Platform、Build-Tools、Platform-Tools；
- 原生壳中配置 API Base URL，公网必须 HTTPS；
- 正式发布需要签名 keystore，调试包可直接生成 debug APK。

典型命令：

```powershell
npm install
npx cap add android
npx cap sync
cd android
.\gradlew assembleDebug
```

调试 APK 路径通常为 `android/app/build/outputs/apk/debug/app-debug.apk`。

### Kivy / BeeWare 是否可行

- Kivy 可以通过 Buildozer/python-for-android 生成 APK，但当前 PySide6 界面不能复用，需要重写为 Kivy UI；OpenCV、ONNX Runtime、摄像头、ARM 原生依赖和权限适配也较复杂。
- BeeWare/Briefcase/Toga 同样可以做 Android 应用，但也需要把 PySide6 界面重写为 Toga；摄像头、门禁硬件和视觉推理生态不如原生/Kotlin 成熟。
- PySide6 QWidget 不能直接作为常规 Android APK 运行；Qt 官方 Android 路线更适合 QML/Qt Quick 或 C++，不是现有 QWidget 代码直接打包。
- 本项目推荐：手机管理端用 Capacitor，边缘端继续用 PySide6；若手机端必须本地跑视觉模型，再考虑 Kotlin + ONNX Runtime Android 的原生方案。

## 7. 启动后检查

```powershell
python deployment.py
python -m pytest -q
pip check
```

检查项：

- 模型是否可加载；
- 摄像头和采集器是否在线；
- 公网模式是否 HTTPS；
- SDK 不可用时是否允许模型回退；
- 同步端点和 HMAC secret 是否一致；
- 硬件是否处于 simulator/serial 正确模式。

