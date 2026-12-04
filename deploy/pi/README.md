# 树莓派一体化部署

目标：一台 Pi 同时跑边缘 Kiosk（`sideUI.kiosk`）和 Web 管理后台（`web_admin`），
存储走本地 SQLite，不依赖 MySQL / R2。

## 前置

- 64 位 Raspberry Pi OS / Debian 13（trixie），Python 3.13
- 系统包：`git-lfs python3-venv python3-pyside6.qtwidgets libgl1 libegl1 libxkbcommon-x11-0 libxcb-cursor0 build-essential python3-dev`
- 仓库部署密钥（read-only deploy key 即可）或本地拷贝

## 首次部署

```bash
sudo apt-get install -y --no-install-recommends \
  git-lfs python3-venv python3-pyside6.qtwidgets \
  libgl1 libegl1 libxkbcommon-x11-0 libxcb-cursor0 build-essential python3-dev

git clone <repo> ~/venvs && cd ~/venvs
# PySide6 用系统包（aarch64 没有 pip 轮子），因此 venv 要继承系统 site-packages
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements/requirements-edge.txt
.venv/bin/pip install -r requirements/requirements-web.txt
# insightface 会拉一个非 headless 的 opencv，和 headless 版冲突，装完卸掉
.venv/bin/pip uninstall -y opencv-python
```

运行期目录不入库，先建好：

```bash
mkdir -p sideUI/dd sideUI/face_images dd web_admin/uploads logs
```

`config.ini` 也不入库，至少要有：

```ini
[Deployment]
operation_mode = online
network_scope = lan
topology = integrated

[WebAdmin]
host = 0.0.0.0
port = 6100

[Security]
flask_secret_key = <64位hex>
```

`web_admin/app.py` 里服务端固定绑 `0.0.0.0`，`[WebAdmin] host` 只影响展示与
`get_cloud_endpoint`；真正对外可达还要求防火墙放行 6100。

## 启动 / 停止

```bash
bash deploy/pi/run_all.sh     # 后台 + Kiosk，默认 QT_QPA_PLATFORM=offscreen
bash deploy/pi/stop_all.sh
```

接屏调试时用真实显示后端：

```bash
CAOS_QT_PLATFORM=xcb bash deploy/pi/run_all.sh
```

## 注意

- 无头（offscreen）运行时 Kiosk 没有可视输出，只验证采集/推理链路；接屏要 `xcb` 或 Wayland。
- 没有摄像头时 Kiosk 自动切内置演示流，CPU 会跑满，属正常现象。
- 日志在 `logs/kiosk.log`、`logs/web_admin.log`；`Failed to initialize MySQL` 在单机模式下可忽略。
