# Live 20R 指纹采集器 Python 接入（ZKFinger 10.0，Linux + Windows）

## 先说结论

- 官方**没有 Python SDK**。你桌面上的开发包是 **ZKFinger SDK For Linux（ZKFinger 10.0）**：
  C 头文件 + Linux `.so`（x86_64 / x86 / aarch64 / arm32 / mips64）+ C++/Java/QT demo + 接口手册。
  Python 用标准库 `ctypes` 直接调它的 C ABI 即可 —— 本目录已封装好，无第三方依赖。
- **Windows 侧也已接入**：本目录 `zkfinger_live20r.py` 的 `Live20RPortable` 封装了官方 Windows
  `libzkfp.dll` 的 `ZKFPM_*` 高层接口（`Init/OpenDevice/AcquireFingerprintImage/ExtractFromImage/...`），
  `Live20R(...)` 工厂函数会按平台自动选后端（Windows→`zkfpm`，Linux→`cap`，Linux 也可指定 `zkfpm`）。
  Windows 运行库在 `live20r/libs/x86_64/`（不入 git，需按下面「Windows 部署」准备）。
- Live 20R 是 **USB 2.0 设备**（规格书：High Speed USB 2.0，兼容 USB 1.1，Type-A，5V 200mA）。
  插 USB 3.0 的 A 口完全兼容，会按 USB 2.0 协商速率；直插原生口、别用无源 HUB 即可。
- 多台 Live 20R/Live 10R 同时插入时：通过 USB 序列号（Linux sysfs / Windows PnP InstanceId 末段）
  定位设备，`capture_one.py --serial <SN>` 精确选中指定采集器；无序列号时退回 `--index N`。
- 在 CaosBioGuard 里由**拔插式采集器架构**统一管理（注册/选用/参数/多设备区分），详见
  [`docs/fingerprint-collectors.md`](../docs/fingerprint-collectors.md)。

## 包内动态库对应关系（`libs/<arch>/`）

| 库 | 作用 |
|---|---|
| `libzkfpcap.so` | **采集接口** `sensorEnumDevices / sensorOpen / sensorCapture / sensorGetParameter / sensorStatus / sensorReboot ...`（手册 4.1）；运行时按文件名再 dlopen `libsilkidcap.so`（Live10R/Live20R）、`libidfprcap.so`、`libzkfpmodulecap.so` |
| `libzkfinger10.so` | **算法接口** `BIOKEY_INIT_SIMPLE / BIOKEY_EXTRACT_GRAYSCALEDATA / BIOKEY_VERIFY / BIOKEY_GENTEMPLATE / BIOKEY_DB_ADD / BIOKEY_IDENTIFYTEMP ...`（手册 4.2）；依赖 `libzkalg12.so`、`libzksensorcore.so` |
| `libzkfp.so` | 旧版 `ZKFPM_*` 兼容接口（`demo/C++`、`demo/Java` 用），NEEDED `libzkfinger10.so` |
| `libsilkidcap.so / libidfprcap.so / libzkfpmodulecap.so / libzksensorcore.so` | 采集器驱动/通讯核心，不用直接调 |
| `x86_64` 的 `libusb-0.1.so.4`、`libusb-1.0.so.0.1.0` | 仅 x86_64 版需要（aarch64 版未链接 libusb） |

设备标识：`VID=0x1B55`；`PID=0x0120`（Live20R）/ `0x0124`（Live10R）。
图像规格：**500 dpi、300×400、8bit 灰度 RAW**（`sensorCapture` 返回 top-down 的 `w*h` 字节）。

### Windows x64 运行库（`libs/x86_64/`，来自官方 ZKFinger SDK 5.0.0.32）

| DLL | 作用 |
|---|---|
| `libzkfp.dll` | **ZKFPM_\* 高层接口**（`ZKFPM_Init/GetDeviceCount/OpenDevice/AcquireFingerprintImage/ExtractFromImage/MatchFinger/DB*`），`Live20RPortable` 调它 |
| `ZKFPCap.dll`、`fpslib.dll` | 采集封装与取像引擎（`libzkfp.dll` 运行时依赖） |
| `zkfpslibLow.dll`、`fppswsk12.dll`、`libiomp5md.dll` | 低层图像/算法库与 OpenMP 运行时（`fpslib.dll` 按需 LoadLibrary） |
| `libsilkid.dll`、`libcorrect.dll` | 辅助库 |
| `ZKFPSensors\\*.dll` | 传感器驱动族（`libzkfp.dll` 间接加载） |

> 构建/部署时先把这些 DLL 放到 `live20r/libs/x86_64/`（本机已就位）。`Live20RPortable`
> 会用 `os.add_dll_directory(lib_dir)` + PATH + 按依赖顺序预加载，不污染系统目录。
> 官方 `setup.exe` 安装包仍建议以管理员运行一次：它会注册 **USB 驱动**（PnP 才能识别 Live 20R）
> 并把系统级运行库装到 System32；便携目录方案与官方安装可以共存。

## 部署到树莓派（aarch64，Debian 13 + Python 3.13，已实测库加载）

```bash
# 1) 拷库（也可以直接放到本目录 live20r/libs/aarch64/，让默认路径命中）
sudo mkdir -p /usr/local/lib/zkfinger
sudo cp <开发包>/libs/aarch64/*.so /usr/local/lib/zkfinger/

# 2) 非 root 用户访问 USB：装 udev 规则后重插设备
sudo cp <开发包>/udev/90-zkfinger.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger

# 3) 让动态链接器能找到库（二选一）
echo /usr/local/lib/zkfinger | sudo tee /etc/ld.so.conf.d/zkfinger.conf && sudo ldconfig
# 或：export LD_LIBRARY_PATH=/usr/local/lib/zkfinger:$LD_LIBRARY_PATH（写进 systemd/autostart 的环境里）

# 4) 确认设备在线，然后跑 demo
lsusb | grep -i 1b55          # 应看到 1b55:0120
python3 live20r/demo_live20r.py --lib-dir /usr/local/lib/zkfinger list
```

> **实测坑（已在树莓派验证）**：不设 `LD_LIBRARY_PATH`/`ldconfig` 时，`CDLL("libzkfpcap.so")`
> 本身不报错，但 `sensorEnumDevices` 会静默返回 `-1`（库里按裸文件名 dlopen 子库失败）。
> 驱动在初始化时会检查并给出提示；demo 会自动带 `LD_LIBRARY_PATH` 重执行自己。
> 也可以设置环境变量 `LIVE20R_LIB_DIR` 省掉每次 `--lib-dir`。

## 命令行演示（`demo_live20r.py`）

```bash
python3 live20r/demo_live20r.py --lib-dir /usr/local/lib/zkfinger list
python3 live20r/demo_live20r.py --lib-dir /usr/local/lib/zkfinger capture -o fp.bmp [--raw fp.raw] [--template t.bin]
python3 live20r/demo_live20r.py --lib-dir /usr/local/lib/zkfinger enroll --id 1 -d ./templates
python3 live20r/demo_live20r.py --lib-dir /usr/local/lib/zkfinger identify -d ./templates
python3 live20r/demo_live20r.py --lib-dir /usr/local/lib/zkfinger verify a.bin b.bin
```

- `capture`：等手指按下 → 存灰度 BMP（8bit，500dpi）→ 提模板 → 打印质量（0~100）。
- `enroll`：按 3 次同一根手指（每次与第 1 次 `BIOKEY_VERIFY` ≥ 50 才算）→ `BIOKEY_GENTEMPLATE` 合成
  → `BIOKEY_DB_ADD` → 存 `<id>.bin`（≤2048 字节）。
- `identify`：把目录里 `<id>.bin` 全部载入内存库 → 采一帧 → `BIOKEY_IDENTIFYTEMP`（参考阈值 70）。
- `verify`：1:1 比对两个模板文件（0~1000 分，≥50 视为同一手指；手册要求先 `sensorOpen` 才能初始化算法）。

## 在 Python 代码里用

```python
from live20r import Live20R

with Live20R("/usr/local/lib/zkfinger") as fp:   # 或 Live20R() 走 LIVE20R_LIB_DIR / live20r/libs/<arch>
    fp.open(0)                                   # sensorOpen -> sensorGetParameter -> BIOKEY_INIT_SIMPLE
    print(fp.width, fp.height, fp.serial_number())     # 300 400 <sn>
    img = fp.wait_capture(timeout=15)            # bytes(300*400) 灰度 RAW；超时 None
    tpl = fp.extract(img)                        # <=2048 字节；失败 None
    print(len(tpl), fp.quality())                # 模板长度、质量 0~100
    print(fp.verify(tpl, other_tpl))             # 1:1 分数 0~1000
    fp.db_add(1, tpl)                            # 1:N 内存库（TID 必须 >0）
    print(fp.identify(tpl))                      # (tid, score) 或 None
```

`Live20R` 已封装：`enum_devices / open / close / capture / wait_capture / extract / quality /
verify / gen_template / db_add / db_del / db_clear / db_count / identify / serial_number /
firmware_version / status / reboot / set_parameter`。

## SDK 调用流程（手册 + QT demo `ZKFingerDemo` 一致）

1. `sensorEnumDevices(devList, 16)` → 设备数（0 表示没插设备，负数才是错）
2. `sensorOpen(&dev)` → 句柄
3. `sensorGetParameter(h, 1)` 宽 / `(h, 2)` 高 → 300 / 400；`sensorGetParameterEx(h, 1103, buf, &len)` 序列号；
   `sensorGetParameter(h, 202)` 固件号
4. `sensorCapture(h, buf, w*h)` → `>0` 为取像成功的数据长度
5. `BIOKEY_INIT_SIMPLE(0, w, h, NULL)` → 算法句柄（**必须在 sensorOpen 成功之后**）
6. `BIOKEY_EXTRACT_GRAYSCALEDATA(hAlg, img, w, h, tpl, 2048, 0)` → `>0` 模板长度
7. 比对/登记：`BIOKEY_VERIFY`（0~1000，阈值 50）、`BIOKEY_GENTEMPLATE(3 张)`、
   `BIOKEY_DB_ADD(tid>0, len, tpl)`、`BIOKEY_IDENTIFYTEMP`（参考阈值 70）

补充：
- `sensorStatus(h)`：`0` 正常；`-99998` = bulk 端点异常，`sensorReboot(h)`（`fp.reboot()`）后重用。
- `sensorSetParameter(h, 5, 0/1)`：取像模式，0=探测模式（默认），1=流模式。
- 算法内存库**只在进程内存里**，`BIOKEY_DB_CLEAR` / `BIOKEY_CLOSE` / 进程退出即释放 →
  登记模板要自己落库保存（CaosBioGuard 里应走 `biometrics/store.py` 的加密存储链路）。
- 未插设备时 `sensorEnumDevices` 返回 0 是正常现象（0 台设备）。

## 与 CaosBioGuard 的衔接（已接入）

- **拔插式采集器架构** `biometrics/fingerprint_collectors/`：
  - `base.py`：驱动/设备/参数 schema 基类（参数白名单 + 范围钳制）；
  - `registry.py`：读 `edge.ini [Fingerprint]` 的 `collectors`/`selected`，负责探测、注册（≤16 台）、
    启用/选用/删除、多设备区分（设备 key 优先 USB 序列号）；选用的设备离线时**严格报错不偷换设备**；
  - `zkteco_live20r.py`：内置 ZKTeco Live 20R/Live 10R 驱动（`driver_id=zkteco_live20r`），
    参数：`timeout_sec`（5–30 秒）、`capture_mode`（`0` 探测/`1` 流）、`device_index`（无序列号兜底 0–7）；
  - 第三方采集器：在 `plugins/fingerprint_collectors/`（或 `custom_plugins/...`）放一个 `.py`，
    提供 `register(registry)` 或 `DRIVERS=[...]`，继承 `CollectorDriver` 即可，不需要改业务代码。
- `biometrics/fingerprint_capture.py`：采集桥。`capture_fingerprint(timeout=15)` 先
  `registry.resolve_active(force=True)` 找到当前选用的采集器，再调对应驱动的 `capture()`；
  默认驱动仍起子进程 `live20r/capture_one.py`（SDK 崩溃/卡死隔离在子进程；Linux 下子进程自己设
  `LD_LIBRARY_PATH` 再 exec 自己，主进程无需改 ldconfig）。`driver_status()` 按平台检查库是否齐全
  （Windows 查 `libzkfp.dll/ZKFPCap.dll/fpslib.dll/zkfpslibLow.dll/fppswsk12.dll/libiomp5md.dll`）。
  `fingerprint_live_support()` 先看注册表当前生效采集器（第三方驱动也可用），无设备时回退
  `probe_fingerprint` 给出精确原因。
- `biometrics/hardware.py::probe_fingerprint()`：Linux 读 sysfs 识别 `1b55:0120/0124`，Windows 走 PnP
  `VID_1B55&PID_0120/0124`；并兜底读取注册表里其他驱动当前生效的采集器。`fingerprint_live_status()`
  供能力矩阵 / 策略校验 / 界面共用；`modality_capability_report()` 仅在实时可用时把指纹标为
  `edge_live_enroll/verify.supported=True`。
- **Web 管理端（云端/本机）与终端管理台**都能管理采集器：
  - 本机常规设置页「指纹采集器（拔插式）」→ `/api/local_fingerprint_collectors*`；
  - 设备详情页「指纹采集器」tab → `/api/device_fingerprint_collectors/<device_id>*`（云端代理到边缘）；
  - 边缘蓝图 `web_admin/edge_fingerprint.py`：`GET /api/edge/fingerprint/collectors` 与
    `POST .../collectors/{register|update|select|remove}`（全部要求云边 HMAC/Bearer 鉴权）；
  - 终端管理台「参数」页「指纹采集器（拔插式）」卡片（QThread 后台探测，支持重新检测、注册、
    选用/取消、按驱动 schema 动态渲染参数编辑并保存）。
- `sideUI/terminal/mfa_widgets.py`：`FeatureEnrollPanel`（录入）与 `MfaSessionDialog`（核验）的
  `FingerprintCapturePanel` 现场按压采集控件（缩略图 + SDK 质量分），采集结果交
  `biometrics/engines/fingerprint.py` 的 `FingerprintEngine`。
- 正式模板走 `biometrics/store.py` 的加密存储与同步链路；本目录的 `extract()` / `BIOKEY_*` 模板只在 demo 中使用。
- 完整选型、部署、排障与实测记录见 [`docs/hardware-selection-and-pairing.md`](../docs/hardware-selection-and-pairing.md)；
  拔插式采集器架构、驱动开发、云端/边缘接口与安全说明见 [`docs/fingerprint-collectors.md`](../docs/fingerprint-collectors.md)。

## 单帧采集助手（`capture_one.py`，供宿主程序子进程调用）

```bash
# Linux（cap 后端，默认）
python3 live20r/capture_one.py --raw /tmp/fp.raw --timeout 15 [--serial SN] [--index 0] [--mode 0|1] [--lib-dir DIR]
# Windows（自动 zkfpm 后端）或 Linux 想走 ZKFPM 接口时：
python live20r/capture_one.py --raw fp.raw --timeout 15 --backend zkfpm [--serial SN] [--mode 1]
# stdout 最后一行：{"ok": true, "width": 300, "height": 400, "quality": 100, "template_len": 1186,
#                    "serial": "1972264802971", "firmware": 777, "error": ""}
# 失败：{"ok": false, ..., "error": "等待 15 秒未检测到手指（请把手指按在采集器上再试）"}，退出码 1
```

- 多台设备：`--serial <SN>` 优先（Windows 从 PnP InstanceId 末段取 SN，Linux 从 sysfs `serial`）；
  Linux 还可 `--bus B --addr D` 按 USB 总线地址定位；都没有时退回 `--index N`。
- `--mode 0` 是默认探测模式（不传 `--mode` 等价），`--mode 1` 流模式。
- 模板提取失败（`tpl` 为空）不再误报 `ok:true`，会返回 `ok:false` 并在 `error` 提示重新按压。

## Windows 部署（x64，便携 DLL 目录方案）

1. 以管理员身份运行官方 `ZKFinger_SDK_5.0.0.32_Windows\\setup.exe` 一次（注册 USB 驱动与系统运行库；
   当前开发机无管理员权限，这一步需你在 Windows 上手动完成）。
2. 把 x64 运行库复制到 `live20r/libs/x86_64/`（`libzkfp.dll`、`ZKFPCap.dll`、`fpslib.dll`、
   `zkfpslibLow.dll`、`fppswsk12.dll`、`libiomp5md.dll`、`libsilkid.dll`、`libcorrect.dll` 及
   `ZKFPSensors/` 下 5 个 DLL）。`live20r/libs/` 已加入 `.gitignore`，不随仓库分发。
3. 插入 Live 20R（USB 2.0/3.0 口均可），确认「设备管理器 → 生物识别设备」里
   `VID_1B55&PID_0120` 状态为 OK；跑 `python live20r/capture_one.py --raw fp.raw --timeout 15` 验证。
4. 国内官网中文下载中心直链（2026-12 实测可下，5.0.0.32）：
   `https://zkteco-official.zktecoiot.com/file/20200107/8e903b5d9f3d71569dbaa8d72d6f1161.rar`
   （官网英文会员下载需要 Silver+ 登录；中文站注释里的直链无需登录）。

> **验证状态如实说明**：Windows 便携 DLL 已在本机完成 `LoadLibrary` 依赖加载验证；ZKFPM_* 全链路
> 已在树莓派 Linux 上实测通过（Init/Open/GetCaptureParamsEx/ExtractFromImage/MatchFinger/DB*）；
> 当前开发机未插 Live 20R 且无管理员权限运行官方安装器，因此 **Windows 真机端到端采集尚未实测**，
> 需按上面第 1–3 步在插有采集器的 Windows 上确认一次。Linux 树莓派为已实测生产路径。
