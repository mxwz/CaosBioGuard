# 树莓派一体化部署

[**简体中文**](README.md) | [**English**](README_en.md)

一台 Pi 同时跑**端侧生产界面**（`sideUI.terminal`，默认）与 Web 管理后台（`web_admin`），
存储走本地 SQLite，不依赖 MySQL / R2。Windows / Ubuntu / Debian 用的是同一份
`deploy/launch.py` 与 `deploy/install.py`，只有系统依赖的装法不同。

## 一键部署

```bash
# 注意：模型走 Git LFS，先 git lfs install。若从 Gitee 免费仓库拉代码，LFS 拉模型会报 denied，需另从 GitHub LFS 拉或拷贝 models/ 目录（见主 README「快速开始」）
git clone https://github.com/mxwz/CaosBioGuard.git ~/venvs && cd ~/venvs
bash deploy/install.sh --deps       # 建 venv（aarch64 自动 --system-site-packages）+ apt 依赖 + pip 依赖 + 自检
bash deploy/install.sh --autostart  # 可选：用官方 autostart.py 开启开机自启
```

Windows 上等价命令：

```bat
deploy\install.cmd --deps
deploy\install.cmd --autostart
```

`deploy/install.py` 做四件事，可反复执行：建运行期目录、生成/补齐 `edge.ini` 与 `cloud.ini`（**不创建也不读已废弃的 `config.ini`**）、检查依赖与模型（能识别 131 字节 Git LFS 指针并报失败；纯云端 `services=cloud` 不强求 `PySide6`）、按需写自启项。
PySide6 在 aarch64 没有 pip 轮子，所以首次必须带 `--deps` 让脚本以 `--system-site-packages` 建 venv 并安装 `python3-pyside6.qtwidgets`；若使用 CSI 摄像头而系统未预装 `python3-picamera2`，先执行 `sudo apt install -y python3-picamera2`。

## 启动 / 停止

```bash
bash deploy/pi/run_all.sh     # 有图形会话自动 xcb 上屏，无屏则 offscreen
bash deploy/pi/stop_all.sh
```

也可以直接调统一启动器（三平台一致，日常推荐 `start.py` 先预检再启动）：

```bash
.venv/bin/python deploy/start.py --check      # 配置预检（校验角色与配置一致性，不检查端口占用）
.venv/bin/python deploy/start.py              # 预检通过后按 services 启动（推荐）
.venv/bin/python deploy/launch.py              # 按 [Deployment] services 与 [UI] app 起 UI + 后台
.venv/bin/python deploy/launch.py --ui kiosk   # 临时切回演示工作台
.venv/bin/python deploy/launch.py --ui web     # 只起后台
```

管理后台：`http://<设备IP>:6100/`（`web_admin.app` 通过 Waitress 固定监听 `0.0.0.0`；端口由 `cloud.ini` 的 `[WebAdmin] port` 决定、默认 6100）。局域网内其它电脑用浏览器做人脸/声纹登录时需安全上下文（HTTPS 或本机 localhost）：存在 `dd/tls/cert.pem` 与 `key.pem` 时可用 `deploy/https_proxy.py` 走 `https://<设备IP>:8443`（开启 labwc 自启时会自动一并拉起）。

### 纯边缘接入远程云端（一云多边）

在 `edge.ini` 中配置：`[Deployment] services = edge`、`[Cloud] enabled = true`、`[Sync] endpoint = https://<云端地址>/api/sync/events`、`secret = <与云端完全一致的 Sync.secret>`、`device_id = <全网唯一设备号，勿用默认 caos-terminal-01>`，并把 `[Deployment] services` 同步写进 `cloud.ini`（同机两份 ini 的 `services` 保持一致）。启动后到云端后台「设备管理」（`/device_management`）审批该设备；下发命令拉取/回执要求已审批设备 Ed25519 私钥签名。

### 生物特征安全底线（与源码同步强制）

声纹认证必须朗读随机数字口令（`voice_challenge`），禁止自由朗读声纹作为认证因子；边缘端声纹录入与核验只接受麦克风实采，**严禁导入 WAV 文件**（WAV 导入仅 Web 云端录入可用）；NFC 只能作为 `all` 组合中的辅助因子，不能单独放行或放进 `any`。麦克风/扬声器尚未接入时，声纹硬件探测如实返回不可用，不可用软件导入绕过。

## 开机自启

设置里可选，也可以命令行开关：

```bash
.venv/bin/python autostart.py status|enable|disable
```

自动选方式：Windows 用户在“启动”文件夹放 `.cmd`；树莓派 labwc 写
`~/.config/labwc/autostart` 标记块；GNOME 等桌面写 `~/.config/autostart/*.desktop`；
无桌面的服务器退化到 `systemctl --user` + linger。全部只动当前用户目录，删文件即卸载。

## 退出

退出终端需要管理员口令或管理员人脸校验。

## 摄像头

`[Camera]` 段缺省即自动适配：

```ini
[Camera]
backend = auto     ; auto | usb | csi | gstreamer
index = 0
width = 1280
height = 720
color = auto       ; auto | bgr | rgb | gray
fourcc = MJPG
```

- **USB/UVC**：OpenCV + V4L2（Linux）/ DirectShow（Windows）；打开后必须真读到一帧才算可用，
  所以插拔导致 `/dev/videoN` 编号漂移也能自己找到。
- **CSI 排线摄像头**：走 picamera2，优先申请 `BGR888`（零转换），拿不到才退回 `RGB888` 并反通道，
  避免“蓝脸”串色。CSI 初始化约 2 秒，UI 会等首帧再决定是否切演示流。
- **树莓派上的 `/dev/video*` 大多是 ISP 虚拟节点**（`rp1-cfe-*`、`pispbe-*`、`rpi-hevc-dec`），
  已按 sysfs 名称排除，不会被误当成摄像头；`color=auto` 会把灰度摄像头自动认成 `gray`。
- 状态栏会显示实际后端/通道/分辨率/节点（如 `csi · BGR · 1280x720 · picamera2 BGR888`），
  现场排障不用猜接的是哪个口。

## 注意

- 无头（offscreen）运行时没有可视输出，只验证采集/推理链路；接屏用 `xcb` 或 Wayland。
- 没有可用摄像头时自动切内置演示流（那层扫描线/人形是演示装饰，生产界面没有）。
- 日志：`logs/launcher.log`、`logs/web_admin.log`；`Failed to initialize MySQL` 在单机模式下可忽略。
  每次 `run_all.sh` 启动前会按 5MB × 3 份轮转 `logs/*.log`（`CAOS_LOG_MAX_BYTES`、`CAOS_LOG_KEEP` 可调）。
- 识别帧率：`[Kiosk] infer_fps`，`0` 表示每帧都跑（默认）；可在终端管理台「参数 → 识别帧率」
  切到 15/10/5/3 fps 降低 CPU，保存后立即生效，无需重启。
