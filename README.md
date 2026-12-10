<div align="center">

<img src="logo.png" alt="Caos BioGuard" width="120" />

# Caos BioGuard

**多生物识别门禁与考勤系统**

9 种识别模态 · 端侧离线通行 · 云边同步 · Web / 手机 / Agent 统一管理

[![Python](https://img.shields.io/badge/python-3.10%2B-blue?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/flask-%23000.svg?style=for-the-badge&logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![PySide6](https://img.shields.io/badge/PySide6-41CD52?style=for-the-badge&logo=qt&logoColor=white)](https://www.qt.io/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue?style=for-the-badge)](LICENSE)

[**简体中文**](README.md) | [**English**](README_en.md)

</div>

## 界面一览

**管理后台**：特征库、今日考勤、今日门禁和终端在线状态，一屏看完。

<img src="docs/screenshots/readme/web-dashboard.png" alt="管理后台仪表盘" width="100%" />

**设备管理**：边缘设备接入审批、白名单 / 黑名单 / 静默名单，以及每台终端的在线状态和独立设置。

<img src="docs/screenshots/readme/web-devices.png" alt="设备管理" width="100%" />

**端侧终端**：待机刷脸和通行结果在同一块屏上完成，考勤签到复用同一套界面，横屏大屏和 7 寸竖屏都能适配。

<p>
<img src="docs/screenshots/terminal/02-stage-pure-idle.png" alt="端侧待机" width="49%" />
<img src="docs/screenshots/terminal/01-stage-hidden-pass.png" alt="端侧通行成功" width="49%" />
</p>

**多模态能力**：九种模态的引擎可用性一目了然，可按设备逐台配置采集硬件。

<img src="docs/screenshots/readme/web-modality.png" alt="多模态模型可用性" width="100%" />

**记录查询**：考勤、门禁、操作、系统四类日志统一检索，支持按人员、时间和设备筛选。

<img src="docs/screenshots/readme/web-records.png" alt="记录查询" width="100%" />

> 截图使用演示数据，人员、设备和记录均为示例；设备标识已做脱敏处理。

## 这是什么

Caos BioGuard 把门禁和考勤做进同一套系统：端侧负责采集、识别、活体和开门，后台负责特征库、通行记录、设备和权限。断网时端侧照常识别和开门，网络恢复后自动补传；多台端侧可以汇入同一个云端统一管理。

人脸识别走本地推理，不依赖云服务；其余模态已经打通接口、模板存储和同步链路，接入对应采集设备与厂商 SDK 后仍需现场验收。

## 核心能力

系统把一次通行拆成采集、识别、决策、执行和留痕五步：端侧负责取图和特征提取，做质量检查与活体判断，再按设备上配置的名单、时段和多因子策略决定是否开门；结果同时写入本地记录，网络可用时再同步到云端。考勤复用同一套识别结果，按班次和签到规则在本地判定，所以后台断线不会阻塞上下班打卡。

| 能力 | 说明 |
|---|---|
| 识别 | 9 种模态单独或组合使用，支持质量自适应、多帧聚合与多模态融合 |
| 通行 | 白名单 / 黑名单 / 分组 / 时段 / 多因子，识别通过联动门锁并记录事件 |
| 考勤 | 签到签退、迟到早退、工时和班次，端侧离线判定，不依赖后台在线 |
| 管理 | Web 后台管人员、模板、记录、设备、名单、权限和系统设置 |
| 云边 | 多台端侧汇入一个云端，事件 outbox 补传，特征模板双向同步 |
| 多端 | 手机 PWA、微信小程序、APK，AI Agent 通过 MCP 查询和操作 |

## 九种模态

九种模态共用一套特征模板、质量评估和比对接口，差别在采集方式、特征提取器和适用场景。人脸是默认主链路；声纹、指纹、虹膜、掌纹、静脉、步态、视网膜和签名可以按终端硬件单独启用，也可以在同一台设备上组合成多因子策略，例如人脸加指纹、人脸加声纹。模态越多，对采集条件和现场标定的要求越高，实际精度应以真机验收为准。

| 模态 | 特征 / 引擎 | 典型场景 |
|---|---|---|
| 人脸 `face` | InsightFace 512 维特征，质量自适应 + 多帧聚合 | 门禁与考勤主链路 |
| 声纹 `voiceprint` | MFCC 统计池化，可接 ECAPA-TDNN 深度嵌入 | 对讲、电话二次核验 |
| 指纹 `fingerprint` | 方向场增强 + 细节点匹配，支持 500dpi 图像 | 指纹仪通行 |
| 虹膜 `iris` | Daugman 定位 + Log-Gabor 相位编码，容忍旋转 | 高安全区域 |
| 掌纹 `palmprint` | Gabor 竞争编码，支持 ±4 像素平移 | 非接触掌纹 / 掌静脉 |
| 静脉 `vein` | Frangi 管状增强 + 多视角纹理 | 指静脉、掌静脉近红外 |
| 步态 `gait` | GEI + HOG 步态特征 | 远距离、非配合通行 |
| 视网膜 `retina` | 血管分割 + 密度 / 方向 / 分叉 / 盒维数 | 最高安全等级 |
| 签名 `signature` | 静态笔迹 + 动态书写过程（速度 / 压力 / DTW） | 签字板、纸面扫描 |

> 人脸链路使用 InsightFace + ONNX Runtime 本地推理；其余模态已完成离线接口、模板存储和合成数据链路，真实精度需要接入对应硬件和厂商 SDK 后评估。

## 架构

运行时分为端侧、服务、多端和硬件四层。端侧是一个 PySide6 kiosk 进程，内部带本地 SQLite 和识别引擎，断网时仍能完成识别、开门和考勤；服务层用 Flask + Waitress，云端以 MySQL 汇总多台端侧的数据，单机部署也可以只用 SQLite。同步采用事件 outbox：端侧先把事件写进本地库，再按顺序补传，网络抖动不会直接丢记录。

<img src="docs/architecture-diagram.svg" alt="系统架构" width="100%" />

| 层 | 主要组件 | 职责 |
|---|---|---|
| 端侧 | PySide6 Kiosk、ONNX Runtime、SQLite | 采集、识别、活体、门锁控制、离线考勤 |
| 服务 | Flask + Waitress、SQLite / MySQL | 模板与记录、设备审批、名单、云边同步 |
| 多端 | PWA、微信小程序、APK、Agent（MCP） | 查询记录、采集特征、远程管理 |
| 硬件 | 串口继电器、Wiegand26、门磁、出门按钮 | 开门动作与门状态回读 |

## 部署

部署由本机启用的服务决定，配置项只有一处：

```ini
[Deployment]
services = cloud,edge
```

三种取值对应三种常见落地方式：只开 `cloud`，后台放在服务器或云主机，端侧另机部署；只开 `edge`，单台终端独立运行，适合先做试点；`cloud,edge` 让一台机器同时承担两个角色，适合单机演示或小型点位。无论哪种方式，全局云端只有一个，端侧可以有多台。

| 取值 | 角色 |
|---|---|
| `cloud` | 云端后台：主库、记录汇总、同步接收、多终端管理，无终端 UI |
| `edge` | 端侧：终端 UI + 本地库 + 本地后台，断网可离线通行与考勤 |
| `cloud,edge` | 单机：同一台机器兼任云端和端侧 |

全局云端始终只有一个，可以接多台端侧。启动前可用 `python deployment.py` 校验配置。完整步骤见[从零部署与使用指南](docs/小白部署与使用指南.md)，文件与端口边界见[部署模式说明](docs/deployment-modes.md)。

## 快速开始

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

首次启动会生成 `cloud.ini` 和 `edge.ini`，默认 `services=cloud,edge`。`install.py` 负责安装项目依赖，`start.py --check` 先做配置和端口自检，确认无误后再由 `start.py` 拉起服务；启动时读取本机的两个配置文件，按 `services` 的取值决定角色。生产环境请替换默认 token、HMAC secret 和管理员 PIN，公网访问启用 HTTPS。

**容器与打包**：云端可用 `docker compose up -d --build web` 启动；Windows 端侧用 `packaging/build_windows.ps1` 构建可执行文件、`packaging/build_installer.ps1` 生成安装包。详见 [Docker 与 CI](docs/docker-cicd.md)。

## 硬件联动

`hardware/` 提供仿真继电器、串口继电器、Wiegand26 编码、门磁、出门按钮和报警器抽象。没有硬件时可用仿真模式联调，识别通过后自动触发开门命令。配置与接线说明见[硬件端设计说明](docs/hardware-design.md)。

## 文档

| 主题 | 入口 |
|---|---|
| 部署与使用 | [从零部署与使用指南](docs/小白部署与使用指南.md) · [环境安装](docs/environment-setup.md) · [运行模式](docs/run-modes.md) · [应用说明](docs/application-guide.md) |
| 端侧终端 | [终端 UI](docs/terminal-ui.md) · [终端选型](docs/terminal-ui-selection.md) · [终端部署](docs/terminal-deployment.md) · [硬件设计](docs/hardware-design.md) |
| 云边与服务 | [云边同步协议](docs/cloud-edge-sync.md) · [部署模式](docs/deployment-modes.md) · [Web 服务端](web_admin/README.md) |
| 开发与集成 | [架构说明](docs/architecture.md) · [多模态 API](docs/biometrics-api.md) · [Agent 部署](docs/agent-deployment.md) · [插件 SDK](docs/plugin-sdk.md) |

## 能力边界

- 非人脸模态的合成数据验证只证明软件链路可运行，不代表真实硬件精度；指纹、虹膜、掌纹、静脉、视网膜需要真实采集设备和厂商 SDK。
- 启发式活体不能替代专用 PAD 模型、双目或 3D 防伪设备。
- 仿真继电器不会产生真实开门动作，生产前必须完成真机验收。
- 小程序真机上线需要 AppID、HTTPS 域名和合法服务器域名；强电接线、消防联动和现场安装应由具备资质的人员实施。

## 许可

Apache License 2.0，见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。使用前请阅读[免责与使用条款](DISCLAIMER.md)。
