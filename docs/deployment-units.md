# 端侧 UI 版本与运行时边界

[**简体中文**](deployment-units.md) | [**English**](deployment-units_en.md)

> 部署拓扑、服务组合、文件结构和四种部署场景，以 [`deployment-modes.md`](deployment-modes.md) 为准。本文只讲端侧 Qt UI 的两个版本，以及它们和后台的边界。

---

## 1. 端侧 UI：生产版与演示版

端侧 Qt 界面有两套，**默认只启动生产版**。浏览器管理后台是两边共享的；端侧“参数”页各自实现，所以功能会不同步。

### 1.1 生产版 `terminal`（默认）

- 路径：`sideUI/terminal/`
- 定位：门禁/考勤生产端，流程窄、启动快、退出干净。
- 默认配置：`[UI] app = terminal`，或启动时不带 `--ui` 参数。
- 管理页能力较新，例如摄像头「机位」下拉、实时预览、应用即生效。
- 建议：所有生产设备只用这一套。

启动：

```bash
cd /home/pi/venvs
DISPLAY=:0 XAUTHORITY=/home/pi/.Xauthority \
  setsid nohup python deploy/launch.py >> logs/launcher.log 2>&1 < /dev/null &
```

### 1.2 演示版 `kiosk`（Legacy）

- 路径：`sideUI/kiosk/`
- 定位：早期树莓派门禁 Demo，带 PIN 解锁、布局选择、多模态工作台交互。
- 摄像头：**默认 `[Kiosk] camera_mode = demo`**，即开机直接播内置动画、不打开任何真实设备；
  参数页可点「检测机位」枚举真实机位，但下拉第一项固定是「演示（内置动画）」且默认选中。
  另一个「切换（仅本次运行）」按钮只重启本进程采集线程、**不写 `edge.ini`/`cloud.ini`**。
  云端「应用机位」下发真实机位时会把 `camera_mode` 置 `live` 并立即切换（持久意图）。
- 对外通道与 `terminal` 相同：启动后也发 `dd/live/active.jpg`（云端只读预览）并起
  `dd/live/ipc.json` 的本机 IPC。所以云端「应用机位」对两版都生效、都有确定回执；
  演示模式只写 `active.json` 的 `mode: demo`、不写图，云端据此显示“演示中”，
  不会把动画当成真实画面。
- 现状：**兼容保留，不再新增功能**。新功能只做在 `terminal`，避免两套界面继续漂移。

临时启动：

```bash
python deploy/launch.py --ui kiosk
```

或在 `edge.ini` 中改（若 `node_config_path()` 只读 `edge.ini` 时以此为准；同机如保留 `cloud.ini` 请勿制造角色混乱）：

```ini
[UI]
app = kiosk
```

改完重启 `launch.py` 生效。生产环境不建议这样配置。

### 1.3 两套 UI 的边界

- 两套 UI 共用同一套后端、数据库、同步协议和模型，不是两个产品。
- 端侧“参数”页不共享代码，所以会出现“新版有、旧版没有”的情况。
- 后续策略：`kiosk` 只修安全问题，不再补功能；需要长期使用的设备统一迁到 `terminal`。
- 如果确实要保留 `kiosk`，应把设备参数抽成共享组件，或改为只读，避免同一个配置两处写。

---

## 2. 进程边界

`launch.py` 是父进程，业务上是两个独立进程：

- A：Qt 终端 UI（仅 `edge` 服务启动）。
- B：Web 后台（`cloud` 和 `edge` 都需要；`edge` 的 B 负责本地库，`cloud` 的 B 负责全局库）。

`services=cloud` 只起 B；`services=edge` 起 A + B；`services=cloud,edge` 起 A + B，云端角色由本机 B 兼任。

`--no-web` 只起 A，属于无头诊断，不是生产形态。

---

## 3. 地址与网络

- `[Sync] endpoint` 支持 IP 和域名：`http://192.168.1.20:6100/...`、`https://guard.example.com/...` 均可。
- 公网建议用域名 + TLS；直接用公网 IP 配 HTTPS 会遇到证书 SAN 不匹配，通常需要反代或域名。
- 内网可信环境可以用 HTTP；跨公网必须 HTTPS + HMAC。
- 同步方向是边缘主动外连云端；但摄像头快照/应用目前是云端主动连边缘，需要云端能路由到边缘
  （公网 IP 或内网穿透）。
- 机位切换没有离线降级：边缘后台必须拿到端侧 UI 的本机 IPC 才执行。端侧界面不在线时
  接口返回 409、配置不改，云端界面提示“端侧界面未在线，应用被拒绝”。

---

## 4. 对象存储的定位

- 存人脸图片、证件照、抓拍原图，供后台展示、重新注册、跨终端共享和灾备。
- 不是识别链路的运行时依赖：断网或桶不可达时，边缘仍用本地特征向量识别、开门。
- 同一时间只允许一个 active 桶；换桶走“预配置 → 拷贝 → 校验 → 翻转”，不要与部署调整同时做。
- 单机同机部署可以不配桶，图片落本地目录。

---

## 5. 变更记录

- 2026-12-07：部署拓扑内容迁到 `deployment-modes.md`；本文只保留 `terminal` / `kiosk` 的定位、切换方式和运行时边界。
