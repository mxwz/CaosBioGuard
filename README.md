<div align="center">

<img src="logo.png" alt="Caos BioGuard" width="112" />

# Caos BioGuard

**面向现场的多生物识别门禁与考勤平台**

9 种生物模态 · 端侧离线运行 · 云边协同 · Web / 移动端 / Agent 统一管理

[![CI](https://github.com/mxwz/CaosBioGuard/actions/workflows/ci.yml/badge.svg)](https://github.com/mxwz/CaosBioGuard/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/Flask-3.x-000000?logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![PySide6](https://img.shields.io/badge/PySide6-6.6%2B-41CD52?logo=qt&logoColor=white)](https://doc.qt.io/qtforpython/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

[**简体中文**](README.md) · [**English**](README_en.md) · [**Gitee 国内镜像**](https://gitee.com/hundunait/CaosBioGuard) · [部署指南](docs/小白部署与使用指南.md) · [架构说明](docs/architecture.md)

</div>

---

Caos BioGuard 是一套面向园区、工地、机房、实验室等现场的门禁与考勤系统。它把生物特征采集、质量评估、活体判断、1:N 识别、门锁联动、考勤判定、设备管理和云边同步放在同一套代码中：端侧负责实时识别与开门，云端负责全局人员与模板、设备审批、记录汇总、权限和审计。网络中断时端侧继续本地运行，网络恢复后通过事件 outbox 按顺序补传。

项目采用**单一代码库 + 运行角色配置**。同一份代码可以只运行云端、只运行边缘，或在一台机器上同时承担两种角色；角色由 `[Deployment] services` 决定，而不是维护两套分支。人脸识别使用 InsightFace + ONNX Runtime 本地推理，不依赖公有云；其余八种模态已经打通引擎接口、模板存储和同步链路，接入对应采集设备与厂商 SDK 后仍需完成现场验收。

> **项目定位**：工程实践与自用部署，按 Apache License 2.0 开源。默认配置面向受控网络，不宣称企业级安全加固；投入真实业务前，请完成安全评估、个人信息保护影响评估和现场验收。详见 [免责与使用条款](DISCLAIMER.md)。
>
> **国内镜像**：如果 GitHub 访问缓慢或无法打开，可使用 Gitee 镜像仓库 [gitee.com/hundunait/CaosBioGuard](https://gitee.com/hundunait/CaosBioGuard)。GitHub 为主仓库，推送时会同步更新 Gitee 镜像；Web 管理端的登录页和侧栏底部也提供两个仓库入口。

## 项目特点

- **端侧自治**：识别、开门、考勤都在本地完成；断网时业务不中断，事件进入 outbox，恢复后自动补传。
- **九种模态，一套模板**：人脸是当前生产主链路，其余模态共享质量门控、特征存储、融合策略和同步通道，可按点位逐步启用。
- **云边一致**：云端负责全局视图和跨设备协调，边缘保留本地决策；同字段冲突进入审计表，不直接覆盖现场数据。
- **多端管理**：Web 后台、PWA、微信小程序、Android APK 和 MCP Agent 共用同一套服务端接口。
- **现代化 Web 控制台（Biometric Deck 仪器设计系统）**：默认「墨绿深空 · 生物识别舱」科幻主题，顶栏光学主题拨盘可一键切换「冷黑舰桥 · 战术 HUD」「钛白冷银 · 光学实验室」两套科幻皮肤，并完整保留「琥珀 · 日间」「墨夜 · 夜间」经典主题随时切回。界面采用 76px 蚀刻编号导轨坞（悬停/键盘聚焦浮出铭牌，可展开至 236px）、58px 贴顶指令母线（真实在线状态与版本号芯片、等宽时钟、主题拨盘、方角用户菜单）、取景 L 角微方角面板、右上角斜切按钮与开放数据矩阵；背景 Canvas 遥测为低帧率微动效并遵循 `prefers-reduced-motion`，切回琥珀/墨夜自动隐藏 Deck 画布、恢复经典主题样式与跨页过渡。登录页为左生物信号视场 + 右固定仪器登录台，切换密码/人脸 / 声纹数字口令（`voice_challenge`）/ 签名时右侧登录面板位置保持不变，签名模式实时在左侧镜像笔迹并绘制书写速度谱；底部保留 GitHub 与 Gitee 国内镜像入口。
- **多模态登录**：Web 管理端支持**管理员密码**（密码页含「管理员账号 / 姓名」输入框，默认 `admin`，内置 `admin` 与角色管理员均可登录）、人脸、**声纹·数字口令挑战（`voice_challenge`）**、签名登录；**自由朗读声纹（`voiceprint`）永久禁止用于后台登录与认证**（后端硬拒并计限流）。人脸、声纹口令按当前浏览器与本机硬件自动检测；签名登录不依赖数位板或触摸屏，鼠标、触控板、触摸屏、触控笔均可直接在米字格书写框中手写且四通道独立建模；未注册、范围不含 Web 或未启用的模态会置灰并标注原因。
- **内置 AI 助手**：后台自带对话界面，直连系统工具、技能、MCP 与联网搜索；可查询、可在确认后修改配置/人脸/同步。模型提供商、外部服务、联网搜索与 Dify 实例集中在「模型服务」菜单由部署者自配，仓库不含任何密钥；支持会话搜索与上下文管理、停止 / 中断以及从断点继续生成，长对话使用右侧轮播缩略导航快速定位。
- **Agent 中心（多 Agent）**：主 Agent 可把任务拆成多个子任务并汇总，通用子 Agent 支持多轮思考与连续工具调用；轮数、次数、超时、上下文预算、拆单数、并发数以及对话轮数等限制都在「运行参数」里由管理员定义并持久保存，不再写死；工具执行期间持续写心跳，Agent 可用 `wait_for` 等待、用 `tool_logs` 查看进度，长任务不会被误判成卡死；任务异步运行，可随时停止 / 中断；巡检日报、运行日志、设备、人脸库、配置、系统运维等子 Agent 各司其职；日报可定时生成并推送，日志可一键分析，全部运行留痕。
- **巡检日报**：每日汇总设备在线、门禁异常、考勤和运行日志，按严重度与异常类别（如门禁未注册人员、考勤迟到、设备离线）给出结论、原因和处置建议，支持定时推送与历史日报结构化查看。
- **运行统计**：一级菜单「统计」提供 Token 用量与工具调用两个只读页面，按天 / 提供商 / 模型 / 工具汇总，并保留每次调用的耗时、状态、心跳与事件，数据独立落 `telemetry.db`。

## 目录

- [项目特点](#项目特点)
- [界面预览](#界面预览)
- [核心能力](#核心能力)
- [生物识别模态](#生物识别模态)
- [系统架构](#系统架构)
- [部署形态](#部署形态)
- [快速开始（推荐源码部署）](#快速开始推荐源码部署)
- [配置说明](#配置说明)
- [项目结构](#项目结构)
- [硬件与终端](#硬件与终端)
- [接口与集成](#接口与集成)
- [安全与合规](#安全与合规)
- [上线前检查清单](#上线前检查清单)
- [文档](#文档)
- [贡献](#贡献)
- [许可证](#许可证)
- [致谢](#致谢)

## 界面预览

Web 管理端默认采用 **Biometric Deck** 仪器视觉（默认「墨绿深空」，可在右上主题拨盘切换「冷黑舰桥」「钛白冷银」，或切回经典的「琥珀」「墨夜」主题，主题偏好记忆在本地浏览器）：深墨绿黑基底配荧光青与琥珀金强调、蚀刻编号模块导轨坞（默认收起为 76px 图标坞，悬停浮出功能铭牌，点导轨接缝拨杆展开文字树）、贴顶指令母线、取景框 L 角细线面板、斜切主按钮与去斑马纹开放数据矩阵。导航按「总览 / 生物识别 / 运营 / 智能 / 系统」分组：总览为仪表盘；生物识别为多模态管理（特征管理 / 特征比对 / 模型可用性）；运营包含记录查询、设备管理、数据统计；智能包含运行日志、AI 助手、模型服务、Agent 中心、巡检日报、统计；系统包含常规设置、枚举管理、业务模板、数据库配置、对象存储 R2、安全设置、通知设置和关于系统。登录页左侧为生物信号视场（实时镜像签名笔迹与书写速度谱），右侧为固定不滑移的仪器登录台，支持密码与多模态认证，底部保留 GitHub 与 Gitee 镜像入口。下方截图为默认「墨绿深空」主题效果。

以下截图使用演示数据，人员、设备、记录和对话均为示例，机器码、UID 与密钥指纹已脱敏。

| 登录页 | 仪表盘 |
| :---: | :---: |
| <img src="docs/screenshots/readme/web-login.png" alt="多模态登录页" width="100%" /> | <img src="docs/screenshots/readme/web-dashboard.png" alt="管理后台仪表盘" width="100%" /> |

| 记录查询 | 设备管理 |
| :---: | :---: |
| <img src="docs/screenshots/readme/web-records.png" alt="记录查询" width="100%" /> | <img src="docs/screenshots/readme/web-devices.png" alt="设备管理" width="100%" /> |

| 多模态管理 · 模型可用性 | AI 助手 |
| :---: | :---: |
| <img src="docs/screenshots/readme/web-modality.png" alt="多模态模型可用性" width="100%" /> | <img src="docs/screenshots/readme/web-ai-assistant.png" alt="AI 助手" width="100%" /> |

| Agent 中心 | 巡检日报 |
| :---: | :---: |
| <img src="docs/screenshots/readme/web-agents.png" alt="Agent 中心" width="100%" /> | <img src="docs/screenshots/readme/web-agent-reports.png" alt="巡检日报" width="100%" /> |

| 端侧待机（横屏） | 端侧考勤签到（横屏） |
| :---: | :---: |
| <img src="docs/screenshots/terminal/02-stage-pure-idle.png" alt="端侧待机" width="100%" /> | <img src="docs/screenshots/terminal/10-attendance-stage-checkin.png" alt="端侧考勤签到" width="100%" /> |

<p align="center">
  <img src="docs/screenshots/terminal/03-portrait-hidden-pass.png" alt="竖屏通行" width="42%" />
</p>

端侧 UI 使用 PySide6 实现，同时适配横屏大屏和竖屏面板：横屏用于门岗、前台和桌面终端，竖屏用于窄边通道、7 寸门禁机和立式闸机。界面按“待机—识别—结果—复位”组织，通行成功、拒绝、活体失败和未注册人员都有明确的状态反馈；考勤签到与门禁通行复用同一套识别链路。

## 核心能力

| 能力 | 说明 |
|---|---|
| 多模态识别 | 9 种模态可单独或组合使用；统一质量门控、多帧聚合、分数融合和引擎故障容错，支持加权、任一通过、全部通过三种融合策略 |
| 通行控制 | 白名单、黑名单、分组、时段、多因子规则；识别通过后联动继电器开门，或向 Wiegand26 控制器输出通行结果，并记录事件与拒绝原因 |
| 考勤管理 | 签到、签退、迟到、早退、工时和班次；端侧按本地规则判定，后台断线不影响打卡，恢复后补传 |
| 设备与边缘 | 设备接入审批、白名单/黑名单/静默名单、设备别名、逐台模态配置、远程参数下发和在线状态监测 |
| 云边同步 | 本地事务写 outbox，HMAC-SHA256 签名，幂等键去重，指数退避与死信重放；模板走独立加密通道 |
| 智能助手与模型服务 | 内置 AI 助手直连系统工具、技能、MCP 与联网搜索；支持会话与上下文管理、停止 / 续写；「模型服务」统一配置模型提供商、外部服务、联网搜索、Dify 与能力清单 |
| Agent 中心与巡检日报 | 主 Agent 派单与子 Agent 多轮工具循环，运行参数持久化、异步执行并可停止 / 中断；巡检日报按严重度和类别（门禁、考勤、设备、日志）结构化渲染与定时推送 |
| 运行统计 | 「统计」菜单下 Token 用量与工具调用只读页面，按天 / 提供商 / 模型 / 工具汇总，并保留每次调用耗时、状态、心跳与事件 |
| 管理与审计 | Web 后台管人员、特征、记录、设备、名单、角色和系统设置；考勤/门禁/操作/系统日志统一检索 |
| 多端接入 | 手机 PWA、微信小程序、Capacitor Android APK，以及通过 MCP 接入的 AI Agent |
| 扩展能力 | 通知渠道、人脸存储后端、Agent 工具均通过插件注册；厂商 SDK 通过 adapters 统一为内部接口 |

系统把一次通行拆成五个阶段：采集、识别、决策、执行和留痕。端侧负责采集与本地判定，云端负责全局视图和跨设备协同；两端都可以写，非冲突字段自动合并，同字段冲突进入 `conflict_audit` 由管理员裁决。

## 生物识别模态

九种模态共用一套特征模板、质量评估、比对和同步接口，差异在采集方式、特征提取器和适用场景。人脸是默认主链路；其余模态可以按终端硬件单独启用，也可以在同一台设备上组合成多因子策略，例如人脸 + 指纹、人脸 + 声纹。

| 模态 | 特征 / 引擎 | 采集输入 | 典型场景 | 状态 |
|---|---|---|---|---|
| 人脸 `face` | InsightFace 512 维特征，质量自适应 + 多帧聚合 | UVC 摄像头 | 门禁与考勤主链路 | 生产主链路 |
| 声纹 `voiceprint`（仅模板库） | MFCC 统计池化，可接 ECAPA-TDNN 深度嵌入 | 边缘端仅限本机麦克风实采；Web 云端录入可实采或导入 WAV | 声纹数字口令 `voice_challenge` 的特征底座（模板本身**不作认证因子**） | 模板库就绪；认证请用 `voice_challenge` |
| 指纹 `fingerprint` | 方向场增强 + 细节点匹配，支持 500 dpi | **ZKTeco Live 20R**（USB `1b55:0120`）默认驱动；**拔插式采集器架构**（可注册/选用/按驱动设参数，支持多台同时插入与第三方驱动插件）；Windows 走 `libzkfp.dll` ZKFPM_* 便携路径 | 指纹仪通行、人脸 + 指纹多因子 | 已接入 Live 20R 实时采集（录入 + 1:1 核验，树莓派 5 实测）；Windows 端到端待插设备确认 |
| 虹膜 `iris` | Daugman 定位 + Log-Gabor 相位编码，容忍旋转 | 近红外虹膜图像 | 高安全区域 | 软件链路就绪 |
| 掌纹 `palmprint` | Gabor 竞争编码，支持 ±4 像素平移 | 掌纹 / 掌静脉图像 | 非接触掌纹通行 | 软件链路就绪 |
| 静脉 `vein` | Frangi 管状增强 + 多视角纹理 | 近红外指静脉 / 掌静脉 | 指静脉、掌静脉门禁 | 软件链路就绪 |
| 步态 `gait` | GEI + HOG 步态特征 | 步态视频 | 远距离、非配合通行 | 软件链路就绪 |
| 视网膜 `retina` | 血管分割 + 密度 / 方向 / 分叉 / 盒维数 | 眼底图像 | 最高安全等级 | 软件链路就绪 |
| 签名 `signature` | 米字格手写：墨迹静态特征 + 重采样动态轨迹（字形 / 笔序 / 节奏 / 可选压感）+ 按输入通道独立基准库 | 鼠标 / 触摸屏 / 触控板 / 触控笔四通道独立建模（数位板可选）/ 图片扫描 | 登录核验、签字确认、审批留痕与本人风格校对 | 软件链路就绪 |

> “软件链路就绪”表示引擎接口、模板存储、质量评估和同步链路已经可用，合成数据验证只证明软件路径可运行，不代表真实硬件精度。指纹、虹膜、掌纹、静脉、视网膜等模态需要真实采集设备和厂商 SDK，并完成现场标定与验收。

**现场实时录入 / 核验与云端录入边界**（「特征管理」页的「边缘端硬件与实时采集能力」面板按真实探针逐模态展示）：

- **签名通道按输入源隔离**：`mouse`（鼠标）、`touchpad`（触控板）、`touch`（触摸屏 / 手机手指）、`pen`（触控笔 / 数位笔）各自独立建模与比对，不混用基准。手机、平板等粗指针触屏设备在 Web 端默认且优先选择 `touch`（签名板锁定 `touch-action: none`，单指直接画线）；桌面与有鼠标/触控板悬停能力的触屏笔记本默认 `mouse`。Web 端所有签名录入入口（特征管理、特征比对、多因子策略维护、登录页）均按当前设备自动选择默认通道，也可手动勾选通道分开采集。
- **边缘端声纹只准麦克风实采**：边缘现场 PySide6 录入（终端特征录入面板与自助终端多模态页）不弹出文件选择框、不接受 WAV 导入；必须先检测到本机可用麦克风并现场录制约 3 秒语音，无麦时明确提示并禁用提交（麦克风插入后点「重新检测」）。导入已有 WAV 仅在 Web 云端录入通道开放（仍校验 WAV 格式与时长）。Web 云端做声纹挑战策略时，若边缘端当前无麦克风会在保存前弹出提示（策略可先预配置保存，现场核验仍需接麦）。
- **NFC 属持有物因子（非生物特征）**：支持 USB HID 键盘模式读卡器（读卡号）与 PN532 串口读卡器自动轮询读 UID 绑定 / 刷卡核验；配置时只认键盘读卡器或专用串口，CH340 等通用 `/dev/ttyUSB*` 不再被误判为指纹仪，也不与 NFC 串口抢端口。
- **指纹已接入 ZKTeco Live 20R 现场实时采集（拔插式采集器架构）**：`live20r/` 用标准库 `ctypes` 封装 ZKFinger 10.0 SDK（Linux `libzkfpcap+libzkfinger10`；Windows 官方 `libzkfp.dll` 的 ZKFPM_* 便携 DLL 目录），官方无 Python SDK；`biometrics/fingerprint_capture.py` 以子进程（Linux 自带 `LD_LIBRARY_PATH`、隔离原生库崩溃）采集 300×400 8 bit 灰度 RAW，交给 `FingerprintEngine` 提细节点模板并以 `enroll_with_capture` 原子入库。`biometrics/fingerprint_collectors/` 提供驱动注册表：设备带稳定 key（USB 序列号优先），可在 Web 常规设置页、云端设备详情页与终端管理台「参数」页注册（≤16 台）、选用/取消、按驱动 schema 修改参数；配置共享 `edge.ini [Fingerprint]`；选用的采集器离线时严格报错不偷换设备；第三方型号只需在 `plugins/fingerprint_collectors/` 放驱动插件。`probe_fingerprint()` 在 Linux 读 sysfs 识别 `1b55:0120`（Live 20R）/`0124`（Live 10R），Windows 走 PnP；只有「驱动就绪 + 当前生效采集器在线可读写（Linux udev 规则 `90-zkfinger.rules`）」时，能力矩阵才把指纹标为现场实时录入/核验可用并允许写入 `PolicyStore`。终端管理台录入页与多因子核验弹窗均已内置按压采集面板（缩略图 + SDK 质量分）。部署、选型与实测记录见 [硬件选型与配对参考](docs/hardware-selection-and-pairing.md)，架构/接口/驱动开发/安全说明见 [拔插式指纹采集器](docs/fingerprint-collectors.md)。指纹性能支持 `[Biometrics]` 配置项且默认启用优化（`fingerprint_fast_quality=true` 质量+提取共用一次分析、`fingerprint_fast_compare=true` 细节点配对精确 NumPy 向量化、`fingerprint_watch_release_sec=0.5` 主屏监听防抖等待、`fingerprint_task_priority=true` 指纹核验任务高优先级；任一项显式设 false/0 可回退旧行为）；采集器注册参数新增 `match_backend=local|sdk`，选择 `sdk` 后录入指纹时缓存厂商 SDK 模板并在核验时优先用厂商算法（独立隔离工作进程执行、崩溃只影响工作进程并自动回退本机算法；更快；无 SDK 模板的旧指纹自动回退本机算法，Windows 未装官方 SDK 环境同样自动回退）。
- **动态码 2FA（TOTP，仅用于云端 Web 管理后台登录二次验证）**：`biometrics/totp.py` 内置 RFC 6238 标准 TOTP（SHA1 / 6 位 / 30 秒），兼容 Microsoft Authenticator、Google Authenticator；凭据独立存 `bio_totp_credentials` 表并以 Fernet 加密，绑定分「生成二维码 → 输入 6 位码确认」两步，未确认不替换旧凭据；认证带时间步防重放、连续 5 次错码锁定 60 秒。Web 管理端「认证因子配置 → 动态码 2FA」页签可为管理员登录账号（内置 `admin` 或管理员名单账号）扫码/手动密钥绑定与解绑。绑定后，该账号用密码、人脸、声纹数字口令或签名任一第一因子登录时，通过后不直接建立正式会话，而是进入 `/login/2fa` 动态码验证页，输入验证器当前 6 位动态码后才完成登录并记录 2FA 审计；未绑定则保持原登录流程不变。**动态码不再作为门禁通行策略因子、不在边缘端主屏弹出输入，也不用于边缘管理台登录**（终端无键盘且定位不合）。绑定/解绑仍通过 `totp` 同步实体在云端与边缘节点间同步凭据（边缘不启用登录 2FA）。依赖新增 `qrcode>=7.4`。使用与安全说明见 [动态码 2FA（TOTP / Microsoft Authenticator）接入说明](docs/totp-2fa.md)。
- **其余未接现场采集驱动的厂商模组禁入门禁策略**：掌纹、静脉、虹膜、视网膜、步态目前支持模板库管理与文件联调，但尚未接入现场实时取像驱动与门禁弹窗采集控件，统一标记为「文件联调·非实时采集」，`hardware_ok` 按真实硬件探针如实返回，`PolicyStore` 与 Web API 均拒绝将它们保存进门禁策略，防止配入「全部因子通过」后现场无控件可刷而锁死门禁。

`biometrics/hardware.py` 的 `edge_hardware_capability_bundle()` 与 `probe_all()` 默认提供非侵入式边缘硬件盘点（`/api/hardware/status` 等轮询接口亦走非侵入探测）：只枚举摄像头采集节点与 Linux sysfs 输入设备能力位（区分真触屏 `INPUT_PROP_DIRECT`、触控板 `INPUT_PROP_POINTER`、鼠标、笔），**默认绝不打开 `VideoCapture`** 以免抢占或干扰现场正在运行的人脸识别画面；Linux 视频节点会自动剔除 `pispbe-*`、`rpi-hevc-dec`、`rp1-cfe-fe_*`、`embedded` 等非摄像头 ISP/编解码节点并合并 `rp1-cfe-csi2` 多通道；声纹探测用 `sounddevice` 查询输入设备，扬声器测试用设备原生采样率播放双音提示（兼容 44100Hz 单声道回退与 `winsound` 备用，不向 `sounddevice.play` 传 `channels=` 关键字）。

## 系统架构

<img src="docs/architecture-diagram.svg" alt="Caos BioGuard 系统架构" width="100%" />

系统按四层组织，所有端最终调用同一个生物识别服务层，避免在 Kiosk、Web 和移动端重复实现质量门控与比对逻辑。

| 层 | 主要组件 | 职责 |
|---|---|---|
| 端侧 | PySide6 Terminal、ONNX Runtime、SQLite、本地 outbox | 采集、质量评估、活体、识别、门锁控制、离线考勤 |
| 服务 | Flask + Waitress、SQLite / MySQL、同步接收端 | 模板与记录、设备审批、名单、权限、云边同步、移动端 API |
| 多端 | Web 后台、PWA、微信小程序、APK、Agent（MCP） | 查询、录入、远程管理、自动化编排 |
| 硬件 | 串口继电器、Wiegand26、门磁、出门按钮、报警器 | 开门动作、门状态回读、异常告警 |

一次人脸通行的典型数据流：

1. 端侧摄像头取流，检测人脸并做质量评估；质量不足时提示重新对准，不进入比对。
2. 活体检测与特征提取在本地完成，生成 512 维特征。
3. 生物识别服务在本地模板库中做 1:N 比对，按阈值和融合策略给出通过/拒绝。
4. 通过后写入本地业务记录和 `sync_outbox`，同一事务提交，避免“开了门但没记录”。
5. 端侧调用硬件抽象层开门；网络可用时，后台线程按顺序把事件推送到云端。
6. 云端验签、按幂等键去重并入库；冲突字段进入审计表，不覆盖现场数据。

云边同步的关键机制：

- **Outbox**：业务写入与事件入队在同一个 SQLite 事务中完成，断网只累积，不阻塞 UI。
- **完整性**：请求携带 `X-Caos-Device`、`X-Caos-Timestamp` 和 HMAC-SHA256 签名，时间戳允许 ±300 秒偏移。
- **幂等**：每条事件有 `idempotency_key`，云端唯一索引去重，超时重试不会产生重复考勤。
- **退避与死信**：指数退避叠加抖动，超过最大重试次数标记为 `dead`，保留在 outbox 供人工重放。
- **模板边界**：事件 payload 不含原始生物特征模板；模板同步走独立的 Fernet + 设备公钥加密通道。

## 部署形态

部署由本机启用的服务决定，配置项集中在 `[Deployment]`：

```ini
[Deployment]
services = cloud,edge
```

| 形态 | `services` | 运行内容 | 适用场景 |
|---|---|---|---|
| 仅云端 | `cloud` | Flask + Waitress、全局库、同步接收、移动端 API，无终端 UI | 机房服务器、云主机，多台边缘汇入 |
| 仅边缘 | `edge` | PySide6 终端 + 本地后台 + 本地 SQLite | 单点门禁、临时工地、无外网场景 |
| 同机兼任 | `cloud,edge` | 上述两者同机，云端调用走回环 | 单机一体机、PoC、小型点位 |
| 混合部署 | 主机器 `cloud,edge`，其余 `edge` | 一个云端 + 多台边缘，各自本地自治 | 园区、多入口、跨楼栋 |

全局云端始终只有一个，可以接多台边缘；不要在多台机器上同时写 `services=cloud`。边缘即使配置了远程云端，断网时仍按本地库运行，事件进入 outbox，恢复后补传。

常用端口：

| 端口 | 用途 |
|---|---|
| `6100` | Web 管理后台、`/api/health`、同步接收端和移动端 API |
| `6101` | 边缘容器内的本地后台（仅容器化边缘） |
| `3306` | MySQL，默认只在 Compose 内部网络暴露，不发布到宿主机 |

启动前建议先校验配置：

```bash
python deployment.py
```

输出会给出 `services`、`cloud_enabled`、`sync_endpoint` 和当前能力集合；运行态可以用 `GET /api/health` 交叉确认。

### 局域网 HTTPS

人脸和声纹登录依赖 `getUserMedia`，浏览器只在安全上下文（HTTPS 或 `localhost`）里开放。用明文 `http://<ip>:6100` 从别的机器打开时，登录页会把这两种方式标成「需 HTTPS」。现场没有 root 装 nginx 时，可以直接用自带的纯标准库代理：

```bash
mkdir -p dd/tls
openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
  -keyout dd/tls/key.pem -out dd/tls/cert.pem \
  -subj "/CN=caos-bioguard" -addext "subjectAltName=IP:192.168.0.20,DNS:caos.local"
python deploy/https_proxy.py &     # https://<ip>:8443 → 127.0.0.1:6100
```

之后改用 `https://<ip>:8443` 访问，自签证书让浏览器点一次「继续访问」即可，仍是安全上下文。`dd/tls/` 下同时存在 `cert.pem` 和 `key.pem` 时，`python autostart.py enable` 会把代理一并写进桌面自启，开机后 HTTPS 自动就绪；签名登录不受 HTTPS 安全上下文限制，也不强制要求触摸屏或数位板，任何能跑现代浏览器的终端用鼠标或触摸都能直接书写。

三条入口并存，互不干扰，出问题可以随时退回上一条：

| 入口 | 谁在监听 | 需要权限 | 摄像头 / 麦克风 | 适用 |
|---|---|---|---|---|
| `http://<ip>:6100` | `web_admin.app`（Waitress） | 无 | 否（非安全上下文） | 本机排障、内网临时访问 |
| `https://<ip>:8443` | `deploy/https_proxy.py`（桌面自启） | 无 | 是 | 默认推荐 |
| `https://<ip>:443` | 同一个代理，systemd 服务 | root 安装一次 | 是 | 想去掉端口号时 |

443 用 systemd 的 `CAP_NET_BIND_SERVICE` 让普通用户也能绑特权端口，不用把代理跑成 root：

```bash
sudo .venv/bin/python deploy/https_service.py install     # 装好并立即启动
sudo .venv/bin/python deploy/https_service.py status
sudo .venv/bin/python deploy/https_service.py uninstall
```

装好后如果不想每次重启都输密码，可以只给这一个服务开免密。**不要写 `systemctl *`**，那等于把 root 直接交出去（`systemctl` 能启动任意单元、也能调起编辑器）：

```bash
cat >/tmp/caos.sudo <<'EOF'
hakan ALL=(root) NOPASSWD: /usr/bin/systemctl start caos-https.service, \
    /usr/bin/systemctl stop caos-https.service, \
    /usr/bin/systemctl restart caos-https.service, \
    /usr/bin/systemctl is-active caos-https.service, \
    /usr/bin/systemctl is-enabled caos-https.service
EOF
visudo -c -f /tmp/caos.sudo && sudo install -m 0440 -o root -g root /tmp/caos.sudo /etc/sudoers.d/caos
```

先校验再落地：`/etc/sudoers.d/` 里写坏语法会连 sudo 一起锁死，所以用 `visudo -c -f` 验过再 `install` 进去。安装 unit 本身仍然要一次密码——`https_service.py` 放在用户目录里，把它放进免密名单等于"改脚本即提权"，所以刻意不加。

明文 HTTP 的启动代码在 `web_admin/app.py` 末尾，文件里用 `[A]` / `[B]` 两段注释标出了「明文直连」和「代理终止 TLS」的关系；想只保留 HTTPS，把 `_run_waitress` 的绑定地址从 `0.0.0.0` 改成 `127.0.0.1` 即可，不需要删代码。

自签证书在客户端点一次「继续访问」后浏览器会记住；想彻底消掉警告，把 `dd/tls/cert.pem` 导入系统的「受信任的根证书颁发机构」即可（该证书带 `CA:TRUE`，可直接作为根证书使用）。换了 IP 记得重签，`subjectAltName` 里必须包含实际访问的 IP 或域名。

自签名、自建 CA、公网 CA 的选型，证书的导入与撤销，换 IP 后重签，以及排障速查，见[HTTPS 与证书配置指南](docs/https-and-certificates.md)。

## 快速开始（推荐源码部署）

> **部署路径原则**：本项目**唯一推荐源码部署**。Docker / Compose 因长期未同步更新、当前环境无法验证有效性，**不作为部署方式推荐**（相关文件仅保留作历史参考，详见[文末 Docker 状态说明](#docker--compose未验证--不推荐)）。
> 新手图文步骤见[从零部署与使用指南（小白文档）](docs/小白部署与使用指南.md)；让 AI Agent 帮你部署时，直接让它读取[Agent 部署与运维手册](docs/agent-deployment.md)。

### 0. 准备工具与硬件

- **Git 与 Git LFS（必须）**：模型约 **333MB**，存于 Git LFS。请先安装 [Git](https://git-scm.com/) 与 [Git LFS](https://git-lfs.com/)（Debian/Ubuntu/树莓派：`sudo apt install -y git git-lfs`；Windows 可 `winget install Git.Git` 与 `winget install GitHub.GitLFS`）。不装 LFS 会拿到百余字节的文本指针，人脸无法运行。
- Python 3.10+（推荐 3.11–3.13，64 位）；Windows 10/11、Linux x86_64，或 ARM64 单板机（如树莓派 5）。
- 边缘：至少 4 核 4GB，人脸识别 + 终端界面 + 本地后台建议 8GB；需 UVC 摄像头或树莓派 CSI 摄像头（生产端界面）。纯云端：2 核 4GB 起步，多边缘/多用户建议 4 核 8GB。
- 边缘端声纹认证需要 USB/外接麦克风；扬声器用于播放数字口令提示（未接扬声器时可看屏幕提示朗读，录入/核验仍需物理麦克风实采）。

### 1. 获取代码（注意 Gitee 的 LFS 坑）

**方式 A：从 GitHub 克隆（首选，LFS 可直接拉模型）**

```bash
git lfs install
git clone https://github.com/mxwz/CaosBioGuard.git
cd CaosBioGuard
git lfs pull
```

**方式 B：从 Gitee 镜像拉源码（国内 GitHub 不通时）——模型必须另拉**

实测 Gitee 免费仓库**不支持 LFS 下载**，只 `git clone` 会拿到 6 个 131 字节指针。按下面步骤补齐模型：

```bash
# 1) 拉源码时先跳过 LFS 下载（代码几秒就能拉完）
git lfs install
GIT_LFS_SKIP_SMUDGE=1 git clone https://gitee.com/hundunait/CaosBioGuard.git CaosBioGuard
# PowerShell 等价：先 $env:GIT_LFS_SKIP_SMUDGE="1"; git clone ...，完成后 Remove-Item Env:GIT_LFS_SKIP_SMUDGE
cd CaosBioGuard

# 2) 补齐模型（二选一）：
#    方案 A —— 有 GitHub 网络或代理时，从 GitHub 拉取全部 LFS 对象（约 333MB）：
git lfs pull https://github.com/mxwz/CaosBioGuard.git main

#    方案 B —— 国内直连 GitHub LFS 很慢/超时时（最常见、最稳）：
#    直接从一台已部署好模型的机器拷贝整个 models/ 目录到本仓库根目录覆盖，例如：
#    scp -r hakan@<已部署设备IP>:/home/hakan/venvs/models ./models
#    或在 Windows 上用 U 盘 / WinSCP 复制 models/ 目录。
```

模型验收（必做）：确认 `models/insightface/buffalo_l/` 下 5 个 `.onnx` 加起来约 333MB、单个文件最小也超过 1MB（后面 `install.py` 会自动检测并把 131 字节指针判为失败）。也可以先看一眼文件内容：若开头是 `version https://git-lfs`，说明还是指针。

### 2. 安装依赖与自检

Windows PowerShell（纯云端服务器或 Windows 边缘）：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python deploy\install.py --install-deps
python deploy\install.py        # 自检：生成 edge.ini/cloud.ini，检查依赖与模型（识别 LFS 指针）
```

Linux 桌面 / Ubuntu 服务器（含 edge 角色）：

```bash
# 推荐用一键脚本：自动处理 apt 系统库（含 libgl1 等 OpenCV/Qt 运行库）
bash deploy/install.sh --deps
# 纯云端无桌面服务器（services=cloud，不需要 PySide6，仅装 Web 依赖更快更稳）：
# sudo apt-get update && sudo apt-get install -y python3-venv libgl1 libglib2.0-0
# python3 -m venv .venv && .venv/bin/pip install -U pip
# .venv/bin/pip install -r requirements/requirements-web.txt
```

树莓派（Raspberry Pi OS 64 位，aarch64 没有 PySide6 pip 轮子，必须带 `--deps` 让脚本用 `--system-site-packages` 建 venv 并装系统 Qt）：

```bash
# 如果 CSI 摄像头模组未被系统预装 picamera2，可先：sudo apt install -y python3-picamera2
git clone https://github.com/mxwz/CaosBioGuard.git ~/venvs   # 或按上面方式 B 从 Gitee 拉并补 models/
cd ~/venvs
bash deploy/install.sh --deps
# 或直接跑官方一键脚本（内含 install.sh 与 edge.ini 的 [UI]/[Camera] 默认补齐）：
# bash deploy/pi/run_all.sh  # 部署后直接启动；首次配置见 deploy/pi/README.md
```

自检脚本 `deploy/install.py` 的行为说明（与代码一致）：

- 生成/补齐 `edge.ini` 与 `cloud.ini`（**不创建也不读旧 `config.ini`**）；
- 检查依赖与模型：`services=cloud` 纯云端不强求 `PySide6`；发现 `.onnx` 是 LFS 指针会明确打印 `[!!]` 并返回非零退出码（**不会假绿灯**）；
- 不加 `--autostart` 时只查看自启状态、不改自启；需要开机自启时执行 `python autostart.py enable`（或 `bash deploy/install.sh --autostart`）。

### 3. 选择角色并配置

编辑本机 ini（**只改 `edge.ini` 和/或 `cloud.ini`，不要改已废弃的 `config.ini`**）：

- `cloud.ini`：云端角色 `[Deployment] services`、`[WebAdmin]` 端口、`[MySQL]`（不配 MySQL 密码则默认本地 SQLite，单机/小规模开箱即用）、`[S3]`。
- `edge.ini`：边缘角色 `services`、`[UI] app = terminal`（生产默认）、`[Camera]`、`[Sync]` 同步目标与设备号。
- 注意：`node_config_path()`（供 `deployment.py` / `launch.py` / `start.py` 读取本机角色）在 `edge.ini` 存在时优先读 `edge.ini`，否则读 `cloud.ini`。同机两份 ini 的 `[Deployment] services` 和 `[Security] encryptionkey` 要一致；同机 `ensure_runtime_configs` 会自动对齐 `encryptionkey` 与空缺 token（**不会覆盖非空 token**）。**特别注意**：首次运行 `install.py`/`start.py` 会同时生成 `edge.ini` 和 `cloud.ini` 且默认 `services` 都是 `cloud,edge`——所以**纯云端机器**把 `cloud.ini` 改成 `services = cloud` 后，**必须把自动生成的 `edge.ini` 备份移走（或删除）**，否则启动器仍按 `cloud,edge` 拉起终端 UI。边缘改设备号时把 `edge.ini` 中 **`[Kiosk] device_id` 和 `[Sync] device_id` 改成同一个新值**（Qt 读 `Kiosk`，同步读 `Sync`）。
- **跨机部署**：云和边的 `Sync.secret` 必须完全相同、`device_id` 每台边缘全网唯一；**跨机 `encryptionkey` 可以各自独立**（人脸同步传输的是本地解密后 base64 的特征向量，接收方用自己的密钥重新加密入库）。

四种典型角色的配置速查：

| 场景 | `[Deployment] services` | 关键配置 | 推荐启动方式 |
|---|---|---|---|
| 纯云端服务器（无摄像头） | `cloud` | `Cloud.enabled = false`（若本机即全局唯一云）；Web 端口默认 `6100` | `python deploy/start.py` 或 `python deploy/launch.py --ui web` |
| 同机云边一体（单机/树莓派默认） | `cloud,edge` | 本机自带云权威与边缘终端；`[Sync]` 默认同机回环地址 | `python deploy/start.py`（树莓派亦可 `bash deploy/pi/run_all.sh`） |
| 纯边缘独立离线机（不接云） | `edge` | `[Cloud] enabled = false`（不填 `Sync.endpoint`） | `python deploy/start.py` 或 `python deploy/launch.py` |
| 纯边缘接远程云（车间/门岗机） | `edge` | `[Cloud] enabled = true`；`[Sync] endpoint = https://<云地址>/api/sync/events`、`secret` 与云端一致、`device_id` 唯一；`Sync.secret` 与 `encryptionkey` 若曾手改同步检查 | `python deploy/start.py` |

> **交叉拓扑红线**：全网只允许**一个全局云权威**（`services` 含 `cloud`）。不支持「A 云连 B 边、同时 B 又当云去连 A 边」这种交叉双主互联，会导致人员/模板/设备身份循环污染。

保存角色配置后先做预检再启动：

```bash
python deploy/start.py --check   # 校验角色、同步配置、公网 HTTPS 与密钥规则（退出码 0=通过，2=阻断错误）
python deployment.py             # 打印本机角色 JSON（退出码 0=ok，1=有阻断 error）
# 注意：上面两个预检只校验配置一致性，不检查端口是否被其它进程占用；查端口占用用：
# Linux: ss -lntp | grep 6100     Windows: netstat -ano | findstr :6100
```

启动与停止：

```bash
# 推荐统一入口：自动先预检，按 services 拉起后台与终端 UI（Windows 用 python deploy\start.py）
python deploy/start.py
# 树莓派桌面脚本方式：
bash deploy/pi/run_all.sh     # 启动（复用已有实例）
bash deploy/pi/stop_all.sh    # 停止
```

开机自启（官方脚本，免 sudo，按桌面环境自动选 labwc / XDG / Windows 启动文件夹 / `systemctl --user`）：

```bash
python autostart.py enable     # 开启自启（输出 JSON）
python autostart.py status     # 查看自启状态
python autostart.py disable    # 关闭自启
```

### 4. 首次登录与设备接入审批

首次启动时，如果 `[WebAdmin]` 的 `Token` / `Salt` 为空，系统会生成一个 24 位随机管理员密码并打印到日志（`logs/web_admin.log` 或启动控制台）：

```text
WEB ADMIN INITIAL PASSWORD: <24位随机密码>
```

配置里只存哈希，明文只出现这一次；请立即保存密码并登录后台修改，同时替换默认 `Token`、HMAC `Sync.secret` 和终端管理员 PIN。公网或跨公网访问必须启用 HTTPS（局域网 HTTPS 配置见下文「局域网 HTTPS」）。

边缘设备首次接入云端：在 Web 后台「设备管理」（`/device_management`）页找到待审批边缘设备并审批通过。审批后边缘设备用自身 `dd/identity/edge_key.pem` 私钥对命令拉取/回执做 Ed25519 签名；未审批或不匹配的设备拉不到指令队列。

### 5. 验证

```bash
curl http://127.0.0.1:6100/api/health
python deployment.py
```

`/api/health` 免登录，返回运行中进程的 `version`、`services`、`cloud_id`；`deployment.py` 只读配置文件。两者 `services` 一致才说明机器真的跑成了目标角色。更多验收项见 [Agent 部署手册](docs/agent-deployment.md) 第 9 节。

### Docker / Compose（未验证 · 不推荐）

仓库保留了 `docker-compose.yml`、`deploy/Dockerfile.web`、`deploy/Dockerfile.edge`、`deploy/docker_entrypoint.py` 与 `docs/docker-cicd.md` 等文件，但**本项目推荐且仅推荐源码部署**：

- Docker 配置长期未同步更新，当前也没有环境验证其有效性；例如容器入口与 Compose 仍按单 ini / `CAOS_SERVICES` 等旧约定工作，未与当前 `edge.ini` + `cloud.ini` + `launch.py`（`CAOS_NODE_SERVICES`）机制对齐，`Dockerfile.edge` 默认起的还是旧演示 `kiosk` UI。
- CI 已收紧（v0.10.40-dev 起）：`.github/workflows/ci.yml` 只跑单元测试与编译检查，**不再构建或推送** `caos-web:latest`（已去除 `packages: write` 权限）；`Deploy Cloud` 工作流也已移出 `.github/workflows/` 彻底禁用。Docker 未验证，请勿用于生产，部署一律走源码部署。
- 边缘真机需要摄像头、串口电锁和桌面会话，应直接用源码部署（树莓派用 `deploy/install.sh` + `deploy/pi/run_all.sh`）。

详细风险说明见 [Docker 与 CI 状态说明](docs/docker-cicd.md)。

## 配置说明

| 文件 | 用途 |
|---|---|
| `cloud.ini` | 云端角色：MySQL / S3、WebAdmin、同步接收、开放端口 |
| `edge.ini` | 边缘角色：设备 ID、摄像头、硬件、本地库、同步 endpoint |

两个文件都由首次启动生成，已加入 `.gitignore`，不应提交真实密钥。常用配置节：

| 配置节 | 主要用途 |
|---|---|
| `[Deployment]` | `services=cloud/edge/cloud,edge`、`cloud_id`、网络范围 |
| `[Cloud]` | 是否连接远程云端，以及 MySQL / S3 的启用状态 |
| `[Sync]` | `endpoint`、`secret`、`device_id`、批量大小与重试参数 |
| `[Hardware]` | `simulator` / `serial` 模式、继电器指令、Wiegand26、开门时长 |
| `[WebAdmin]` | 监听地址与端口、API token、CORS 白名单 |
| `[Security]` | 模板加密 Fernet key、Flask secret |
| `[MySQL]` / `[S3]` | 云端主库与对象存储 |
| `[Kiosk]` / `[Terminal]` | 摄像头、阈值、活体模式、终端管理员 PIN |
| `[Biometrics]` | 签名校准策略与阈值（可选，见下） |

`[Biometrics]` 签名相关可选配置（均有默认值，缺省不写也能用）：

| 键 | 默认值 | 含义 |
|---|---|---|
| `signature_policy` | `smart` | `smart` 智能校准或 `strict` 严格三次；录入页与特征录入页也可临时切换 |
| `signature_min_samples` | 智能 `1` / 严格 `3` | 每通道最少校准份数（1~3）；智能模式下第 1 份高质量即允许先完成，第 2 份一致性达标可免第 3 份 |
| `signature_stable_score` | `0.68` | 两次书写一致性达标线（`min_pairwise`），达到则不再建议补第 3 份 |
| `signature_single_quality` | `0.68` | 允许单次先完成的最低质量分；只有 1 份基准时明确提示「尚未测量跨次书写波动」 |
| `signature_threshold` | `0.60` | 签名登录与比对的默认通过阈值 |

签名校准遵循**按输入通道独立建模**：`mouse`（鼠标）、`touchpad`（触控板）、`touch`（触摸屏）、`pen`（触控笔/手写笔）四个通道各自采集、各自评估两两一致性，每通道最多 3 份基准样本，绝不把不同输入方式的样本混进同一基准（注：浏览器 Pointer Events 会把笔记本触控板硬件也上报为 `pointerType='mouse'`，软件无法硬件区分外接鼠标与触控板，因此在签名框上方和录入向导中提供「鼠标 / 触控板 / 触摸屏 / 触控笔」通道切换器，由使用者按实际使用的输入方式选择；选择触控板通道后归档为 `touchpad`、拦截手指与触控笔，但若同时混用外接鼠标也无法物理区分，请勿混用）。设备具备哪些输入方式就在「特征管理 → 添加特征 → 签名 → 在线录入」向导中勾选哪些方式分别校准，也可以同时勾选鼠标+触控板各自录满后一次提交；若只勾选部分方式提交，会按所选模态整体覆盖旧签名基准（不影响人脸等其他模态）。校准门禁与辅助机制：统一绿灯线为组内平均两两相似度 `≥0.68` 且最低 `≥0.58`；智能策略下 2 次配对一致（`≥0.68`）可免第 3 次；低于绿灯线但满足琥珀警戒线（均值 `≥0.60`、最低 `≥0.54`）进入 **amber 警告档**（黄字明确提示一致性偏低及接近登录阈值风险，允许知情提交但绝不显示绿色「校准完成」）；均值或最低分跌破警戒线则禁止提交。3 次样本时自动做 **medoid 校准参照**（以最像其他样本的代表样本而非最差样本给出改进提示）与**离群样本识别**（标出与其余样本偏差大的第几次并高亮建议删除，2 次对称不冤枉特定一次）。签名比对采用**停顿与笔内节奏解耦**（墙钟总跨度与抬笔停顿大幅降权，突出净落笔时长、笔内均速、倾角、落笔高差）与**逐笔速度剖面单调 DP 对齐**（`sspeed`），鼠标/触控板点「清除/上一笔」或思考停顿数十秒不再拉垮字形比对；触屏接触半径 `r` 仅当两端触屏样本的半径确实有效变化时以 8% 小权重辅助比对（固定占位半径自动忽略）。核验与登录优先路由到探针对应输入通道的基准组（`Top-2` 聚合 `0.65*top1 + 0.35*top2`），未录入当前输入方式时才跨通道参考比对且**绝不放宽个人阈值**；个人化自适应阈值按基准组内自一致性分段微调（高自一致收紧防冒签，偏低且 `pairwise_min ≥0.56` 才最多下探 0.035，硬区间 `[0.56, 0.70]`），并在 `details` 中记录 `base_threshold` / `personal_threshold` 供审计。签名核验性能针对边缘 ARM CPU 做过等价优化：轨迹 DTW 代价矩阵一次性向量化计算、DP 递推在原生浮点列表执行（判定数学不变、消除内层 numpy 标量开销），且签名 1:N 检索全程只查库解密一次模板（命中后直接复用同批模板做风格反馈与个人阈值），显著降低树莓派上的核验延迟与 CPU 峰值占用。登录后进入「特征管理」（`/features`，原「生物特征 / 人脸库」已合并至此），点击工具栏「签名风格校对」即可打开试签叠影弹窗：选择已录入签名的主体试签后，叠加本人参考笔迹（淡灰虚线）查看总分与字形、笔序、节奏分项一致性和改进建议；点「保留叠影重写」可只清空本次墨迹、保留参考虚线描红复练后再次校对——这是签名一致性参考，不是 OCR 认字或书法美观打分，也不等同于司法笔迹鉴定；书写过程中的活体检查属于动态启发式合理性判断（时长、停顿、速度变化、路径非机械直线等），不能替代硬件级防伪。

源码部署同样支持用环境变量覆盖敏感密钥：`CAOS_ENCRYPTION_KEY`（模板加密密钥）、`CAOS_SYNC_TOKEN` / `CAOS_HMAC_SECRET`（同步令牌/HMAC 密钥）、`CAOS_FLASK_SECRET_KEY`（Flask 会话签名）和 `CAOS_NODE_SERVICES`（启动器注入的本机角色覆盖）。容器专用的 `.env.example` 与 `deploy/config.docker.ini.example` 仅作 Docker 历史参考（未验证/不推荐）。

## 项目结构

```text
CaosBioGuard/
├─ sideUI/
│  ├─ terminal/          # 生产端侧 UI（PySide6）
│  └─ kiosk/             # 演示 / 联调 UI
├─ web_admin/            # Flask 管理后台、Biometrics / Mobile / Agent API、AI 助手与模型服务页面
├─ agent_tools/
│  ├─ assistant/         # AI 助手：会话与上下文、模型提供商、Dify、停止/续写
│  ├─ agency/            # Agent 中心：主 Agent 编排、子 Agent 执行、巡检日报
│  ├─ stats/             # Token 用量与工具调用统计
│  └─ mcp.py             # MCP 适配与 Agent 工具层
├─ biometrics/
│  ├─ engines/           # 9 种模态的识别引擎
│  ├─ adapters/          # 厂商 SDK 适配层
│  ├─ plugins/           # 引擎插件加载与清单
│  ├─ service.py         # 注册、验证、多因子认证
│  ├─ fusion.py          # 分数融合（weighted / any / all）
│  ├─ liveness.py        # 活体检测
│  ├─ store.py           # 加密模板存储
│  └─ sync.py            # Outbox、HMAC、重试与死信
├─ hardware/             # 继电器、Wiegand26、门磁、出门按钮、报警器
├─ x2000/                # X2000 人脸 / 掌静脉模组串口协议
├─ mobile/               # PWA、小程序、Capacitor Android
├─ deploy/               # install / start / launch、Dockerfile、systemd
├─ models/               # InsightFace / YuNet ONNX 模型
├─ requirements/         # edge / web / build / vendor 分角色依赖
├─ docs/                 # 架构、部署、同步、API、硬件文档
├─ tests/                # pytest 测试
├─ cloud.ini / edge.ini  # 本机配置（首次启动生成，gitignore）
└─ dd/ logs/             # 运行时数据与日志（每台机器独立）
```

代码不按角色分叉：所有机器拉取同一份仓库，靠 `services` 决定启动哪些进程。`dd/`、`logs/`、`cloud.ini`、`edge.ini` 属于机器本地状态，不要用网络盘共享。

## 硬件与终端

`hardware/` 提供统一的硬件抽象：仿真继电器、串口 / USB 继电器、Wiegand26 编码、门磁、出门按钮和报警器。没有真实门锁时，可以把 `[Hardware] mode` 设为 `simulator` 做端到端联调；识别通过后会触发开门命令并记录事件，但不会产生真实电气动作。

端侧终端基于 PySide6，支持：

- 横屏大屏、竖屏、7 寸屏和紧凑布局，按屏幕尺寸自动切换信息密度。
- 待机、识别、通行结果、考勤签到 / 签退、管理页和授权弹窗。
- 本地 SQLite、本地模板、离线考勤和同步状态指示。
- 可选 X2000 人脸 / 掌静脉模组，通过 UART 接入；摄像头、继电器和门磁仍由本机管理。
- 边缘现场多模态特征录入在录入前先做硬件检查并显示当前模态硬件状态（可一键重新检测）；声纹无麦克风时禁止提交，支持麦克风实采即时加入样本队列；指纹在接有 **ZKTeco Live 20R**（USB `1b55:0120`）时可现场按压采集（300×400 灰度，含缩略图预览与 SDK 质量分），无采集器时禁用提交并提示原因；多因子核验弹窗支持现场按压指纹 1:1 核验。
- 内置 NFC 认证（非生物特征）：支持 USB 键盘读卡器与 PN532 串口自动读卡，卡片绑定 / 解绑 / 挂失与防重放挑战核验。

接线、串口参数、Wiegand26 时序和现场安装要求见[硬件端设计说明](docs/hardware-design.md)、[硬件选型与配对参考](docs/hardware-selection-and-pairing.md)与[终端部署](docs/terminal-deployment.md)。

## 接口与集成

| 接口 | 路径 | 说明 |
|---|---|---|
| 健康检查 | `GET /api/health` | 运行服务、版本、`services`，无需登录 |
| 多生物特征 | `/api/biometrics/*` | 模态规格、主体、质量评估、注册、1:N 验证 |
| 云边同步 | `POST /api/sync/events` | HMAC 验签、幂等入库；`GET /api/sync/stats` 查看统计（需登录 session） |
| 移动端 | `/api/mobile/*` | PWA、小程序和 APK 的人员、记录、采集接口 |
| Agent MCP | `POST /api/agent/mcp` | Stateless JSON，支持 Claude Desktop、Cursor、Dify 等 MCP 客户端 |
| AI 助手 | `/api/assistant/*` | 会话与上下文管理、模型配置、对话、停止 / 续写与文件上传 |
| Agent 中心 | `/api/agents/*` | Agent 名册、运行参数、派单、异步运行记录与停止 |
| 运行统计 | `/api/stats/*` | Token 用量、工具调用汇总与单次调用事件明细 |
| 设备与摄像头 | `/api/device_*`、`/api/edge/*` | 设备详情、远程设置、边缘摄像头预览与参数下发 |
| 边缘硬件能力 | `GET /api/hardware/edge-capabilities`、`POST /api/hardware/test/speaker` | 边缘后端本机硬件（摄像头、麦克风、扬声器、触摸屏/鼠标/触控板、NFC 等）与 10 模态实时采集能力矩阵、扬声器试音（需管理员登录） |

多生物特征 API 使用管理员 session，或请求头 `Authorization: Bearer <[WebAdmin] token>`；也接受 `X-Auth-Token`。人脸模态继续使用 `/faces` 与 `/api/face_compare`，避免和通用 `/api/biometrics/enroll|verify` 双写。完整请求格式见[多模态 API](docs/biometrics-api.md)。

移动端包含 PWA、微信小程序和 Capacitor Android 工程；小程序真机上线需要 AppID、HTTPS 域名和合法服务器域名。Agent 工具层同时提供 JSON Schema 工具清单和 MCP 适配，插件可以注册通知渠道、人脸存储后端和 Agent 工具。

## 安全与合规

生物特征属于敏感个人信息，系统按“默认加密、最小暴露、可审计”设计：

- **模板加密**：`biometrics/store.py` 强制加密写入，未配置 Fernet key 时拒绝明文落盘；采集样本同样加密，并保留“当前 + 上一版”两个版本。
- **传输完整性**：云边同步使用 HMAC-SHA256 签名、时间戳窗口和幂等键；生产环境应全链路 HTTPS，内网也不建议关闭签名。
- **身份与权限**：后台支持管理员密码登录和多模态生物识别登录（人脸 / 声纹数字口令（`voice_challenge`）/ 签名，需先录入且角色 `login_modalities` 启用并覆盖对应设备范围；签名支持鼠标/触摸/触控笔直接书写，默认阈值为 `[Biometrics] signature_threshold`），内置 `admin` 与角色管理员均可用「账号 + 密码」登录。终端有管理员 PIN；首次管理员密码随机生成，数据库中只存 PBKDF2 哈希。人脸和声纹入口会按本机硬件、安全上下文与注册状态自动禁用并标注原因（未注册 / 硬件不支持 / 需 HTTPS）；签名入口只要浏览器支持 Canvas 即可用。
- **特征精细管理、批量勾选与密码生命周期（v0.10.46-dev）**：「特征管理」页支持按人勾选与批量删除模态/签名通道、批量整人删除、批量改分组/名单类型/设备范围、批量导出 zip；详情弹窗可按来源设备精确删除特征、按 `mouse/touchpad/touch/pen/default`（含默认兜底通道）独立删除签名、把指定样本版本回滚并立即写回比对模板库或删除指定版本（仅剩 1 版禁删返回 409）、绑定/解绑/改 NFC 范围、设置/清空密码与维护 `login_modalities`。所有删除与批量操作**局部重绘**，保留筛选、搜索、滚动位置与有效勾选，不整页刷新。**铁律**：① 管理员删除模态后必须至少保留一种可核验登录方式（剩余可用生物登录钥匙或已设管理员密码），否则返回 **409**；删模态同步收敛 `login_modalities` 并写云边同步项；签名删除非法通道参数返回 400 不误删整个签名；本人可删本人单项特征/NFC，但**禁止整人删自己和内置超管**。② **在职保存登录钥匙、改分组/范围、重复保存角色授权绝不清除密码、不递增会话代次**；**撤去管理员、拉黑转非管理员、新授予管理员才物理删除密码哈希并精确推进会话代次**，重新授予绝不恢复旧密码。③ **NFC 一人一卡且必须绑定到人**：原地重录同一张卡卡槽不变（`replaced_count=0`）不误注销；绑定新卡号原子注销本人其余旧卡（换卡≠原地重录）；加密卡禁止原地降级为纯卡号校验；甲名下未解绑的卡不能抢绑给乙（409 `card_owner_conflict`）；NFC 支持全局或指定多台设备使用并云边同步，只能作辅助因子、**绝不作后台登录钥匙**。④ **导出包不含 NFC 模板与卡密钥、不含密码哈希**；导入拒绝旧版 v1 声纹；在职管理员覆盖导入保留其现有角色与密码不动。⑤ **云边同步可靠性**：边缘写代理上云、云端离线 503 且本地零写入；LWW 单调 `origin_seq` 持久化并钳制超未来时钟；密码/角色同步按精确 `epoch` 幂等对齐不连跳；单条确定性坏数据隔离 `bio_sync_deadletter` 死信不阻塞游标，瞬态数据库异常整批回滚 503、不推游标、下轮原游标重试。⑥ **网络切换无感**：硬件指纹 v2 不受 WiFi 开关/有线切换/主机名变化影响；已审批设备在私钥 v2 签名与主板校验通过时自动迁移指纹并保留旧别名，切网丢连接自动丢弃旧连接池重签重试。详细对照表见 [特征、密码、NFC 与同步边界规则](docs/feature-admin-and-nfc-boundaries.md)。
- **浅待机 CPU 二次减负与唤醒安全（v0.10.47-dev）**：浅待机屏保覆盖时除跳过底层画面重绘外，暂停 tracker 空转投递，并将推理切换为**仅 SCRFD 人脸框存在性检测**（默认 256 输入尺寸，仍按短边 12% 与正脸比例过滤杂框），跳过 ArcFace 特征提取与 PAD 活体，返回结果恒为 `passed=False`；浅待机依旧只在连续检出人脸时唤醒屏保、绝不打卡/开门，唤醒后下一帧立即恢复完整识别链路。详见 [特征、密码、NFC 与同步边界规则](docs/feature-admin-and-nfc-boundaries.md) 第 9 节。
- **删除特征的会话精确清退（v0.10.47-dev）**：删生物特征不再一刀切递增全局 `auth_epoch`，只精确清退被移除钥匙对应的旧会话（`login_modality_revoked`），不误踢密码会话与其他有效生物会话；同时补齐内置超管 `admin` 生物会话的实时模板核查，修复历史声纹键名差异导致内置超管删声纹后旧声纹会话未被清退的隐患。
- **事件 outbox 断流与误杀修复（v0.10.47-dev）**：`SyncClient.flush()` 原先只带共享 HMAC 不带设备 Ed25519 私钥签名头，设备审批登记后撞上 `device_guard` 强制私钥规则持续 403，且重试满次数会把通行事件永久判为 `dead`。现发送时自动附带 `local_edge_device_headers()`（与 Qt 客户端同一身份与私钥），且网络失败、5xx 或 4xx 策略暂拒一律走可恢复的 `mark_deferred` 退避续传，绝不因暂拒而转 `dead` 丢数据。
- **Web 登录页人脸判定与提示文案修复（v0.10.48-dev）**：未声明 `device_scope` 的历史人脸镜像行统一按全局可用处理（不再因 `device_id` 为边缘设备号如 `caos-terminal-01` 而被排除出 Web 登录候选与 `WEB` 人脸比对）；登录页无可用生物方式时的提示按原因精确区分「已录入但未在管理员角色启用后台登录钥匙」「未检测到可用摄像头/麦克风（或浏览器未授权）」「正在检测」「HTTP 非安全上下文」，不再把「未启用」误报成没有摄像头。
- **设备边界**：边缘接入需要审批，支持白名单、黑名单和静默名单；云端不直接修改边缘文件，跨端动作走 `sync_commands` 并等待 ack。
- **同意与审计**：`biometrics/consent.py` 记录生物识别单独同意与撤回；操作日志、通行记录和同步死信均可追溯。
- **密钥管理**：`cloud.ini`、`edge.ini`、`.env` 不应入库；生产密钥优先放环境变量、系统密钥库或容器 secret。

部署方需要自行确认采集告知、单独同意、最小必要、保存期限、访问控制和跨境传输等要求，具体参考[同意与个人信息保护影响评估](docs/consent-and-pia.md)和[免责与使用条款](DISCLAIMER.md)。

## 上线前检查清单

- [ ] 替换默认 `[WebAdmin]` token / salt、HMAC secret、终端管理员 PIN。
- [ ] 配置独立的 Fernet key，并验证模板与采集样本均为密文。
- [ ] 公网或跨网访问启用 HTTPS、反向代理和访问控制；管理后台不要直接暴露到公网。
- [ ] 配置 MySQL 备份、日志轮转、磁盘监控和 NTP 时间同步，并做一次恢复演练。
- [ ] 对启用的每种模态做真实设备验收；非人脸模态不要只凭合成数据上线。
- [ ] 评估活体检测能力，高风险场景增加专用 PAD、双目或 3D 防伪设备。
- [ ] 完成继电器、门磁、出门按钮和断电/断网失败策略的现场测试。
- [ ] 小程序准备 AppID、HTTPS 域名和合法服务器域名；APK 配置正确的 API 地址。
- [ ] 完成隐私告知、单独同意、保存期限和删除机制；必要时开展 PIA。
- [ ] 强电接线、消防联动和现场安装由具备资质的人员实施。

## 文档

| 主题 | 入口 |
|---|---|
| 部署与使用 | [从零部署与使用指南](docs/小白部署与使用指南.md) · [环境安装](docs/environment-setup.md) · [部署要求](docs/deployment-requirements.md) · [部署模式](docs/deployment-modes.md) |
| 架构与同步 | [架构说明](docs/architecture.md) · [云边同步协议](docs/cloud-edge-sync.md) · [同步架构](docs/sync-architecture.md) · [特征/密码/NFC 边界](docs/feature-admin-and-nfc-boundaries.md) |
| 端侧与硬件 | [终端 UI](docs/terminal-ui.md) · [终端选型](docs/terminal-ui-selection.md) · [终端部署](docs/terminal-deployment.md) · [硬件设计](docs/hardware-design.md) · [硬件选型与配对参考](docs/hardware-selection-and-pairing.md)（含 ZKTeco Live 20R 指纹采集器接入实录） · [拔插式指纹采集器架构](docs/fingerprint-collectors.md) |
| 接口与扩展 | [多模态 API](docs/biometrics-api.md) · [Agent 部署](docs/agent-deployment.md) · [Agent 中心](docs/agent-center.md) · [AI 助手](docs/ai-assistant.md) · [运行统计](docs/telemetry.md) · [插件 SDK](docs/plugin-sdk.md) |
| 运维与发布 | [Docker 与 CI](docs/docker-cicd.md) · [发布指南](docs/release-guide.md) · [HTTPS 与证书](docs/https-and-certificates.md) · [Web 服务端](web_admin/README.md) |
| 安全与合规 | [同意与 PIA](docs/consent-and-pia.md) · [安全策略](.github/SECURITY.md) · [免责声明](DISCLAIMER.md) |

## 贡献

欢迎提交 Issue 和 Pull Request。新增功能建议先开 Issue 讨论边界和接口，避免在未对齐的情况下投入大量实现。

- 提交前运行 `pytest -q`，确保现有测试通过；涉及部署、同步或硬件抽象的改动，请补充对应测试或验收说明。
- 提交 Pull Request 即表示同意 [CLA](CLA.md)；请在 PR 中回复：`I have read the CLA Document and I hereby sign the CLA`。
- 安全漏洞不要公开提 Issue，按[安全策略](.github/SECURITY.md)中的方式私密报告。
- 文档、接线说明和现场验收记录同样欢迎补充。

## 许可证

本项目采用 [Apache License 2.0](LICENSE)。分发或修改时请保留 [NOTICE](NOTICE) 中的版权与商标声明，并在使用前阅读[免责与使用条款](DISCLAIMER.md)。"Caos BioGuard" 名称和 Logo 未经书面授权不得用于商业宣传或暗示官方背书。

## 致谢

感谢 InsightFace、ONNX Runtime、PySide6 / Qt、Flask / Waitress、Capacitor 等开源项目，以及所有参与测试、部署和问题反馈的贡献者。
