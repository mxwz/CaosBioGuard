<div align="center">

<img src="logo.png" alt="Caos BioGuard Logo" width="128" />

# Caos BioGuard

**多生物识别考勤与门禁系统 | Multi-Biometric Attendance & Access Control**

[![Python](https://img.shields.io/badge/python-3.10%2B-blue?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/flask-%23000.svg?style=for-the-badge&logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![PySide6](https://img.shields.io/badge/PySide6-41CD52?style=for-the-badge&logo=qt&logoColor=white)](https://www.qt.io/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue?style=for-the-badge)](LICENSE)

[**简体中文**](README.md) | [**English**](README_en.md)

</div>

## 1. 系统简介

CaosBioGuard 是一套覆盖边缘终端、Web 管理端、PWA/手机端和微信小程序的考勤与门禁系统。系统支持离线本地识别、在线统一管理、云边同步、硬件门锁控制和容器化部署，适用于工厂、园区、社区、实验室和办公场景。

当前内置 9 类生物识别模态：

| 类别 | 模态 |
|---|---|
| 视觉/人脸 | 人脸、虹膜、视网膜、步态、掌纹、签名 |
| 语音 | 声纹 |
| 外部采集器 | 指纹、静脉 |

完整模态为：人脸、声纹、指纹、虹膜、掌纹、静脉、步态、视网膜、签名。人脸链路基于 InsightFace 与 ONNX Runtime；其他模态已完成离线软件接口、模板存储和合成数据链路验证，真实精度需接入对应硬件和厂商 SDK 后评估。

## 2. 架构总览

```text
┌─────────────────────────────┐
│ 边缘 Kiosk：PySide6 + ONNX  │
│ 本地识别 / 活体 / 硬件控制   │
└──────────────┬──────────────┘
               │ SQLite outbox / HMAC / 幂等同步
┌──────────────▼──────────────┐
│ Web 服务：Flask + Waitress   │
│ 人员 / 模板 / 考勤 / 设备 API │
└───────┬──────────────┬──────┘
        │              │
┌───────▼──────┐ ┌─────▼──────────────────────┐
│ PWA/手机端    │ │ 微信小程序：管理员/用户双角色 │
└──────────────┘ └────────────────────────────┘
```

核心目录：

| 路径 | 说明 |
|---|---|
| `biometrics/` | 9 模态识别、融合、活体、模板存储、同步 outbox |
| `sideUI/kiosk/` | PySide6 高科技 Kiosk、Tab 页面、线程池和数据层 |
| `sideUI/terminal/` | 生产端一体机终端界面（默认 UI） |
| `web_admin/` | Flask Web 后台、多模态 API、移动端 API |
| `mobile/` | PWA 与微信小程序 |
| `hardware/` | 门锁、继电器、门磁、出门按钮、报警器硬件抽象 |
| `deployment.py` | 离线/在线、局域网/公网、`services` 服务组合校验 |
| `runtime_lock.py` | 单机单实例锁，防止同机重复启动 |
| `packaging/` | PyInstaller 打包配置 |
| `deploy/` | 统一启动器、预检脚本、Dockerfile、配置模板和部署说明 |

## 3. 部署模式

部署只由本机启用的服务决定，不再区分“一体化 / 分离式”两套代码：

```ini
[Deployment]
services = cloud,edge
```

- `cloud`：全局后台、主库、同步接收，不带终端 UI；
- `edge`：终端 UI + 本地后台 + 本地库，可离线自治；
- `cloud,edge`：同一台机器兼任两者；
- 全局云端始终只有一个，可以接多个边缘。

配置校验：

```bash
python deployment.py
```

四种场景（仅云端、仅边缘、同机、混合多边缘）的完整步骤见
[从零部署与使用指南](docs/小白部署与使用指南.md)，文件边界见
[部署服务与文件结构](docs/deployment-modes.md)，AI/Agent 部署见
[Agent 部署与运维手册](docs/agent-deployment.md)。

## 4. 部署环境要求

按角色给最低和推荐两档。完整清单（软件版本、端口、容量估算、规模选型）见
[部署硬件与软件要求](docs/deployment-requirements.md)。

| 角色 | 最低 | 推荐 |
|---|---|---|
| 边缘终端 | 4 核 64 位 CPU / 4 GB 内存 / 32 GB 磁盘 / 720P UVC 摄像头 / 1024×600 屏 | 4 核 8 线程 / 8 GB / 128 GB SSD / 1080P 摄像头 / 1280×800 触摸屏 |
| 云端后台 | 2 核 / 4 GB / 40 GB | 4 核 / 8 GB / 100 GB SSD |
| 同机 `cloud,edge` | 4 核 / 8 GB / 64 GB | 8 核 / 16 GB / 256 GB SSD |

ARM64 单板机按文档第 4 节分 A–E 五档：2 GB 只适合演示或瘦客户端，4 GB 做标准边缘，8 GB 才建议 1080P 生产；树莓派 4B/5、香橙派 3B/5 都按这个档位选，其他板卡需自行验收。ESP32/STM32 等单片机不能运行本系统。

软件基线：

- **系统**：Windows 10 22H2 / 11 x64、Ubuntu 22.04/24.04 LTS、Debian 12、Raspberry Pi OS Bookworm 64-bit；
- **Python**：3.10 以上，推荐 3.13（CI、Docker 和当前开发环境一致）；
- **数据库**：边缘用 Python 自带 SQLite，云端用 MySQL 8.0；
- **容器**：Docker 24+ 与 Compose v2，仅云端容器为生产主路径；
- **浏览器**：Chrome / Edge 100+；公网访问必须 HTTPS + 域名；
- **硬件平台**：x86_64 PC/服务器、树莓派 4B/5、香橙派 3B/5 等 ARM64 单板机（需 64 位系统，非树莓派机型需自行验收）；ESP32/STM32 等单片机不能运行本系统，只能作串口外设；
- **其他**：系统时间需 NTP 同步；Linux 需 Qt/xcb 运行库和简体中文字体。

> 2 核 2 GB 只能跑演示动画、仿真继电器和轻量后台，不建议用于真人脸识别生产。
> 不需要独立显卡，人脸推理默认走 CPU；GPU 属于非默认、需自行验证的配置。

## 5. 硬件联动

`hardware/` 提供：

- 仿真继电器：无硬件时联调；
- 串口继电器：按配置发送十六进制开门/关门命令；
- Wiegand26 编码：外部读卡器适配；
- 门磁、出门按钮、报警器和外部读卡器健康状态；
- Kiosk 识别通过后自动调用解锁。

示例：

```ini
[Hardware]
enabled=true
mode=simulator
serial_port=COM3
baudrate=9600
open_command=A0 01 01 A2
close_command=A0 01 00 A1
unlock_duration=3
```

详见 [硬件端设计说明](docs/hardware-design.md)。

## 6. 快速开始

先对照第 4 节确认机器满足最低要求，再按角色安装依赖。

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python deploy\install.py --install-deps
python deploy\start.py --check
python deploy\start.py
```

Linux / 树莓派：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python deploy/install.py --install-deps
python deploy/start.py --check
python deploy/start.py
```

默认配置是 `services=cloud,edge`（同机兼任云端和边缘）。只做云端后台时把 `config.ini` 改成 `services=cloud`；只做门禁边缘时改成 `services=edge`，再重启。

生产环境必须替换默认 token、HMAC secret、管理员 PIN，并在公网模式下启用 HTTPS。

### 6.1 迁移与备份

迁移代码在 `deploy/migrate/`，默认把包写到 `migrations/`：

```bash
python -m deploy.migrate backup
python -m deploy.migrate push user@host --apply --target-dir /home/user/CaosBioGuard
```

`push` 先打包再传输；SSH/SCP 不通时仍会保留本机迁移包。迁移范围是 `config.ini`、`dd/`、`sideUI/dd/`、`sideUI/face_images/`、`web_admin/uploads/`，不含源码和 `.venv/`。详见 [deploy/migrate/README.md](deploy/migrate/README.md)。

## 7. 打包与 Docker

边缘端可执行文件：

```powershell
.\packaging\build_windows.ps1 -Clean
```

Inno Setup 安装包：

```powershell
.\packaging\build_installer.ps1
```

容器部署：

```bash
cp .env.example .env
# 填好密钥、MySQL 密码和 CAOS_CLOUD_ID
docker compose up -d --build web
```

首次登录密码：

```bash
docker compose logs web | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

云端容器是主路径；边缘容器需要摄像头、X11/Wayland 和串口，生产环境优先原生部署。详见 [docs/docker-cicd.md](docs/docker-cicd.md)。

相关文件：

- `packaging/edge_kiosk.spec`
- `packaging/windows_installer.iss`
- `deploy/Dockerfile.web`
- `deploy/Dockerfile.edge`
- `docker-compose.yml`
- `.github/workflows/ci.yml`
- `.github/workflows/deploy.yml`

## 8. 文档导航

- [部署硬件与软件要求（最低 / 推荐）](docs/deployment-requirements.md)
- [环境安装与配置说明](docs/environment-setup.md)
- [运行流程与模式切换](docs/run-modes.md)
- [应用说明](docs/application-guide.md)
- [部署模式说明](docs/deployment-modes.md)
- [端侧终端 UI 说明](docs/terminal-ui.md)
- [端侧终端选型手册](docs/terminal-ui-selection.md)
- [端侧终端部署手册](docs/terminal-deployment.md)
- [硬件端设计说明](docs/hardware-design.md)
- [模型与厂商 SDK 双后端说明](docs/vendor-sdk-backends.md)
- [云边同步协议](docs/cloud-edge-sync.md)
- [多生物识别 API](docs/biometrics-api.md)
- [Web 服务端文档](web_admin/README.md)
- [边缘端历史文档](sideUI/README.md)

## 9. 当前能力边界

- 非人脸模态的合成数据验证只证明软件链路可运行，不代表真实硬件精度。
- 指纹、虹膜、掌纹、静脉、视网膜等需要真实采集设备和厂商 SDK。
- 启发式活体不能替代专用 PAD 模型、双目或 3D 防伪设备。
- 仿真继电器不会产生真实开门动作，生产前必须完成真机验收。
- 小程序真机上线需要 AppID、HTTPS 域名和合法服务器域名配置。
- 强电接线、消防联动和现场安装应由具备资质的人员实施。
