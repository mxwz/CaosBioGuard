# 硬件选型与配对参考（含 ZKTeco Live 20R 指纹采集器接入实录）

[**简体中文**](hardware-selection-and-pairing.md)

> 面向现场实施的「买什么、怎么接、怎么配、怎么验」参考手册。内容以本仓库实际代码与实机验证为准，
> 每条结论标注验证状态：**✅ 已实机验证**（树莓派 5 aarch64，2026-12-31）、**🔶 部分验证 / 需现场复核**、**⏳ 未验证（选型参考）**。
> 配套阅读：[硬件端设计说明](hardware-design.md)（继电器 / Wiegand / 安全接线）、[终端部署](terminal-deployment.md)。

## 1. 选型总原则：先看「有没有实时采集控件」

CaosBioGuard 里一个模态能不能当**门禁策略因子**，不是看算法引擎在不在，而是看**现场有没有可提交的实时采集控件**。
选硬件前先过三问：

| 问题 | 不过关的后果 | 对应机制 |
|---|---|---|
| 1. 边缘端有没有这款硬件的**实时采集驱动**？ | 只能导入文件做模板联调，现场没法采集 | `biometrics/hardware.py::probe_*` + `biometrics/fingerprint_capture.py` |
| 2. 录入面板 / 多因子核验弹窗有没有**现场采集控件**？ | 配进「全部通过」策略后现场无控件可刷，把人锁在门外 | `sideUI/terminal/mfa_widgets.py`（`FeatureEnrollPanel`、`MfaSessionDialog`） |
| 3. 硬件在**本机**能不能被当前用户访问？ | 设备在线但打开失败（最常见：USB 节点权限） | udev 规则 / 串口 dialout 组（见 §3.5） |

三条同时满足，能力矩阵里该模态才会显示「现场实时录入 / 核验可用」，`PolicyStore` 也才允许把该因子写进门禁策略。
目前指纹已按此标准接入了 **ZKTeco Live 20R**；掌纹 / 静脉 / 虹膜 / 视网膜 / 步态仍是「文件联调·非实时采集」，
把它们配进门禁策略会被 `PolicyStore` 与 Web API 拒绝（见 [README](../README.md)「现场实时录入 / 核验与云端录入边界」）。

**选型口诀**：算法链路仓库已经铺好九种模态，**硬件选型就是选采集器 + 确认 SDK 形态（C ABI / 串口协议 / HID）**。
优先选「有 Linux 动态库或串口/标准 HID 协议、厂商给文档、能买到」的设备，不要选只有厂商私有上位机/只支持 Windows 闭源驱动的采集器。

## 2. 模态 × 硬件选型矩阵

| 模态 | 采集硬件 | 接口 / 配对方式 | 推荐规格 | 引擎（`biometrics/engines/`） | 现场实时状态 |
|---|---|---|---|---|---|
| 人脸 `face` | UVC 摄像头（或 CSI） | USB Video Class / 树莓派 CSI | 1080P、宽动态 ≥ 100dB、低照度，门禁建议双目 / 红外补光 | `face.py`（InsightFace 512 维） | ✅ 主链路（`/dev/video*` / `rp1-cfe-csi2` 自动枚举；探测**不打开** VideoCapture 防抢流） |
| 声纹 `voiceprint` / `voice_challenge` | 麦克风（USB / 模拟麦） | ALSA / `sounddevice` 输入设备 | 16 kHz 及以上、全向或指向性、带防风棉；噪声现场加定向麦 | `voiceprint.py` | ✅ 边缘端**只准本机麦克风实采**（无麦禁提交）；Web 端可导入 WAV |
| 指纹 `fingerprint` | **ZKTeco Live 20R**（本机已购） | USB 2.0 Type-A，VID `1b55` PID `0120`，免串口 | 500 dpi、300×400、8 bit 灰度 | `fingerprint.py`（方向场 + 细节点） | ✅ **已接入实时采集**，见 §3 |
| 手写签名 `signature` | 鼠标 / 触控板 / 触摸屏 / 触控笔 | HID 指针输入 | 四通道各自建基准库；数位板可选 | `signature.py` | ✅ 不绑专用硬件，有鼠标即可 |
| NFC 门禁卡（非生物特征） | USB HID 键盘模式读卡器 或 PN532 串口模块 | HID 键盘 / UART（PN532） / PC-SC | 13.56 MHz IC 卡（读 UID）；PN532 串口别选 CH340 被误判 | `nfc_reader.py` + `nfc.py` | ✅ 自动轮询 / 刷卡绑定与防重放挑战 |
| 虹膜 `iris` / 视网膜 `retina` | 近红外虹膜仪 / 眼底相机 | 厂商 SDK | 需厂商 SDK 与授权 | `iris.py` / `retina.py` | ⏳ 未接实时驱动（仅文件联调） |
| 掌纹 `palmprint` / 静脉 `vein` | 掌静脉 / 指静脉模组 | 厂商 SDK / UART | 固定安装距离、近红外补光 | `palmprint.py` / `vein.py` | ⏳ 未接实时驱动（仅文件联调） |
| 步态 `gait` | 摄像头视频 | USB/CSI 摄像头 | 全身正面取景 | `gait.py` | ⏳ 未接实时驱动（仅文件联调） |
| 辅助：触屏 / 待机唤醒 | 触摸屏、红外接近感应（可选） | sysfs 输入设备 / 串口 | 真触屏 `INPUT_PROP_DIRECT` 与触控板区分 | `hardware.py::probe_touch_panel / probe_ir_camera` | 🔶 探测已实现，靠实际硬件接入检测 |

> 上表「接口 / 配对」为本仓库已实现或实测过的做法；选厂商模组前先确认它提供 **Linux aarch64/x86_64 的 .so 或公开串口协议**，
> 否则只能停在第 3 节「文件联调」。

## 3. 指纹采集器 ZKTeco Live 20R（已购入并实测）

### 3.1 设备参数与选型理由

| 项目 | 参数 | 来源 |
|---|---|---|
| 型号 | ZKTeco Live 20R（熵基科技） | 实物 + 手册支持设备表 |
| USB 标识 | `VID 0x1B55`，`PID 0x0120`（同系列 **Live 10R** 为 `PID 0x0124`） | 《ZKFinger SDK For Linux 接口开发手册》 |
| 接口 / 速率 | **USB 2.0 High Speed（480 Mbps）**，`USB Type A`，向下兼容 USB 1.1 | 官方规格书 |
| 供电 | USB 总线供电，采集中约 **5V / 200 mA**，空闲约 **60 mA** | 官方规格书 |
| 图像 | **500 dpi，300 × 400 像素，8 bit 灰度**，RAW 一帧 = 300×400×1 = **120 000 字节** | 手册 + 实测 |
| 模板 | 熵基 ZKFinger 模板 **≤ 2048 字节** | 手册 |
| 精度指标（厂商标称） | FAR ≤ 0.001%，FRR ≤ 1%（以厂商标称/自测为准） | 手册 |
| 配套 SDK | **ZKFinger SDK For Linux（ZKFinger 10.0）**：C 头文件 + Linux `.so`（x86_64/x86/aarch64/arm32/mips64）+ C++/Java/QT demo + 手册 | 开发包 `C:\Users\18229\Desktop\指纹仪开发包` |
| Python SDK | **官方没有**；本仓库用标准库 `ctypes` 封装了 C ABI（`live20r/`） | 本仓库 |
| 本机实测 | 树莓派 5（aarch64, Debian 13, 内核 6.12.75+rpt-rpi-2712, Python 3.13.5）：枚举 1 台、打开 300×400、序列号 `1972264802971`、固件 `777`、采集 120000 字节、模板 1186 字节、SDK 质量 100/100 | 2026-12-31 实测 |

**为什么选它**：有 Linux aarch64 原生 `.so`（树莓派直接可用）、纯 USB HID 类设备免串口、图像 500 dpi 标准，
现有 `FingerprintEngine` 直接吃 8 bit 灰度图，无需额外转换；同系列 Live 10R 同一 SDK 也能识别（本仓库已兼容）。
社区包 `pyzkfp`（aqasemi/pyzkfp）是封装官方 **Windows** SDK 的 C# 接口且兼容列表只有 SLK20R/ZK9500/ZK6500/ZK8500R，**不适用**本设备。
Windows 端若要接：需另从熵基官网下载中心取 **ZKFinger SDK for Windows**（含 dll），本仓库 `live20r` 已预留 Windows 结构体分支但**尚未实机验证**。

### 3.2 接 USB 2.0 还是 USB 3.0？

- Live 20R 是 **USB 2.0 High Speed 设备**：插 USB 3.0（蓝色）口**完全向下兼容**，只是按 USB 2.0 480 Mbps 速率协商（`dmesg` 显示 `new high-speed USB device`）。
- 数据量极小（120 KB / 帧），带宽不是瓶颈，**插 USB 2.0 口即可**，不用为它专门找 3.0 口。
- 建议：**直插主机自带 USB-A 口**，避免无源 HUB（供电不足会掉设备 / 取像花屏）；树莓派 5 的 USB 3.0 与 2.0 口都可用。

### 3.3 开发包结构与本仓库需要哪些文件

```text
指纹仪开发包/
├─ doc/ZKFinger SDK.pdf                # 《ZKFinger SDK For Linux 接口开发手册》（§4.1 sensor* / §4.2 BIOKEY_*）
├─ demo/{C++,Java,QT}/                 # QT demo 是 libzkfpcap.so(sensor*) + libzkfp.so/libzkfinger10.so(BIOKEY_*)
├─ libs/{aarch64,x86_64,x86,arm32,arm32-old,mips64}/*.so
└─ udev/90-zkfinger.rules              # 厂商 USB 设备权限规则
```

| 库（`libs/<arch>/`） | 作用 | 备注 |
|---|---|---|
| `libzkfpcap.so` | **采集接口** `sensorEnumDevices / sensorOpen / sensorCapture / sensorGetParameter / sensorStatus / sensorReboot ...`（手册 4.1） | 运行时还会按文件名 dlopen `libsilkidcap.so`（Live 20R/10R）、`libidfprcap.so`、`libzkfpmodulecap.so` |
| `libzkfinger10.so` | **算法接口** `BIOKEY_INIT_SIMPLE / BIOKEY_EXTRACT_GRAYSCALEDATA / BIOKEY_VERIFY / BIOKEY_GENTEMPLATE / BIOKEY_DB_ADD / BIOKEY_IDENTIFYTEMP ...`（手册 4.2） | 依赖 `libzkalg12.so`、`libzksensorcore.so` |
| `libzkfp.so` | 旧版 `ZKFPM_*` 兼容接口（C++/Java demo 用） | NEEDED `libzkfinger10.so` |
| `libsilkidcap.so / libidfprcap.so / libzkfpmodulecap.so / libzksensorcore.so` | 采集器通讯 / 算法支撑核心 | 不直接调用 |

**本仓库树莓派部署只需要**：`live20r/` 四个模块 + `live20r/libs/aarch64/` 下 8 个 `.so`
（`libidfprcap.so` `libsilkidcap.so` `libzkalg12.so` `libzkfinger10.so` `libzkfpcap.so` `libzkfpmodulecap.so` `libzkfp.so` `libzksensorcore.so`）
+ `live20r/udev/90-zkfinger.rules`（内容一行 udev 规则）。aarch64 版**不依赖 libusb**；x86_64 版需要 `libusb-0.1.so.4` / `libusb-1.0.so.0.1.0`。

### 3.4 软件架构：驱动 → 子进程桥 → 引擎 → 模板库

```text
ZKTeco Live 20R (USB 1b55:0120)
  │  sensorOpen / sensorCapture → 120000 字节 RAW（300×400，8bit 灰度）
  ▼
live20r/zkfinger_live20r.py   ← ctypes 封装 ZKFinger 10.0 C ABI（无第三方依赖）
  │  live20r/capture_one.py（子进程，自己给 LD_LIBRARY_PATH 后 exec 自己，最后一行输出 JSON）
  ▼
biometrics/fingerprint_capture.py  ← capture_fingerprint() / fingerprint_live_support()
  │  还原 numpy uint8 (400, 300) 灰度图
  ▼
biometrics/engines/fingerprint.py  ← FingerprintEngine（方向场增强 + 细节点匹配）
  │  quality() → extract() → compare()
  ▼
biometrics/enroll_tx.py  enroll_with_capture  →  模板 + 加密原始图像原子入库
  ▼
sideUI/terminal/mfa_widgets.py  FeatureEnrollPanel（录入）/ MfaSessionDialog（核验）现场按压采集
```

**为什么采集走子进程而不是主进程直接 ctypes**（实测踩坑，务必知悉）：

1. SDK 的 `.so` 之间按**裸文件名**互相 `dlopen`（`libzkfpcap.so` → `libsilkidcap.so` 等），要求 lib 目录在**进程启动时**就在动态链接器搜索路径（`LD_LIBRARY_PATH` 或 `ldconfig`）里。
   主进程（PySide6）启动后再改 `os.environ` **没用**（glibc 启动时已读取）；实测不设 `LD_LIBRARY_PATH` 时 `CDLL("libzkfpcap.so")` 不报错但 `sensorEnumDevices` 静默返回 `-1`。
2. 原生 SDK 可能段错误 / 卡死，放子进程里最多牺牲这一次采集，不会带崩门禁主程序。
3. 子进程自己把 lib 目录拼进 `LD_LIBRARY_PATH` 再 `exec` 自己 → **不用改系统 `/etc/ld.so.conf.d`**，也不用去动 CaosBioGuard 自启动环境。

### 3.5 树莓派部署步骤（aarch64 实测可复现）

> 设备：树莓派 5 `hakan@192.168.0.20`，aarch64 Debian 13（trixie），内核 `6.12.75+rpt-rpi-2712`，系统 `python3 3.13.5`。
> 仓库根 `/home/hakan/venvs`，本仓库 `live20r/` 部署到 `/home/hakan/venvs/live20r/`。

**① 拷文件到树莓派**（从开发机）：

```bash
scp -i ~/.ssh/caos_deploy -r live20r hakan@192.168.0.20:~/venvs/
# live20r/ 下需包含：__init__.py zkfinger_live20r.py demo_live20r.py capture_one.py README.md
#                  libs/aarch64/*.so（8 个）  udev/90-zkfinger.rules
```

**② 插上设备，在树莓派上确认 USB 层识别**：

```bash
lsusb | grep -i 1b55
# Bus 001 Device 002: ID 1b55:0120 ZKTeco Inc. Live20R
dmesg | tail -5
# usb 1-2: new high-speed USB device number 2 using xhci-hcd      ← high-speed = USB 2.0 480Mbps
cat /sys/bus/usb/devices/1-2/{idVendor,idProduct,product,serial,busnum,devnum}
# 1b55 / 0120 / Live20R / 1972264802971 / 1 / 2
```

**③ 装 udev 规则（让非 root 用户能读写 `/dev/bus/usb/BBB/DDD`）**：

规则内容只有一行（`live20r/udev/90-zkfinger.rules`）：

```text
SUBSYSTEM=="usb", ATTRS{idVendor}=="1b55", ATTRS{idProduct}=="0120", MODE="0666", GROUP="users"
```

- 常规做法：`sudo cp live20r/udev/90-zkfinger.rules /etc/udev/rules.d/ && sudo udevadm control --reload-rules && sudo udevadm trigger --action=add --subsystem-match=usb`，然后重插设备（或等几秒 udev 异步处理完）。
- 本机落地做法（**最小权限免密 sudo**）：写一个 root 所有的脚本来装规则，sudoers 只放行这一条命令，避免 `hakan` 全权免密：

```bash
sudo tee /usr/local/sbin/caos-live20r-udev >/dev/null <<'EOF'
#!/bin/sh
set -e
cat > /etc/udev/rules.d/90-zkfinger.rules <<'RULES'
SUBSYSTEM=="usb", ATTRS{idVendor}=="1b55", ATTRS{idProduct}=="0120", MODE="0666", GROUP="users"
RULES
/usr/bin/udevadm control --reload-rules
/usr/bin/udevadm trigger --action=add --subsystem-match=usb
EOF
sudo chown root:root /usr/local/sbin/caos-live20r-udev && sudo chmod 755 /usr/local/sbin/caos-live20r-udev
echo 'hakan ALL=(root) NOPASSWD: /usr/local/sbin/caos-live20r-udev' | sudo tee /etc/sudoers.d/90-caos-live20r >/dev/null
sudo chmod 440 /etc/sudoers.d/90-caos-live20r
sudo /usr/sbin/visudo -c -f /etc/sudoers.d/90-caos-live20r
# 之后随时可免密重装/重放规则：sudo -n /usr/local/sbin/caos-live20r-udev
```

- 生效验证：`ls -l /dev/bus/usb/001/002` 应从 `crw-rw-r-- root root` 变成 **`crw-rw-rw- 1 root users`**；
  `udevadm test /sys/bus/usb/devices/1-2 2>&1 | grep 90-zkfinger` 可看到规则命中。
- 撤销授权：`sudo rm /etc/sudoers.d/90-caos-live20r /usr/local/sbin/caos-live20r-udev`。

**④ 验证采集（命令行）**：

```bash
cd ~/venvs && python3 live20r/demo_live20r.py list          # dev_list count=1, 1b55:0120, live20r=True
cd ~/venvs && python3 live20r/demo_live20r.py capture -o ~/fp.bmp
# 请把手指按在传感器上… → 采集成功：120000 字节 → 图像已保存 → 模板提取成功：1186 字节，质量=100（0~100）
```

> **实测坑 1**：不设 `LD_LIBRARY_PATH` / 未 `ldconfig` 时，`sensorEnumDevices` 静默返回 `-1`（不是 0）。驱动初始化会检查并明确报错；
> `demo_live20r.py` / `capture_one.py` 会自动带 `LD_LIBRARY_PATH` 重执行自己；也可以 `export LIVE20R_LIB_DIR=...` 或 `--lib-dir` 指定库目录。
> **实测坑 2**：节点 `crw-rw-r-- root root` 时 `fp.open(0)` 报「设备被其他进程占用，或当前用户没有 USB 访问权限」——实际就是第 ③ 步没做（写节点 PermissionError 13）。
> **实测坑 3**：SDK 会往 stdout 打一堆 `Check sum data is true!`、`LoadSensorCoreLib...`、`Fingerprint Algorithm Version:11.3` 等调试信息，属正常现象；
> `capture_one.py` 的约定是 **stdout 最后一行才是结果 JSON**，调用方倒序解析。

**⑤ 采集子进程助手（给宿主程序用）**：

```bash
# 输出最后一行 JSON：{"ok": true, "width": 300, "height": 400, "quality": 100, "template_len": 1186, "serial": "1972264802971", ...}
python3 live20r/capture_one.py --raw /tmp/fp.raw --timeout 15
```

### 3.6 在 CaosBioGuard 里的使用步骤

> 2026-12-31 起接入**拔插式采集器架构**：采集器可注册、可选用、可按驱动设置参数，支持多台同时插入；
> 云端 Web 与边缘终端管理台都能设置。完整架构/接口/驱动插件/安全说明见
> [`docs/fingerprint-collectors.md`](fingerprint-collectors.md)。下面是最终用户操作路径。

1. **确认硬件在线并注册/选用**：
   - 树莓派终端管理台 →「参数」页 →「指纹采集器（拔插式）」卡片（自动探测；下拉框选 `[未注册] …` →
     点「选用当前/注册当前设备」；可改驱动参数后「保存参数」；「重新检测」热插拔刷新）；
   - 本机 Web：系统设置 →「常规设置 → 指纹采集器（拔插式）」；云端：设备详情 →「指纹采集器」tab
     （云端经 `/api/device_fingerprint_collectors/<device_id>*` 代理到边缘，要求边缘在线与云边密钥一致）。
   - 已注册设备写入 `edge.ini [Fingerprint]`（最多 16 台）；未选用时自动用第一台在线设备（优先已注册）。
2. **录入指纹**：终端管理台 →「人员与模板」→ 点独立按钮 **「＋ 录入指纹」**（直接以指纹模态打开；
   也可点「更多特征（签名/声纹/NFC）」后在面板顶部「手写签名 / 声纹 / 指纹 / NFC 门禁卡」四个按钮中切到「指纹」）→
   先在指纹区**手型模型**上点顶部「左手 / 右手」并点击对应手指的指尖（左右手各五指共 10 个槽位，默认右手拇指；同一个人可录多根手指，每根手指一条独立模板互不覆盖；绿色=已录入、主题色=当前选中，下方同步显示该人员已录入的手指）→ 点「按压采集指纹」→ 把所选手指按在采集器上（默认等 15 秒，可调 5–30 秒）→ 面板显示缩略图与 SDK 质量分 →
   「录入并保存指纹」。保存前会再用 `FingerprintEngine` 做质量门控（`quality ≥ 0.45`，本机实测 0.94），
   并提取细节点模板；模板与加密原始图像原子入库（`enroll_with_capture`）。建议左右手至少各录一根备用。
3. **启用因子**：终端管理台 →「认证因子配置」→ 勾选「指纹」（当前生效采集器在线时可选；离线/驱动未就绪
   时保持禁用并给出原因）→ 保存策略（`PolicyStore.validate` 放行）。
4. **现场核验**：主屏多因子核验弹窗里出现「指纹」卡片 → 点「按压采集指纹」→ 点「提交指纹核验」→
   把**任意一根已录入的手指**按在采集器上；系统与本人已录入的多根手指模板逐一 1:1 比对，取最高分，任意一根通过即可（旧的无手指槽位模板仍兼容参与比对）。
5. **Web 端现场录入**：浏览器不能直接访问 USB 采集器；Web 管理端「特征管理 → **添加特征 → 指纹**」与「多因子认证策略与特征录入 →
   **指纹现场录入**」页签都会调用**运行该 Web 服务的这台机器**的生效采集器（`POST /api/biometrics/fingerprint/live-capture`）。
   两处都内置可点击手型模型：先切换「左手 / 右手」并点击指尖选中槽位（默认右手拇指，与手型联动并显示该人员已录入的手指），
   采集后预览并提交；若在云端打开而云端没接采集器，会明确提示「无采集器」并改用树莓派本机 Web 或边缘终端。
   「添加特征 → 指纹」也支持导入采集器导出的 500 dpi 灰度图像（PNG/JPG/BMP），同样按手型选中的手指槽位保存（未选择时为默认右手拇指）。

> 引擎口径：`FingerprintEngine` 吃 8 bit 灰度图（300×400 直接可用，实测质量 0.94，提取细节点 876 个，自比 1.0）；
> 它与 ZKFinger SDK 自带的 `BIOKEY_*` 模板是两套模板体系，CaosBioGuard 统一走自己的 `FingerprintEngine` 模板库与同步链路，`live20r` 的 `BIOKEY` 模板只在 `live20r/demo_live20r.py` 演示里使用。

### 3.7 常见故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `lsusb` 看不到 `1b55:0120` | 没插好 / 换了口 / HUB 供电不足 | 换主机自带 USB 口直插；`dmesg` 看是否有枚举日志 |
| `sensorEnumDevices` 返回 `-1`（不是 0） | 库能找到但子库 dlopen 失败 | 用 `capture_one.py`/`demo_live20r.py`（自动带 `LD_LIBRARY_PATH`），或 `LIVE20R_LIB_DIR` 指到 `libs/aarch64`，或 `ldconfig` 收录目录 |
| `fp.open(0)` 报「设备被其他进程占用，或当前用户没有 USB 访问权限」 | 设备节点没权限（`crw-rw-r-- root root`） | 装 udev 规则（§3.5 ③），等 udev 异步处理完再试；节点名随插拔变化，要用 `/dev/bus/usb/BBB/DDD` 现查 |
| `capture` 一直是 `None` / 超时 | 手指没按 / 采集窗模式不对 / 传感器脏污 | 重新按压；`fp.set_parameter(5, 1)` 切流模式（默认 0 探测模式）；擦拭传感器表面 |
| `sensorStatus` 返回 `-99998` | bulk 端点异常 | `fp.reboot()`（`sensorReboot`）后重开 |
| `fp.extract()` 返回 `None` | 图像质量太差 | 换干净手指、按实、重新采集 |
| 能力矩阵里指纹仍显示「未接入实时采集」 | 三条件缺一：驱动库未拷全 / 设备不在位 / 节点无权限 | 看 `probe_fingerprint()` 的 `detail` 与 `fingerprint_live_status()` 文案，逐条对照 §3.5 |
| 多台采集器 | `sensorEnumDevices` 多台；按 USB 序列号区分 | 在 Web/终端「指纹采集器」列表分别注册并选用；驱动按 `usb:<SN>` 传 `--serial` 精确打开指定那台；选用的被拔会严格报错不偷换设备 |
| 选用的采集器显示离线 | 被拔掉 / 序列号变化 / 节点无权限 | 插回原采集器或改选其他；Linux 重装 udev 规则，Windows 看设备状态是否 OK |
| 能力矩阵里指纹不可选但 `lsusb` 有设备 | 三条件缺一：驱动库未拷全 / 设备不在位 / 节点无权限 | 先在「指纹采集器」卡片点「重新检测」，看设备详情与当前生效原因，逐条对照 §3.5 |
| 换一根手指录入却提示「已有更高质量模板，本次未覆盖」 | 手型/下拉框仍停在同一根手指（默认右手拇指），新样本被当成同一槽位覆盖比较 | 在手型模型上切换左右手并点击对应手指指尖（或 Web `#mfaFpSlot` 下拉框）选择另一槽位；左右手五指共 10 槽位，每槽独立保存；已录入手指在面板/页签内查看 |
| Windows 上探测不到 | USB 驱动未装 / 便携 DLL 未放齐 | 管理员运行官方 `ZKFinger_SDK_5.0.0.32_Windows\setup.exe` 装 USB 驱动；DLL 放 `live20r/libs/x86_64/`；见 §3.8 |

### 3.8 Windows 侧接入与拔插式扩展（2026-12-31 新增）

- **Windows 运行库**：官方 ZKFinger SDK 5.0.0.32 Windows x64 的 `libzkfp.dll`（ZKFPM_* 高层接口）、
  `ZKFPCap.dll`、`fpslib.dll`、`zkfpslibLow.dll`、`fppswsk12.dll`、`libiomp5md.dll`、`libsilkid.dll`、
  `libcorrect.dll` 与 `ZKFPSensors\*.dll` 已放到 `live20r/libs/x86_64/`（`.gitignore` 已忽略 `live20r/libs/`）。
  下载直链（中文官网注释直链，5.0.0.32）：`https://zkteco-official.zktecoiot.com/file/20200107/8e903b5d9f3d71569dbaa8d72d6f1161.rar`，
  解压后 `setup.exe` 需管理员运行一次装 USB 驱动与系统运行库（当前开发机无管理员权限，这一步需手动完成）。
- **Windows 代码路径**：`Live20RPortable`（`live20r/zkfinger_live20r.py`）用 `ctypes.WinDLL` 封装 ZKFPM_*；
  `Live20R(lib_dir, backend='auto')` 在 Windows 自动选 `zkfpm`，Linux 仍默认 `cap`（也可选 `zkfpm`）；
  `capture_one.py --backend zkfpm` 可强制使用。`hardware.py` 在 Windows 用 `Get-PnpDevice -PresentOnly`
  匹配 `VID_1B55&PID_0120/0124`，从 InstanceId 末段取序列号，`Status == OK` 才算在线。
- **拔插式架构**：`biometrics/fingerprint_collectors/`（base/registry/zkteco_live20r）；配置写
  `edge.ini [Fingerprint]`；云端经 `web_admin/edge_fingerprint.py` 代理；前端 `fingerprint_collectors.js`
  同时服务常规设置页与设备详情页；终端 `sideUI/terminal/admin.py` 参数页新增指纹采集器卡片。
  第三方采集器只需在 `plugins/fingerprint_collectors/` 放驱动插件（继承 `CollectorDriver`），不提供上传代码接口。
- **验证状态（如实）**：树莓派 Linux 上 ZKFPM_* 全链路与 `capture` 已实测通过；Windows 仅完成 DLL 依赖
  加载验证与代码路径，**未在插有 Live 20R 的 Windows 实机跑完端到端采集**（开发机无设备、无管理员权限）；
  按 §3.8 装驱动后请先跑 `python live20r/capture_one.py --raw fp.raw --timeout 15` 确认，再在界面注册选用。

## 4. 其它外设选型与配对参考

### 4.1 边缘主机

| 选项 | 适用 | 注意 |
|---|---|---|
| 树莓派 5（aarch64，本机当前） | 门禁 / 考勤主控，跑 PySide6 终端 + Web 服务 | ✅ 已实测 Live 20R + CaosBioGuard 终端；USB 口够用时把摄像头、采集器分开直插；注意散热与 27W 以上官方电源 |
| x86 小主机（N100 级及以上） | 多路摄像头 / 本地 AI 推理 | 选带原生 USB-A ×4、千兆网口；x86_64 版 SDK 需 libusb-0.1/1.0 |
| RK3588 / Jetson Orin Nano | NPU 推理 / 多模态 | 确认 Linux 发行版能否跑 PySide6 与 OpenCV；LibreOffice / 浏览器类依赖较重时优先 x86 |

**供电预算**：边缘主机 USB 口总供电 ≥ 500 mA × 外设数（Live 20R 采集中 200 mA、摄像头 200–500 mA、读卡器 ~100 mA、麦克风 ~100 mA）。超了就用带独立供电的有源 HUB，不要用无源 HUB。

### 4.2 摄像头（人脸）

- USB UVC：1080P、宽动态、低照度即可；门禁强逆光选**双目 / 红外补光**；USB 2.0 口即可（UVC 免驱）。
- 树莓派 CSI 摄像头走 `rp1-cfe-csi2`（`hardware.py` 自动合并多通道并剔除 `pispbe-*`、`rpi-hevc-dec` 等 ISP 节点）。
- 摄像头与指纹采集器**不要共用无源 HUB**，避免人脸识别取流时供电波动导致 USB 设备掉线。

### 4.3 麦克风（声纹）

- 16 kHz 及以上采样、USB 免驱或 3.5 mm 麦口；环境噪声大的门口选**指向性麦克风 + 防风棉**。
- 边缘端声纹**只准本机麦克风现场实采**（3 秒左右），无麦时 `FeatureEnrollPanel` 禁用提交并提示；插上后点「重新检测硬件」。
- 配对检查：`arecord -l` / `sounddevice.query_devices()` 能看到输入设备；Web 端可导入 WAV（16 kHz 单声道）。

### 4.4 NFC 读卡器（非生物特征）

| 方案 | 接入方式 | 配对要点 |
|---|---|---|
| USB HID 键盘模式读卡器 | 插 USB 即用，读卡器直接「敲」出卡号 | 免驱；`hardware.py` 自动识别；终端录入页「读卡」按钮触发刷卡绑定 |
| PN532 串口模块 | UART（`/dev/ttyUSB*` 或 `/dev/serial0`） | 按 `config` 指定 NFC 串口；**CH340 通用串口不再误判成指纹仪**（避免抢口） |

卡型：13.56 MHz IC 卡（读 chip UID 做卡号）。NFC 是持有物因子（卡丢 = 失效），建议与人脸/指纹组合成「全部通过」。核验带防重放挑战。

### 4.5 门锁控制（继电器 / 门磁 / 按钮 / 报警 / 电源）

> 详细的继电器协议、Wiegand26 时序与安全规范见 [硬件端设计说明](hardware-design.md) §4–§6。这里列配对要点：

| 部件 | 选型 | 接线 / 配对要点 |
|---|---|---|
| 门锁 | 磁力锁 / 电插锁 / 阴极锁 | 按消防要求选断电开锁或断电上锁；**不允许电锁直接接主机 GPIO** |
| 继电器 | 带光耦隔离的串口/USB 继电器板 | `[Hardware] mode=serial`、`serial_port=/dev/ttyUSB0`、`baudrate=9600`、`open_command=A0 01 01 A2`、`close_command=A0 01 00 A1`（支持 `A0 01 02`/`A00102`/`0xA0,0x01` 三种写法）；脉冲宽度 `unlock_duration=3` 秒 |
| 门磁 | 常开/常闭干接点 | 接继电器板输入口，用于判断门是否真的闭合（长时间未关报警） |
| 出门按钮 | 干接点按钮 | 内部人员出门直接触发解锁并记录事件，软件不可阻断 |
| 声光报警器 | 12V 有源报警器 | 经继电器通道驱动，`alarm_duration=30` 秒 |
| 电源 | 独立 12V/24V 锁控电源 | 主机与锁电分开设计、共地按现场规范；继电器光耦隔离 + 感性负载续流 |

**`[Hardware]` 配置示例**（`conf.ini` 或系统设置页）：

```ini
[Hardware]
enabled=true
mode=simulator            ; 无硬件时用内存仿真器（开发/演示）；真机改 serial
serial_port=/dev/ttyUSB0  ; 继电器板串口（Linux）或 COM3（Windows）
baudrate=9600
open_command=A0 01 01 A2
close_command=A0 01 00 A1
unlock_duration=3
alarm_duration=30
reader_protocol=wiegand26
lock_name=door-lock
; fingerprint_port=/dev/ttyUSB1   ; 仅串口指纹模组用；USB 的 Live 20R 自动探测，无需配置
```

### 4.6 签名输入（无需专用硬件）

鼠标 / 触摸屏 / 触控板 / 触控笔任一即可，按输入通道（`mouse`/`touchpad`/`touch`/`pen`）各自建基准库；手机触屏默认 `touch`，桌面默认 `mouse`。选配数位板（压感）时端到端接入另做验证。

### 4.7 建议的 USB 拓扑（接线示意）

```text
边缘主机（树莓派 5 / x86 小主机）
├─ USB-A 口1 ── ZKTeco Live 20R 指纹采集器（USB 2.0 HS，5V/200mA）      ← 直插，免 HUB
├─ USB-A 口2 ── UVC 人脸摄像头（1080P 宽动态）
├─ USB-A 口3 ── USB 麦克风（或 3.5mm 麦口）
├─ USB-A 口4 ── USB HID 键盘读卡器 / PN532 串口模块（UART）
└─ (USB 转串口) ── 光耦隔离继电器板 ──┬── 电锁（独立 12V 电源）
                                      ├── 门磁（干接点）
                                      ├── 出门按钮（干接点）
                                      └── 声光报警器（12V）
```

## 5. 现场装配 / 配对检查清单

- [ ] 设备按 §4.7 直插主机 USB 口（采集器、摄像头别共用无源 HUB）；记录每台设备序列号与位置。
- [ ] 树莓派/Linux：确认当前用户在 `users` 组、`dialout` 组（串口设备）；装好 `90-zkfinger.rules` 后 `ls -l /dev/bus/usb/BBB/DDD` 为 `crw-rw-rw- root users`。
- [ ] 重启后规则仍生效：`sudo udevadm test /sys/bus/usb/devices/1-2` 命中 `90-zkfinger.rules`；插拔后节点名（`001/002`）可能变，但权限规则按 VID/PID 自动套用。
- [ ] `python3 live20r/demo_live20r.py list` 能看到 1 台 `1b55:0120`。
- [ ] `python3 live20r/capture_one.py --raw /tmp/fp.raw --timeout 15` 返回 `ok:true` 且 `/tmp/fp.raw` 为 120000 字节。
- [ ] 终端管理台硬件卡片：指纹显示「ZKTeco Live20R」+ 序列号 + 可读写；摄像头/麦克风/签名/继电器/门磁逐项与实物一致。
- [ ] 终端管理台 →「录入认证特征与 NFC 卡」→ 指纹现场按压 3 次以上检查可重复性（换手指 / 干湿手指试一下误识与拒识）。
- [ ] 「认证因子配置」勾指纹保存成功（不在线时会被禁用，这是防锁死保护，不是 bug）。
- [ ] 多因子核验弹窗现场核验一次通过 + 一次拒识；门锁继电器脉冲、门磁、出门按钮、报警器联动各测一次。
- [ ] 断电重启后：服务自启、设备自动识别、权限规则生效、上一次录入的模板可用。
- [ ] 完成隐私告知与单独同意；原始指纹图像与模板均走加密存储（见 §7）。

## 6. 实测记录（2026-12-31，树莓派 5）

| 项目 | 结果 |
|---|---|
| 主机 | 树莓派 5，aarch64 Debian 13（trixie），内核 `6.12.75+rpt-rpi-2712`，Python 3.13.5 |
| 设备 | `Bus 001 Device 002: ID 1b55:0120 ZKTeco Inc. Live20R`，`dmesg`: `new high-speed USB device`（USB 2.0） |
| 设备信息 | 序列号 `1972264802971`，固件 `777`，产品名 `Live20R`，厂商 `ZKTeco Inc.`，speed `480` |
| SDK 枚举 | `enum_devices()` = 1 台（`vid=0x1b55 pid=0x0120 bus=1 addr=2 live20r=True`） |
| 打开 | `sensorOpen` 成功：300×400，`sensorStatus=0` |
| 采集 | `120000` 字节（300×400×1，8bit 灰度），保存 BMP 成功，图像纹路清晰 |
| 模板 | `extract` = `1186` 字节（≤2048），SDK 质量 `100/100` |
| CaosBioGuard 指纹引擎 | `quality.score=0.94`（passed），细节点 876 个，自比 1.0 |
| 权限 | udev 命中：`/etc/udev/rules.d/90-zkfinger.rules:1 GROUP 100 / MODE 0666` → 节点 `crw-rw-rw- 1 root users` |
| 能力矩阵 | `fingerprint`：`hardware_ok=True`，`edge_live_enroll.supported=True`，`edge_live_verify.supported=True`（Live 20R 在线时） |
| ZKFPM_*（libzkfp.so） | 树莓派同一设备上实测：`Init=0`、`GetDeviceCount=1`、`OpenDevice` 成功、`GetCaptureParamsEx=300×400`、序列号/固件读取成功、`ExtractFromImage`/`MatchFinger`/`DBAdd`/`DBIdentify` 全部通 |
| Windows 便携 DLL | x64 13 个 DLL 依赖齐全，`ctypes.WinDLL(libzkfp.dll)` 可加载；本机未插设备且无管理员权限运行官方 `setup.exe`，`ZKFPM_Init` 返回 -1（预期），**真机端到端待确认** |
| 拔插式架构 | 本地回归：新增 `tests/test_fingerprint_collectors.py` 5 项 + 既有 `test_live20r_integration.py`/`test_edge_hw_and_enroll_guard.py` 全过；树莓派部署后经 API 验证（见 §9 部署记录/commit） |

## 7. 合规与生物特征数据安全

- 指纹图像与模板属于**敏感个人信息**：录入前需告知用途并取得**单独同意**（见 [同意与 PIA](consent-and-pia.md)）。
- CaosBioGuard 的指纹模板与原始采集图像均加密存储（`BioTemplateStore` / `CaptureRepository`，Fernet key 独立配置），不会明文落盘；同步链路不传原始图像。
- **不要把真实指纹样本图提交进 Git 仓库**（本仓库的预览图仅放临时目录，未入库）。
- SDK 的 `BIOKEY_DB_*` 内存库只存在于进程内存，退出即释放；正式模板必须走 `biometrics/store.py` 加密存储链路。
- 采集器面板属于现场可控设备：采集完成后可由 `FingerprintCapturePanel.clear()` 清空预览；离开管理台页面自动清理。

## 8. 参考链接

- ZKTeco Live 20R 规格书（High Speed USB 2.0 / USB Type A / 5V 200mA / 500dpi / 300×400）：<https://d1agmp9y4cki1i.cloudfront.net/files/20240723/Live20R.pdf>
- 熵基官网下载中心（ZKFinger SDK For Linux / Windows）：<https://www.zkteco.com/en/download_center>
- 社区 Python 包 pyzkfp（兼容列表不含 Live20R，依赖 .NET，仅作对照）：<https://github.com/aqasemi/pyzkfp>
- 本机开发包：《ZKFinger SDK For Linux 接口开发手册》（`指纹仪开发包/doc/ZKFinger SDK.pdf`），`demo/QT` 下的 `fpsensor.h` / `zkfinger10.cpp` 是 ctypes 封装直接参照的原型
- 本仓库驱动与 demo：[`live20r/README.md`](../live20r/README.md)
- 拔插式指纹采集器架构、驱动插件开发、Web/终端/边缘 API 与安全审查：[`docs/fingerprint-collectors.md`](fingerprint-collectors.md)
