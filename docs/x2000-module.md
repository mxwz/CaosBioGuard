# X2000 人脸 / 掌静脉模组接入说明（独立模块）

[**简体中文**](x2000-module.md) | [**English**](x2000-module_en.md)

> 适用于：树莓派 / 工控机通过 UART 连接西图之光 X2000 模组
> 代码：`x2000/`　|　插件清单：`plugins/available/x2000_face_palm/`
> 协议依据：《X2000 人脸识别模组通信协议 V1.0》

## 1. 模块边界

X2000 是**自带算法、在模组内部完成 1:N 比对**的硬件，不向主控导出特征模板。
因此它不作为 `biometrics` 的「模板型 SDK」接入，而是一个独立的**设备级识别模块**：

- 不启用时，项目其它链路（摄像头人脸、考勤、同步）零影响；
- 启用时，通过 `X2000Service` 提供鉴权、录入、用户管理、抓图与事件回调；
- 识别通过后可联动 `HardwareManager.unlock()` 开门，也可只回调上层做考勤。

```
┌────────────────────────────────────────────┐
│ sideUI / 脚本 / 第三方进程                  │
└───────────────┬────────────────────────────┘
                │ X2000Service（业务：鉴权/录入/用户/事件）
┌───────────────▼────────────────────────────┐
│ X2000Device（常驻收帧、命令串行、自动重连） │
├────────────────────────────────────────────┤
│ x2000.transport / frame / constants         │
└───────────────┬────────────────────────────┘
                │ pyserial 115200 8N1
             X2000 模组
```

## 2. 目录

```text
x2000/
  config.py     # [X2000] 配置解析（X2000Settings）
  events.py     # 事件与结果数据结构（X2000Event / VerifyOutcome / EnrollOutcome）
  device.py     # 常驻设备会话：收帧线程、NOTE/IMAGE 分发、命令串行、重连
  service.py    # 业务服务：鉴权、录入、用户管理、抓图、开门联动
  ui_bridge.py  # 终端桥接：face_state→引导文案、VerifyOutcome→标准结果（无 Qt）
  adapter.py    # 插件适配器（VendorAdapter，能力 identify / user_manage）
  client.py     # 原有脚本式客户端，CLI 调试继续使用
  transport.py  # 串口帧收发
  frame.py      # 组包 / 拆包 / XOR 校验
  constants.py  # 协议常量
  __main__.py   # python -m x2000 调试工具

sideUI/terminal/
  x2000_source.py  # QThread 识别源：常驻 VERIFY，输出引导/状态/FaceResult

plugins/available/x2000_face_palm/
  plugin.toml   # 插件清单：modalities=face,palmprint；permissions=serial
  adapter.py    # 插件入口 Plugin(X2000DeviceAdapter)
```

## 3. 配置

在端侧实际生效的配置文件 `edge.ini`（纯边缘读 `edge.ini`；已废弃的 `config.ini` 不读）中新增 `[X2000]` 段：

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `false` | 是否启用该模块（由上层读取，模块本身不强绑） |
| `port` | 空 | 串口，如 `/dev/serial0`、`/dev/ttyUSB0`、`COM3`；留空按平台默认 |
| `baudrate` | `115200` | 波特率，必须与模组一致 |
| `encoding` | `utf-8` | 用户名编码；老固件可改 `gbk` |
| `verify_mode` | `0` | 0 标准人脸；1 掌静脉；2 虹膜；4 二维码；8 人脸+掌静脉 |
| `verify_timeout` | `10` | 解锁超时（秒，1~255） |
| `enroll_timeout` | `30` | 单次录入超时（秒） |
| `auto_unlock` | `0` | 识别成功后是否自动调用硬件开门 |
| `unlock_seconds` | `3` | 开门脉冲时长 |
| `auto_reconnect` | `1` | 串口掉线后是否自动重连 |
| `reconnect_interval` | `5` | 重连间隔（秒） |
| `serial_timeout` | `1.0` | 串口单次读写超时 |
| `ready_timeout` | `3.0` | 上电 READY 等待时间 |
| `log_events` | `1` | 是否把设备事件写入 debug 日志 |

`X2000Settings` 同时兼容 `SerialPort`、`Baud`、`reconnect_seconds` 等写法，键名大小写与连字符不敏感。

## 4. 单独验证（不需要改 UI）

```bash
# 自检：串口、模块状态、软件版本、已注册用户数
python -m x2000 --port /dev/serial0 doctor

# 常驻监听：实时打印人脸位置/姿态与连接状态，用来调安装角度
python -m x2000 --port /dev/serial0 watch --seconds 60

# 原有脚本命令继续可用
python -m x2000 --port /dev/serial0 version
python -m x2000 --port /dev/serial0 enroll-palm --name 张三
python -m x2000 --port /dev/serial0 verify --timeout 10
python -m x2000 --port /dev/serial0 list
```

树莓派 5 使用板载 UART 时：`/boot/firmware/config.txt` 加 `enable_uart=1`，
`raspi-config` 关闭 serial login shell、启用 serial hardware，设备为 `/dev/serial0`；
当前用户加入 `dialout` 组。接线要点：

- 模组供电 5~9V（典型 5V / 316mA），UART 为 3.3V TTL，可与 Pi 的 GPIO14/15 直连；
- X2000 与 Pi 必须共地，TX/RX 交叉（模组 TX → Pi RX，模组 RX → Pi TX）；
- 5V TTL 或 RS232 必须加电平转换，不要直接接 Pi 的 3.3V GPIO。

### 4.1 猫眼 USB（UVC）说明

X2000 是「人脸 + 掌静脉 + 猫眼」三合一模组：

- **UART**：识别与控制通道，本模块全部能力都走这里；
- **USB（UVC）**：猫眼视频通道，独立于识别协议。

当前猫眼 USB 未接入不影响人脸 / 掌静脉的录入与解锁。后续接入后，可把它当作一路
UVC 摄像头交给 `sideUI` 的 `[Camera]` 配置使用（OpenCV / V4L2），再考虑可视对讲；
它不参与本模块的鉴权协议，也不需要新增串口配置。

## 5. 代码接入

### 5.1 最小接入（独立进程或 sideUI）

```python
from x2000 import X2000Service
from x2000.config import X2000Settings

service = X2000Service(
    X2000Settings.from_config(config),      # 读 [X2000]
    hardware=self.hardware,                 # 可选：HardwareManager
    on_granted=lambda outcome: print('放行', outcome.user_name),
)
service.add_listener(lambda ev: print(ev.kind, ev.data))
service.start(wait_ready=True)

outcome = service.authenticate(timeout=10, mode=0)
if outcome.success:
    ...  # 记考勤 / 播报 / 写事件库

service.stop()
```

`X2000Service` 只依赖配置、串口和可选的 `hardware.unlock()`，不导入项目数据库与 UI，
因此在 `sideUI/terminal`、`sideUI/kiosk`、独立脚本、甚至别的项目里都能直接复用。

### 5.2 事件

| 事件 | 说明 |
|---|---|
| `device.connected` / `device.disconnected` | 串口连接状态变化 |
| `device.ready` | 模组上电初始化完成 |
| `device.face_state` | 识别/录入过程中的人脸位置、偏转、状态（引导用户调整） |
| `device.eye_state` | 闭眼模式下的睁闭眼状态 |
| `verify.result` | 一次鉴权结果（成功/失败原因/用户/耗时） |
| `enroll.result` | 一次录入结果（方向、user_id、失败原因） |
| `access.granted` | 识别成功并准备放行 |

`face_state.data` 示例：

```json
{"state": 0, "state_name": "人脸正常", "left": 120, "top": 80,
 "right": 340, "bottom": 300, "yaw": 2, "pitch": -1, "roll": 0}
```

### 5.3 插件方式

项目插件体系只接受 `VendorAdapter` 子类。X2000 插件声明：

- `modalities = ["face", "palmprint"]`
- `capabilities = ["detect", "identify", "user_manage"]`
- `permissions = ["serial"]`
- `template_export = False`

启用时 `PluginManager` 会调用 `check_available()`（实际打开串口、查询状态与版本）；
串口不可用则插件保持禁用并记录原因。需要调用时：

```python
adapter = plugin_manager.load_adapter('xitu3d.x2000.facepalm')
print(adapter.identify(timeout=10))
```

`extract()` 会抛出 `NotImplementedError`，这是刻意设计：避免把 X2000 误接进
「提模板 → 本地库比对」的链路。

### 5.4 与摄像头人脸的关系

- 两套识别可并行存在：摄像头链路负责持续视频与人脸框展示，X2000 负责硬件级
  人脸 / 掌静脉确认；
- 终端默认仍是摄像头识别；把 `[Terminal] recognize_source` 设为 `x2000` 后，
  终端改用模组做唯一识别源，不再启动 `CameraWorker` / `InferenceWorker`；
- 如需双因子，可把 X2000 的 `user_name` 与摄像头识别结果做主体一致性校验，或使用
  `biometrics.fusion` 对两路结果做策略融合；
- X2000 的 `user_id` 是模组内部编号，建议在业务侧建立「模组 user_id ↔ 项目 subject」
  映射表，不要直接当项目主键。

### 5.5 终端 / Kiosk 界面（无视频帧）

X2000 的采集与比对都在模组内部完成，**主机没有 BGR 帧**。终端为此增加了一个
识别源开关，而不是硬把模组塞进 `CameraWorker`：

```ini
[Terminal]
recognize_source = x2000   ; camera（默认）| x2000
```

```ini
[X2000]
enabled = true
port = /dev/serial0
verify_mode = 0            ; 0 人脸；1 掌静脉；8 人脸+掌静脉
```

启动后终端仍然是原来那套识别界面，只是：

- 不再打开 USB/CSI 摄像头，也不会回退演示流；
- 画面区域显示模组状态（未连接 / 在线）与距离/位置引导；
- `device.face_state` 实时转成「请靠近一点」「掌静脉已就位」等提示；
- `verify.result` 转成 `FaceResult`，复用现有的门禁/考勤、事件入库、开门与冷却；
- 掌静脉成功时事件 `modality='palmprint'`，人脸成功时为 `face`；
- 管理台仍可进入改配置，但「机位」页不会启动摄像头；X2000 录入请用
  `python -m x2000 enroll-face/enroll-palm` 或管理台后续的模组页。

实现位置：`sideUI/terminal/x2000_source.py`（QThread 识别源）与
`x2000/ui_bridge.py`（纯数据/文案映射，可离线测试）。

界面预览（无视频帧，模组在线 + 识别通过）：

![X2000 终端空闲](screenshots/terminal/21-x2000-stage-idle.png)

![X2000 终端识别通过](screenshots/terminal/22-x2000-stage-pass.png)

注意：终端不会调用 `service.capture()` 去取模组抓拍图。猫眼 USB（UVC）未接入时
没有视频流，界面上也不应出现「视频流未连接 · 请检查摄像头」这类误导文案。

## 6. 失败与降级

| 现象 | 处理 |
|---|---|
| 串口打不开 / 权限不足 | 检查端口、`dialout` 组、是否被其它进程占用；`doctor` 会给出原因 |
| 一直连不上 | `auto_reconnect=1` 会按 `reconnect_interval` 重试，UI 应显示「模组离线」 |
| 识别超时 | 返回 `MR_FAILED4_TIMEOUT`，引导用户重新对准；检查 `verify_timeout` |
| 活体失败 / 掌静脉失败 | 返回对应结果码，UI 提示调整姿势或改用其它模态 |
| 帧校验错误 | 多为电平/线缆干扰，设备层会重同步并继续，不拆连接 |
| 门锁联动失败 | `service` 发 `device.error` 事件，业务侧记录并降级为仅识别 |

## 7. 测试

```bash
pytest tests/test_x2000_device.py -q
```

测试不依赖真实硬件：用脚本化串口替身验证组包、请求应答、NOTE 分发、超时、
掉线重连、鉴权解析、硬件联动与插件边界。
