# 树莓派一体化部署

[**简体中文**](README.md) | [**English**](README_en.md)

一台 Pi 同时跑**端侧生产界面**（`sideUI.terminal`，默认）与 Web 管理后台（`web_admin`），
存储走本地 SQLite，不依赖 MySQL / R2。Windows / Ubuntu / Debian 用的是同一份
`deploy/launch.py` 与 `deploy/install.py`，只有系统依赖的装法不同。

## 一键部署

```bash
git clone <repo> ~/venvs && cd ~/venvs
bash deploy/install.sh --deps       # 建 venv + apt 依赖 + pip 依赖 + 自检
bash deploy/install.sh --autostart  # 顺带写入开机自启
```

Windows 上等价命令：

```bat
deploy\install.cmd --deps
deploy\install.cmd --autostart
```

`deploy/install.py` 做四件事，可反复执行：建运行期目录、补 `config.ini` 缺失段
（`[UI]/[Camera]/[Startup]/[WebAdmin]/[Security]`）、检查依赖与模型、按需写自启项。
PySide6 在 aarch64 没有 pip 轮子，所以 venv 必须 `--system-site-packages` + `apt python3-pyside6.qtwidgets`。

## 启动 / 停止

```bash
bash deploy/pi/run_all.sh     # 有图形会话自动 xcb 上屏，无屏则 offscreen
bash deploy/pi/stop_all.sh
```

也可以直接调统一启动器（三平台一致）：

```bash
.venv/bin/python deploy/launch.py              # 按 [UI] app 起 UI + 后台
.venv/bin/python deploy/launch.py --ui kiosk   # 临时切回演示工作台
.venv/bin/python deploy/launch.py --ui web     # 只起后台
```

管理后台：`http://<设备IP>:6100/`（服务端固定绑 `0.0.0.0`，`[WebAdmin] host` 只影响展示）。

## 开机自启

设置里可选，也可以命令行开关：

```bash
.venv/bin/python autostart.py status|enable|disable
```

自动选方式：Windows 用户在“启动”文件夹放 `.cmd`；树莓派 labwc 写
`~/.config/labwc/autostart` 标记块；GNOME 等桌面写 `~/.config/autostart/*.desktop`；
无桌面的服务器退化到 `systemctl --user` + linger。全部只动当前用户目录，删文件即卸载。

## 退出

- **Ctrl+Q**（大小写均可）立即退出，不需要管理员口令，用于忘记口令时兜底；
- 右下角圆形“退出”热区**长按 3 秒**同样强制退出（带进度环，防误触）；
- 管理台内退出仍按管理员口令/人脸校验。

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
