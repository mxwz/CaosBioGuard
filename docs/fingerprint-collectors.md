# 指纹采集器拔插式架构（注册 / 选用 / 参数 / 多设备）

> 适用版本：CaosBioGuard v0.10.46-dev 之后（2026-12-31 加入）。
> 目标：指纹采集器像摄像头一样可替换——内置 ZKTeco Live 20R/Live 10R 驱动只是默认实现，
> 现场换别的型号只需加一个驱动插件；同时插入多台时能区分、注册、选用，并在云端 Web 与
> 边缘终端管理台都能设置。
>
> **⚠ 验证状态提醒（2026-12-31）**：树莓派 Linux 已实测通过（采集、模板提取、注册/选用/采集超时、
> 边缘 API 均验证）；**Windows 目前只完成驱动加载与代码路径验证，尚未在插有 Live 20R 且安装了
> 官方 USB 驱动的 Windows 真机上跑通端到端采集**。后续接上 Windows 真机时需按 §9.2 的待验证清单
> 逐项确认（官方 `setup.exe` 需管理员权限运行一次，再执行 `capture_one.py` 与 Web/终端注册选用）。

## 1. 架构总览

```
                    ┌──────────────────────────── 配置唯一权威源 ────────────────────────────┐
                    │  edge.ini  [Fingerprint]                                                │
                    │    collectors = JSON 数组 [{id,name,driver_id,device_key,params,...}]   │
                    │    selected   = 选用的采集器 id（空 = 自动）                              │
                    └────────────────────────────────────────────────────────────────────────┘
                              ▲ 原子写（os.replace，带进程内锁）          ▲ 读
                              │                                          │
   Web 管理端（云端/本机）    │                    边缘蓝图               │        终端管理台（Qt）
   /api/local_fingerprint_* ──┼──► web_admin/edge_fingerprint.py ◄───────┼─── sideUI/terminal/admin.py
   /api/device_fingerprint_* ─┘    （云边 HMAC/Bearer 鉴权）             │    「参数」页「指纹采集器（拔插式）」卡片
                                                                         │
                       biometrics/fingerprint_collectors/registry.py ◄────┘
                         ├─ 探测所有已注册驱动 → 设备列表（含在线/离线）
                         ├─ 注册/改名/选用/删除/参数白名单钳制
                         └─ resolve_active()：当前生效采集器
                                     │
                                     ▼
                       biometrics/fingerprint_capture.py
                         capture_fingerprint(timeout) → 选中驱动.capture()
                         fingerprint_live_support() → 能力矩阵 / 策略校验放行
                                     │
                  ┌──────────────────┴──────────────────┐
                  ▼                                     ▼
   内置 zkteco_live20r 驱动                  第三方插件驱动（可选）
   （子进程 live20r/capture_one.py）          plugins/fingerprint_collectors/*.py
   Linux: libzkfpcap+libzkfinger10           （继承 CollectorDriver）
   Windows: libzkfp.dll ZKFPM_* 便携 DLL
```

## 2. 设备区分与多台同时插入

| 项 | Linux | Windows |
|---|---|---|
| 设备发现 | `/sys/bus/usb/devices/*` 里 `idVendor=1b55` 且 `idProduct=0120/0124` | PowerShell `Get-PnpDevice -PresentOnly` 匹配 `VID_1B55&PID_0120/0124` |
| 序列号 | sysfs `serial`（如 `1972264802971`） | PnP InstanceId 末段（`USB\VID_1B55&PID_0120\<SN>`） |
| 设备 key | `usb:<serial>` 优先；其次 `node:/dev/bus/usb/BBB/DDD`；最后 `idx:N` | `usb:<serial>` 优先；其次 `pnp:<InstanceId>`；最后 `idx:N` |
| 路径定位 | `--serial <SN>` 优先；否则 `--bus B --addr D`（驱动内部从设备地址取）；最后 `--index N` | `--serial <SN>` 优先；无 SN 用驱动参数 `device_index`（0–7） |
| 权限状态 | `node_accessible`：对 `/dev/bus/usb/BBB/DDD` 可读写；False 时显示离线并提示 udev 规则 | PnP `Status == OK` 才在线；否则详情写「Windows 设备状态 …」 |

- 同一型号两台同时插入：只要序列号不同就是两个独立设备，分别注册、分别选用；设备 key 不随
  插拔顺序变化（不依赖 `/dev/videoN` 那种会漂移的编号）。
- 两台都没有序列号（极端固件/描述符）：Linux 退回 busnum/devnum 地址（重插后可能变化，注册项会
  变离线，重新注册即可）；Windows 退回 InstanceId（PnP 一般稳定）或手动改 `device_index`。
- 选用的采集器被拔掉：`resolve_active()` 返回明确原因「已选用的采集器“xxx”当前离线或未插入…」，
  **不会偷偷切到另一台在线设备**；终端/Web 状态与能力矩阵同步显示不可用。插回即自动恢复。
- 未选用（`selected` 为空）：优先第一台在线的**已注册**采集器；没有已注册在线设备时，自动使用
  第一台探测到的在线设备（即插即用，此时参数用驱动默认值）。

## 3. 配置存储（`edge.ini [Fingerprint]`）

```ini
[Fingerprint]
collectors = [{"id":"fp_3f2a1b9c8d","name":"前台指纹仪","driver_id":"zkteco_live20r","device_key":"usb:1972264802971","params":{"timeout_sec":15,"capture_mode":"0","device_index":0,"match_backend":"local"},"created_at":1767200000}]
selected = fp_3f2a1b9c8d
```

- 为什么写 `edge.ini` 而不是 `cloud.ini`：Qt 终端与终端 Web 子进程读 `edge.ini`，云端代理落到边缘
  单元后由 `registry` 直接原子写 `edge.ini`，两边读同一份，无需重启进程。
- 写入方式：临时文件 + `fsync` + `os.replace`，Linux 保留原文件权限；进程内 `RLock` 串行。
- 上限与校验：最多 16 台；`name` ≤ 40 字符、去除控制字符；`device_key` ≤ 160；`id`
  `[A-Za-z0-9_-]{4,40}`；未知驱动/未知设备/离线设备拒绝注册；`params` 只保留驱动 schema 声明的键，
  整数超界自动钳制，`select` 非法值回落默认。
- 首次启动若 `edge.ini` 缺少 `[Fingerprint]`，`config_paths.EDGE_SECTIONS` 默认值会补
  `collectors=[]`、`selected=''`；`deploy/split_config.py` 已把 `Fingerprint` 归入边缘段。

## 4. 内置驱动与参数（ZKTeco Live 20R / Live 10R）

驱动 id：`zkteco_live20r`；展示名：`ZKTeco Live 20R / Live 10R（ZKFinger 10）`。

| 参数 | 类型 | 默认 | 范围/选项 | 说明 |
|---|---|---|---|---|
| `timeout_sec` | int | 15 | 5–30 秒 | 等待手指按下的超时；超时返回失败可重试。`capture_fingerprint(timeout=...)` 显式传入时以调用方为准 |
| `capture_mode` | select | `0` | `0` 探测模式 / `1` 流模式 | SDK 取像模式（参数码 5）；`0` 按需取帧省资源，`1` 连续出图（个别固件更跟手）；默认 0 不传 `--mode` |
| `device_index` | int | 0 | 0–7 | 设备没有序列号/总线地址可定位时的兜底 SDK 序号 |
| `match_backend` | select | `local` | `local` 本机 OpenCV 细节点算法 / `sdk` 厂商 SDK 算法 | 选择 `sdk` 后验指优先使用厂商 ZKFinger 算法在主机 CPU 上比对（树莓派 5 实测提取 ~51ms、比对 ~4ms/模板，比本机算法快；**并非传感器芯片内部硬件比对**）。需新录入/重新录入指纹以在模板 `meta` 中缓存 SDK 模板；无 SDK 模板的旧指纹或 Windows 未装官方 SDK 环境自动回退本机算法 |

### 4.1 指纹性能配置（`[Biometrics]` 段，默认启用优化）

以下配置项位于 `edge.ini`（终端）或云端/一体化配置的 `[Biometrics]` 段；不写即采用默认优化值，显式关闭可回退旧实现：

| 配置项 | 默认 | 说明 |
|---|---|---|
| `fingerprint_fast_quality` | `true` | 质量门控与模板提取共用一次预处理/Gabor 增强/细节点分析（`FingerprintEngine.quality_and_extract`），避免 `quality()` + `extract()` 重复计算；关闭后按旧流程分别计算 |
| `fingerprint_fast_compare` | `true` | 细节点比对第二阶段唯一配对改用 NumPy 精确向量化；保持与原 Python 循环相同的最佳平移、严格距离/角度阈值和首次最小距离平局规则，不使用近似检索；关闭后走旧 Python 双重循环 |
| `fingerprint_watch_release_sec` | `0.5` | 边缘主屏 `--watch` 常驻监听采到一帧后等待手指离开的最长秒数（防抖）；旧硬编码为 2.0，`0` 表示不等待。只在输出该帧之后等待，不延迟首次核验 |
| `fingerprint_task_priority` | `true` | 边缘主屏指纹核验任务以 Qt `QThreadPool.HighPriority` 提交，尽快拿到线程执行；关闭后按普通优先级。不会暂停人脸检测，保证「人脸 且 指纹」双因子两条链路都能正常工作 |

示例：

```ini
[Biometrics]
fingerprint_fast_quality = true
fingerprint_fast_compare = true
fingerprint_watch_release_sec = 0.5
fingerprint_task_priority = true
```

实现与回退说明：

- 优化前后只影响耗时：同一张指纹图的细节点数组、质量分与比对分数完全一致（已用 300×400 Live 20R 真实样本在树莓派 5 回归验证：`quality_and_extract` 旧 0.492 秒 → 新 0.166 秒，质量分均为 0.93897、细节点数组完全一致；多人多指时第二阶段 NumPy 向量化收益更明显）。
- `match_backend=sdk` 的厂商模板提取/比对由 `biometrics/fingerprint_sdk.py` 的**独立工作进程**完成：Linux 启动子进程时显式设置 `LD_LIBRARY_PATH=live20r/libs/<arch>`，加载 `libzkfinger10.so` 的 `BIOKEY_*` 算法接口；Windows 通过 `libzkfp.dll` 的 `ZKFPM_*` 接口（要求官方 SDK 已安装可用，否则返回不可用并自动回退 `local`）。
- **崩溃隔离（重要）**：树莓派实测在 Web/终端主进程里直接初始化 `libzkfinger10.so` 的 `BIOKEY_INIT_SIMPLE` 会段错误；放进独立工作进程后完全正常（树莓派 5 实测：可用性首次探测约 1.0 秒，提取模板 0.051 秒，比对 0.004–0.011 秒/模板，自比对分数 1000；临时库完整 `match_one`（含质量门控 + SDK 比对）0.217 秒，`details.backend='vendor_sdk'`）。厂商库再怎么崩溃也只杀掉工作进程，主进程记录 `last_error()` 并自动回退本机 OpenCV 算法，不会拖垮 Web 或终端。
- 录入指纹时 `BiometricService.enroll` 会优先保留采集子进程 `capture_one.py` 在已打开设备上下文中产出的 `sdk_template_b64`（边缘端录入/监听样本自带）；Web 上传图片样本由工作进程从图像提取 SDK 模板（树莓派实测可用）。现有旧模板若没有该字段，单独验指会回退本机算法；只要 1:N 候选池中混有任意旧模板，整次比对会整体回退本机算法（不会漏掉旧用户），重新录入一次即可享受 SDK 加速；切换回 `local` 随时生效。
- 厂商 `BIOKEY_VERIFY` / `ZKFPM_MatchFinger` 分数范围 0–1000，推荐阈值 50；服务层统一换算为 0–1（阈值 0.05）并保留 1:N 第二名 margin 检查（0.04）。

- 驱动 `ready()` 调 `fingerprint_capture.driver_status()`：Linux 需要 `libzkfpcap.so`+`libzkfinger10.so`；
  Windows 需要 `libzkfp.dll`、`ZKFPCap.dll`、`fpslib.dll`、`zkfpslibLow.dll`、`fppswsk12.dll`、
  `libiomp5md.dll`（位于 `live20r/libs/x86_64/` 或 `LIVE20R_LIB_DIR`）。
- 第三方驱动在线时，`fingerprint_live_support()` 优先按注册表放行，不要求必须装 ZKTeco SDK。
- `factors` 目录里的提示文案会动态使用当前生效采集器的名称（如「现场实时采集已接入（前台指纹仪）」），
  不再写死 ZKTeco。

## 5. 使用方式

### 5.1 本机 Web（一体化部署）

1. 管理员登录 → **系统设置 → 常规设置 → 指纹采集器（拔插式）**。
2. 卡片显示当前生效采集器；「探测到的采集器（N）」列出每台设备：名称、详情（USB ID、序列号、
   节点/InstanceId、速率、权限提示）、在线/离线、序列号、是否已注册/使用中。
3. 未注册设备可点「注册」（默认名称与驱动默认参数）或「注册并选用」；已注册设备在下方
   「已注册的采集器」列表管理：选用 / 取消选用 / 编辑参数 / 删除。
4. 「编辑参数」表单由驱动 schema 动态生成：整数用 number 输入（min/max 校验），枚举用 select，
   布尔用 checkbox；保存后写 `edge.ini`，立即生效。
5. 「重新检测」带 `refresh=1` 清硬件缓存重新枚举（热插拔后点它）。

### 5.2 云端（设备详情页）

云端在「设备」列表点某台设备 → 详情弹窗 → **指纹采集器** tab。
页面调用 `/api/device_fingerprint_collectors/<device_id>*`，由云端代理到设备上报 IP 的边缘
WebAdmin 端口（`_edge_base_url`），签名使用云边同一套 HMAC V2（没配密钥退化 Bearer token）。
功能与本机完全一致：查看/注册/选用/改参数/删除；边缘不可达时返回 502 并显示原因。

### 5.3 边缘终端管理台（Qt / PySide6）

长按管理员入口进入管理台 → **参数** 页 → 最下方「指纹采集器（拔插式）」卡片：

1. 进入参数页自动后台探测一次（`FingerprintProbeWorker` QThread，不卡 UI）。
2. 下拉框列出：`自动选择第一台在线设备`、已注册采集器（在线/离线/已选用/当前生效/驱动库未就绪）、
   `[未注册] 设备名`。
3. 按钮：**选用当前**（自动/已注册→选用；未注册→注册并选用）、**注册当前设备**（仅未注册）、
   **保存参数**（仅已注册）、**取消选用**、**重新检测**（清缓存强探测）。
4. 参数区按驱动 schema 动态渲染；未注册设备修改的参数会在注册/选用时一并保存。
5. 配置写 `edge.ini` 后卡片立即刷新，同时调用 `self.config.reload()` 让终端其他配置读取保持一致。

### 5.4 录入/核验联动

`biometrics/fingerprint_capture.py::capture_fingerprint(timeout=15, index=0)`：

1. `registry.resolve_active(force=True)` 清硬件缓存并解析当前生效采集器；
2. 调 `driver.capture(collector, timeout, params, raw_out)`；
3. 内置驱动组子进程参数：`--serial <SN>`（key 为 `usb:`/`pnp:` 末段时）或 `--index <device_index>`，
   `capture_mode != '0'` 时加 `--mode 1`，再 `--raw <tmp>` 和 `--timeout`；
4. `run_capture_subprocess` 用参数列表调用 `live20r/capture_one.py`（无 shell），解析 stdout 最后一行
   JSON，读回 300×400 8bit RAW 还原 `numpy.uint8 (400, 300)`；
5. 模板提取失败（`tpl` 为空）返回 `ok:false` 并提示重新按压，不再误报成功；
6. `mfa_widgets.FingerprintCapturePanel` 在 QThread 调本函数，界面保持可交互；`mfa.PolicyStore`
   与 `factor_catalog` 依赖 `fingerprint_live_status()` 的实时能力判断。

### 5.5 具体怎么录入指纹（两种入口）

> 浏览器（手机/电脑）本身不能直接读 USB 指纹采集器；指纹采集必须发生在**连接了采集器的机器**上。
> 采集器若是拔插式已注册多台，按 §2 的「当前生效采集器」规则决定用哪一台（已选用优先，否则第一台在线设备）。

**入口 A：边缘终端管理台（树莓派触摸屏 / 现场一体机，推荐）**

1. 长按管理员入口进入管理台 → **人员与模板**页（左侧导航第 2 项）。
2. 先选中/选中已有人员，或直接点 **「＋ 录入指纹」** 按钮（已从原来的「录入签名/声纹/NFC」拆出独立入口，打开即默认选中「指纹」模态；面板顶部也有「手写签名 / 声纹 / 指纹 / NFC 门禁卡」四个大按钮，可随时切换）。
   - 在指纹区手型上先切换「左手 / 右手」，再点击对应手指的指尖（绿色=已录入，主题高亮=当前选中；下方也会显示该人员已录入的手指与质量分）。
3. 面板会显示当前模态硬件状态：
   - 显示「Live 20R 实时采集」且底部按钮为 **「录入并保存指纹」**（可点击）说明本机采集器在线；
   - 若显示「未检测到 Live 20R」，先检查采集器 USB、udev 规则或到 **参数 → 指纹采集器（拔插式）** 点「重新检测」/「注册并选用」。
4. 点 **「按压采集指纹（Live 20R）」** → 把手指按在采集器上保持不动（默认等待 15 秒，面板可调 5–30 秒）→ 成功后右侧出现 300×400 指纹预览。
5. 点底部 **「录入并保存指纹」** → 指纹引擎提细节点模板，原始图像加密，模板与样本原子入库；成功后提示「录入成功」并清空预览。
6. 回到多因子策略卡片用 **「认证因子」** 把 fingerprint 加入该人员的 all 策略（单指纹默认仅作为多因子之一；指纹能力由 `fingerprint_live_status` 实时门控）。

**入口 B：Web 管理端「特征管理 → 添加特征 → 指纹」（主入口）**

1. 用管理员登录 Web 管理端，进入「特征管理」，点顶部 **「添加特征」**，勾选 **「指纹」**。
2. 指纹样本区会直接显示**可点击手型模型**：先点顶部「左手 / 右手」，再点击对应手指的带指纹纹路指尖选中槽位（绿色=该人员已录入、蓝色=当前选中；旁边精确下拉框 `#enrollFpSlot` 与手型实时联动，默认右手拇指）；选择已有人员时还会显示该人员已录入的手指。
3. 两种取样方式任选其一：
   - **现场采集**：点「现场采集」页签 → 「按压采集指纹」（等待 5–30 秒可调），把所选手指按在**运行当前 Web 服务的这台机器**所连接的采集器上；成功后出现指纹预览。若当前 Web 服务所在主机没有采集器、或登录者不是内置管理员 admin，该页签会明确显示「无采集器 / 仅内置管理员」并置灰。
   - **导入文件**：点「导入文件」页签，选择采集器导出的 300×400 / 500dpi 灰度图。
4. 点弹窗底部 **「提交」**：`/api/features/enroll` 按手型选中的 `finger_slot` 写入该手指独立模板（同一人新增另一根手指不会弹覆盖；只有同一根手指已录入才提示覆盖，且只替换该指，不影响其他手指）。

**入口 C：Web 管理端「特征管理 → 多因子认证策略与特征录入 → 指纹现场录入」页签**

1. 用管理员登录 Web 管理端，进入「特征管理」页找到多因子认证卡片，切到 **「指纹现场录入」** 页签。
2. 上方选中/输入人员姓名，在「指纹现场录入」页签的**手型模型**上先点「左手 / 右手」，再点击对应手指的指尖选中槽位（带指纹纹路的指尖可点；绿色=该人员已录入、蓝色=当前选中；旁边精确下拉框 `#mfaFpSlot` 与手型实时联动，默认右手拇指）；页签内会显示该人员已录入的手指。点 **「按压采集指纹」**（等待 5–30 秒可调），把所选手指按在**运行当前 Web 服务的这台机器**所连接的采集器上。
   - 如果 Web 页面开在云端/另一台电脑，而云端服务器没有接采集器，会明确提示「当前 Web 服务所在主机没有可用的指纹采集器」，请改走入口 A 或打开**树莓派本机**的 Web 管理端。
   - 服务端同一时刻只允许一个采集请求（并发返回 409），仅管理员可调用。
3. 采集成功后页面显示指纹预览、图像尺寸、质量与模板长度；点 **「提交指纹录入」** 调既有原子注册接口入库。

**多手指槽位（左右手 + 具体手指）**

指纹按「哪只手的哪根手指」区分，同一个人最多可录入 **10 根手指**（每根手指一条独立模板，互不覆盖）：

| 手别 | 槽位 key（从左到右） | 中文标签 |
|---|---|---|
| 左手 | `left_thumb` / `left_index` / `left_middle` / `left_ring` / `left_little` | 左手拇指 / 食指 / 中指 / 无名指 / 小指 |
| 右手 | `right_thumb` / `right_index` / `right_middle` / `right_ring` / `right_little` | 右手拇指 / 食指 / 中指 / 无名指 / 小指 |

- **录入前先点手型选手指**：终端面板与 Web「指纹现场录入」页签都提供一只可点击的手型模型——先点顶部「左手 / 右手」切换手别，再点击手型上对应手指的指尖（带指纹纹路处）即可选中该手指槽位；页面/面板同时用精确下拉框（Web `#mfaFpSlot`）做联动与无障碍兜底，默认 `right_thumb` 右手拇指。已录入的手指在手型上以**绿色**显示并带对勾/绿点，当前选中的手指以**蓝色/主题强调色**高亮；面板/页面同时显示该人员已录入的手指与质量分（终端 `fp_slots_label`、Web `#mfaFpSlots`），方便补录另一根手指。切换左右手会保持同一手指类别（如右手食指 → 左手食指），切换手指后已采集但未提交的预览会自动清空，避免误存到新槽位。
- **键盘无障碍**：终端手型聚焦后可用左右方向键切手别、上下方向键切手指；Web 手型各指尖支持 Tab 聚焦 + Enter/Space 选择。
- **同槽位覆盖规则**：同一人同一根手指重复录入沿用既有质量门控（`replace_lower_quality=true` 时新质量高于旧模板才覆盖），不同手指各自独立保存、互不影响。
- **核验**：终端/主屏指纹核验按「本人已录入的全部手指模板逐一 1:1 比对，取最高分」判定——**任意一根已录入手指通过即可**（`verify_subject`）；1:N 检索同样会遍历本人所有手指槽位，且「第二名分差（margin）」按人员而不是按模板计算，不会把本人另一根手指误当竞争对手。建议至少录入左右手各一根作为备用。
- **旧模板兼容**：此前未分手指的旧指纹模板保留为「未指定手指（旧模板）」，仍可参与核验，不会丢失；重新按新槽位录入即可升级。
- **存储**：复用 `bio_templates` 既有唯一键 `(subject, modality, device_id, backend)`，有槽位时模板 `meta['finger_slot']=<slot>` 且 `backend='model:<slot>'`（一槽一行），槽位也随模板加密保存、云端/边缘一致。

**对应 API（Web 现场录入 / 多手指）**

| 方法 | 路径 | 请求体 | 说明 |
|---|---|---|---|
| POST | `/api/biometrics/fingerprint/live-capture` | `{timeout_sec?: 5..30}` | 仅管理员；调用当前 Web 服务所在主机的生效采集器采一帧，返回 PNG data URL / 宽高 / quality / template_len；无采集器 409、超时无手指 400、并发 409 |
| POST | `/api/biometrics/enroll` | `{subject, modality:"fingerprint", finger_slot?, image_base64, device_id?, replace_lower_quality?}` | 既有原子注册接口；指纹走 `enroll_with_capture`，模板与加密原始图像一起提交，失败回滚。`finger_slot` 取上表 10 个 key 之一，缺省 `right_thumb`；非法值 400；返回 `data.detail.finger_slot` 回显写入槽位 |
| GET | `/api/biometrics/fingerprint/slots?subject=<姓名>` | — | 需登录；返回 `{subject, slots:[{slot,label,quality,backend,updated_at}], slot_labels}`，用于终端/Web 展示该人员已录入的手指槽位 |
| GET | `/api/biometrics/fingerprint/capability` | — | 需登录；返回 `{available, hardware_online, code, reason}`，供「添加特征 → 指纹」判断当前 Web 服务所在主机是否可现场采集（无采集器或非内置管理员时置灰并说明原因） |
| POST | `/api/features/enroll` | multipart：`fingerprint` 模态可带 `finger_slot` 与 `file_fingerprint` | 「添加特征」统一注册入口；指纹按 `finger_slot` 独立保存（缺省右手拇指、非法值 400），同人多指新增不冲突，同指重复才返回 409 覆盖确认 |

## 6. 边缘 HTTP 接口

蓝图：`web_admin/edge_fingerprint.py`，前缀 `/api/edge/fingerprint/collectors`。所有请求要求
`edge_auth.authorized(config_manager, request)`（HMAC V2 优先，否则 Bearer token），否则 401 JSON。

| 方法 | 路径 | 请求体（JSON） | 说明 |
|---|---|---|---|
| GET | `/api/edge/fingerprint/collectors[?refresh=1]` | — | 返回 `{ok, drivers, devices, registered, selected, active, max_collectors}` |
| POST | `.../collectors/register` | `{driver_id, device_key, name?, params?, select?}` | 注册（同驱动+同 key 则更新）；`select:true` 同步选用 |
| POST | `.../collectors/update` | `{collector_id, name?, params?}` | 改名/改参数；参数白名单钳制 |
| POST | `.../collectors/select` | `{collector_id}` | `collector_id` 为空字符串 = 取消选用（自动） |
| POST | `.../collectors/remove` | `{collector_id}` | 删除；删除正在选用的会清空 `selected` 回落自动 |

- 响应 `active` 字段：`{ok, reason, source, name, collector_id, driver_id, device_key, params, device}`，
  `source` 取值 `selected` / `registered_auto` / `auto` / 空（无可用）。
- `drivers` 数组每项含 `driver_id/display_name/vendor/description/ready/ready_reason/params`，
  `params` 是 schema：`{name,label,kind,default,min,max,options:[{value,label}],help}`。
- 请求体上限 64 KiB，`params` 最多 32 个键；非对象/非法 id/未知驱动返回 400 与中文 `message`。
- 本机 Web 代理：`GET /api/local_fingerprint_collectors`、`POST /api/local_fingerprint_collectors/<action>`；
  云端代理：`GET /api/device_fingerprint_collectors/<device_id>`、
  `POST /api/device_fingerprint_collectors/<device_id>/<action>`（都要求已登录 Web 会话，
  `<action>` 仅允许 `register/update/select/remove`）。

## 7. 接入新型号指纹采集器（驱动插件）

### 7.1 目录与加载

- 受控插件目录：`plugins/fingerprint_collectors/*.py`、`custom_plugins/fingerprint_collectors/*.py`
  （`_` 开头文件跳过，最多 20 个，按文件名排序加载；`registry.reload_plugins()` 可热重载测试）。
- 插件模块提供 `register(registry)` 函数，调用 `registry.register_driver(YourDriver())`；
  或定义 `DRIVERS = [YourDriver]`（类或实例）。
- 插件是**本地受信任 Python 代码**：只从上述目录加载，**不提供任何网页上传驱动/任意路径加载入口**。
  不要把仓库目录开放给不可信用户写权限。

### 7.2 驱动接口

继承 `biometrics.fingerprint_collectors.base.CollectorDriver`：

```python
from typing import Any, Dict, List, Optional
from biometrics.fingerprint_collectors.base import (
    CollectorDevice, CollectorDriver, CollectorParam,
)

class MyFpDriver(CollectorDriver):
    driver_id = 'my_fp'                     # 小写字母/数字/下划线，2–40
    display_name = '某品牌 FP-100 指纹仪'
    vendor = 'MyBrand'
    description = '...'
    params = (
        CollectorParam('timeout_sec', '等待手指超时', kind='int', default=15,
                       minimum=5, maximum=30, help='秒'),
        CollectorParam('mode', '取像模式', kind='select', default='normal',
                       options=(('normal', '普通'), ('fast', '快速'))),
    )

    def ready(self):
        # 检查本驱动运行库是否就绪（不探测设备）
        return True, ''

    def probe_devices(self) -> List[CollectorDevice]:
        # 枚举在线设备；必须返回稳定 key（序列号/InstanceId 优先）与 online 状态
        return [CollectorDevice(
            key='usb:SN12345', driver_id=self.driver_id, name='MyBrand FP-100',
            vendor=self.vendor, model='FP-100', serial='SN12345',
            location='usb:1-2', online=True, detail='USB 1234:5678')]

    def capture(self, collector: Dict[str, Any], timeout: float,
                params: Dict[str, Any], raw_out: Optional[str] = None) -> Dict[str, Any]:
        # 按 collector['device_key'] 定位到具体那台设备；绝不要忽略 key 随机打开一台
        # 建议像内置驱动一样起子进程调用厂商 SDK；参数列表传参、不用 shell
        return {'ok': True, 'image': <numpy uint8 HxW>, 'raw': <bytes>,
                'width': w, 'height': h, 'quality': 0, 'template_len': n, 'error': ''}
```

约定与约束：
- `probe_devices()` 抛异常或返回非法项会被注册表忽略并记 warning，不影响其他驱动；
- `capture()` 返回 dict 必须含 `ok`，成功时含 `image`（numpy 2D uint8）与 `raw` 等；
- 驱动 `params` 是唯一允许的前端/终端配置项，不要暴露 `lib_dir`、命令路径、任意文件路径；
  若必须加载厂商库，路径来自驱动内部约定或环境变量，不能来自 HTTP 请求；
- 设备 `detail` 会展示在 Web/终端，建议纯文本并避免超长（前端用 textContent 渲染，无 HTML 注入）；
- 若需要子进程，可复用 `fingerprint_capture.run_capture_subprocess`（内置 ZKTeco 专用）或自己用
  `subprocess.run([...], shell=False, timeout=...)` 并捕获 `TimeoutExpired`。

## 8. 安全审查与防护清单（已落实）

| 风险点 | 处置 |
|---|---|
| 未鉴权调用边缘管理接口 | 5 个 edge 路由全部 `edge_auth.authorized`，失败 401 |
| 云端越权代理 | 云端代理要求 `'user' in session`；仅转发固定 4 个 action，其他 400 |
| 参数注入/任意代码执行 | 只接受已注册驱动白名单 id；`params` 仅按 schema 键过滤、类型转换、范围钳制；未知键丢弃 |
| 驱动上传 RCE | 无任何上传/路径参数接口；插件只能放在仓库受控目录 |
| 子进程命令注入 | `subprocess.run(cmd_list, shell=False)`；`run_capture_subprocess` 对 `extra_args` 拒绝 NUL/换行/超 120 字符；`--lib-dir` 只来自环境变量 |
| 路径遍历 | 配置路径固定 `CAOS_EDGE_CONFIG` / `config_paths.edge_config_path()`；不接受请求指定路径 |
| 配置损坏/超大 JSON | 解析失败回退空列表；最多 16 项；写临时文件 + fsync + `os.replace` 原子替换 |
| 持久化 XSS（USB 描述符/名称/参数标签） | 新前端 `fingerprint_collectors.js` 全部 `createElement`/`textContent`，动态属性用 `dataset`；无 `innerHTML` 拼接动态值；无 inline 事件（CSP 兼容） |
| Windows DLL 劫持 | `os.add_dll_directory(lib_dir)` 限定目录 + PATH 前置；预加载顺序固定；不加载来自设备的路径 |
| 请求体 DoS | edge 与云端代理均限制 64 KiB；`params` ≤32 键；请求体解析失败安全降级 400 |
| 误报安全成功 | 模板提取为空不再置 `ok:true`；注册离线设备/未知设备直接 400；选用的设备离线严格报错不切换 |
| 多进程配置竞争 | `registry` 进程内 `RLock` + 原子替换；Web 与 Qt 共享 `edge.ini`（跨进程最后写入生效，量小可接受） |

## 9. 部署与验证

### 9.1 树莓派（aarch64，已实测）

- 代码：`git` 同步或 scp 改动文件到 `/home/hakan/venvs/`（含 `biometrics/fingerprint_collectors/`、
  `web_admin/edge_fingerprint.py`、新 JS、终端 `admin.py/fingerprint.py`、`live20r/` 更新文件）。
- SDK：`live20r/libs/aarch64/`（8 个 `.so`，不入 git）；udev 规则 `/etc/udev/rules.d/90-zkfinger.rules`
  与免密脚本 `/usr/local/sbin/caos-live20r-udev`（已配置）。
- 重启：`bash deploy/pi/stop_all.sh`，再重跑 `deploy/launch.py --autostart`（保持官方 autostart 不变）。
- 验证：`curl http://127.0.0.1:6100/api/health` 200；以登录管理员会话（或本机带 token）访问
  `/api/local_fingerprint_collectors` 应看到 `drivers` 含 `zkteco_live20r`、`devices` 有
  `usb:1972264802971`、`active.ok=true`；再用 `capture_one.py` 实测一张（`--backend zkfpm` 可选）。

### 9.2 Windows（x64，已接入，⚠ 真机端到端未验证）

- 运行库目录 `live20r/libs/x86_64/`（便携 DLL 13 个，不入 git）；官方 `setup.exe` 需管理员运行一次
  装 USB 驱动与系统运行库；
- `live20r/capture_one.py --backend zkfpm` 自动走 `Live20RPortable`；
- 当前开发机已验证：`driver_status()` 返回驱动就绪（6 个必需 DLL 齐全）；`registry.snapshot()` 驱动
  `zkteco_live20r ready=True`；但开发机当前未插 Live 20R 且无管理员权限运行官方 `setup.exe`，
  `ZKFPM_Init()` 在无设备/未装驱动时返回 -1（预期），**尚未在 Windows 真机跑通端到端采集**
  （文档与交付说明必须保留此未验证项，不能声称 Windows 真机已测）。
- **后续 Windows 真机待验证清单**（接上设备时逐项确认）：
  1. 以管理员运行 `ZKFinger_SDK_5.0.0.32_Windows\setup.exe` 安装 USB 驱动/系统库，重新插拔 Live 20R；
  2. `live20r/capture_one.py --raw fp.raw --timeout 15` 输出 `ok:true`、`300×400`、`120000` 字节；
  3. `biometrics.fingerprint_capture.driver_status()` 就绪、`registry.snapshot(force=True)` 出现
     `usb:<序列号>` 在线设备；
  4. Web 参数页/终端管理台注册采集器 → 选用 → Web 或终端「录入指纹」实际按压入库成功；
  5. 多台采集器（若有两台）按序列号区分，拔掉所选设备时严格报离线不偷换；
  6. 如某步失败，把 `capture_one.py` 输出与 `registry.snapshot()` 的 `ready_reason/device.detail` 记录到本文档排障表。

## 10. 故障排查

| 现象 | 原因与处理 |
|---|---|
| 列表为空「未检测到可用的指纹采集器」 | 未插好；Linux 看 `lsusb` 是否有 `1b55:0120/0124`；Windows 设备管理器看 PnP；点「重新检测」 |
| 设备显示离线，详情「USB 节点无读写权限」 | 树莓派 udev 规则未生效：`sudo -n /usr/local/sbin/caos-live20r-udev` 或重插；检查 `/etc/udev/rules.d/90-zkfinger.rules` |
| 设备显示离线，详情「Windows 设备状态 Error/Unknown」 | 驱动未安装：以管理员运行官方 `setup.exe`，重插采集器 |
| 已注册采集器显示「驱动库未就绪」 | `live20r/libs/<arch>/` 缺库或 `LIVE20R_LIB_DIR` 指错；Windows 查 6 个必需 DLL |
| 选用某台后提示「当前离线或未插入」 | 该采集器被拔掉或序列号变化；插回或改选其他；系统不会自动切换到别的设备 |
| 注册按钮灰色 | 设备离线（无权限/驱动异常）；先解决离线原因 |
| 采集超时/无手指 | 保持指腹平整覆盖采集窗再按；确认 `timeout_sec` 是否过短；多台时确认选用的是面前这台 |
| 模板提取失败 | 重新按压；检查图像是否过干/过湿/偏移；`capture_one.py` 会返回明确 error |
| 云端设备页读取失败 502 | 边缘未上报 IP、WebAdmin 端口不通、或云边同步密钥不一致；先在本机 Web 验证 |
| 两台同型号只能看到一台 | Linux sysfs/Windows PnP 是否都枚举到；若序列号相同（克隆固件）需检查设备厂商工具；驱动 `probe_devices` 是否去重 key |

## 11. 测试

```bash
# 新增拔插式采集器测试 + Live20R 集成 + 边缘硬件门禁回归
python -m pytest tests/test_fingerprint_collectors.py tests/test_live20r_integration.py \
                 tests/test_edge_hw_and_enroll_guard.py -q
```

`tests/test_fingerprint_collectors.py` 覆盖：多设备注册/选用/严格离线、参数白名单钳制、16 台上限、
采集路由到选中采集器、边缘蓝图鉴权与 CRUD、ZKTeco 驱动按序列号传参（`--serial`/`--mode`）。
