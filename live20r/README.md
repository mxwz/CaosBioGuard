# Live 20R 指纹采集器 Python 接入（ZKFinger 10.0 / Linux SDK）

## 先说结论

- 官方**没有 Python SDK**。你桌面上的开发包是 **ZKFinger SDK For Linux（ZKFinger 10.0）**：
  C 头文件 + Linux `.so`（x86_64 / x86 / aarch64 / arm32 / mips64）+ C++/Java/QT demo + 接口手册。
  Python 用标准库 `ctypes` 直接调它的 C ABI 即可 —— 本目录已封装好，无第三方依赖。
- 这份包**只有 Linux `.so`，没有 Windows DLL**：树莓派（aarch64）可直接用；要在 Windows 上跑，
  需到熵基官网下载中心取 **ZKFinger SDK Windows**（含 dll 与 C#/Java demo）。
- Live 20R 是 **USB 2.0 设备**（规格书：High Speed USB 2.0，兼容 USB 1.1，Type-A，5V 200mA）。
  插 USB 3.0 的 A 口完全兼容，会按 USB 2.0 协商速率；直插原生口、别用无源 HUB 即可。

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

- `biometrics/fingerprint_capture.py`：采集桥。`capture_fingerprint(timeout=15)` 起子进程 `live20r/capture_one.py`
  （子进程自己设置 `LD_LIBRARY_PATH` 再 exec 自己，主进程无需改 ldconfig，SDK 崩溃也隔离在子进程），
  stdout 最后一行 JSON → 读 RAW → 还原 `numpy uint8 (400, 300)` 灰度图；`driver_status()` 检查库是否齐全；
  `fingerprint_live_support()` 综合「驱动就绪 + ZKTeco 设备在线 + USB 节点可读写」。
- `biometrics/hardware.py::probe_fingerprint()`：Linux 读 sysfs 识别 `1b55:0120/0124`（纯 USB，不占串口），
  `fingerprint_live_status()` 供能力矩阵 / 策略校验 / 界面共用；`modality_capability_report()` 仅在实时可用时把指纹标为
  `edge_live_enroll/verify.supported=True`。
- `sideUI/terminal/mfa_widgets.py`：`FeatureEnrollPanel`（录入）与 `MfaSessionDialog`（核验）的 `FingerprintCapturePanel`
  现场按压采集控件（缩略图 + SDK 质量分），采集结果交 `biometrics/engines/fingerprint.py` 的 `FingerprintEngine`。
- 正式模板走 `biometrics/store.py` 的加密存储与同步链路；本目录的 `extract()` / `BIOKEY_*` 模板只在 demo 中使用。
- 完整选型、部署、排障与实测记录见 [`docs/hardware-selection-and-pairing.md`](../docs/hardware-selection-and-pairing.md)。

## 单帧采集助手（`capture_one.py`，供宿主程序子进程调用）

```bash
python3 live20r/capture_one.py --raw /tmp/fp.raw --timeout 15 [--index 0] [--lib-dir DIR]
# stdout 最后一行：{"ok": true, "width": 300, "height": 400, "quality": 100, "template_len": 1186,
#                    "serial": "1972264802971", "firmware": 777, "error": ""}
# 失败：{"ok": false, ..., "error": "等待 15 秒未检测到手指（请把手指按在采集器上再试）"}，退出码 1
```

## Windows 用户看这里

本包的 `.so` 不能用于 Windows。Windows 需另取 **ZKFinger SDK Windows**（官网下载中心 / 采购渠道），
内含 `libzkfpcap.dll` 等 DLL 与 C#/Java demo；本模块预留了 `Live20R(lib_dir=..., cap_lib=..., alg_lib=...)`
与 `XUSBDevice` 的 Windows 结构体分支，但**尚未在 Windows 实机验证**。
社区包 `pyzkfp`（GitHub: aqasemi/pyzkfp）封装的是官方 Windows SDK 的 C# 接口，官方兼容列表只写了
SLK20R / ZK9500 / ZK6500 / ZK8500R，没有单列 Live20R，且依赖 .NET，不建议作为主路径。
