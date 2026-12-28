#!/usr/bin/env bash
# 树莓派/Linux 一体化启动：一个入口拉起 Web 后台 + 端侧 UI（默认生产端 terminal）。
# 用法：bash deploy/pi/run_all.sh
#   CAOS_QT_PLATFORM=xcb|wayland|offscreen  强制 Qt 后端
#   FLASK_PORT=6100                         后台端口
#   CAOS_UI=kiosk|terminal                  临时切换 UI
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "缺少虚拟环境：$PY（先按 docs/run-modes.md 建 venv）" >&2; exit 1; }

mkdir -p logs sideUI/dd sideUI/face_images dd web_admin/uploads

# 启动前轮转日志：旧堆栈不和新日志挤在同一文件里（默认 5MB × 3 份）
bash "$ROOT/deploy/pi/rotate_logs.sh" "$ROOT/logs" || true

# 输出到 logs/launcher.log 是重定向文件，默认块缓冲会导致实时日志滞后数 KB
export PYTHONUNBUFFERED=1

# 有本地图形会话（XWayland/Xorg）就上屏，否则无头运行，保证能起来
if [ -n "${CAOS_QT_PLATFORM:-}" ]; then
  export QT_QPA_PLATFORM="$CAOS_QT_PLATFORM"
elif [ -S /tmp/.X11-unix/X0 ] || [ -n "${DISPLAY:-}" ]; then
  export QT_QPA_PLATFORM="xcb"
  export DISPLAY="${DISPLAY:-:0}"
  [ -f "$HOME/.Xauthority" ] && export XAUTHORITY="$HOME/.Xauthority"
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  # 中文输入法：从 SSH 拉起 Qt 时必须显式带 fcitx 的 IM 模块，否则输入框只能打英文
  export GTK_IM_MODULE=fcitx
  export QT_IM_MODULE=fcitx
  export XMODIFIERS="@im=fcitx"
  pgrep -x fcitx >/dev/null 2>&1 || (setsid fcitx -d >/dev/null 2>&1 &)
else
  export QT_QPA_PLATFORM="offscreen"
fi

if pgrep -f "[d]eploy/launch.py" >/dev/null; then
  echo "[launch] 已在运行，跳过"
else
  if [ -n "${CAOS_UI:-}" ]; then
    setsid nohup "$PY" "$ROOT/deploy/launch.py" --ui "$CAOS_UI" \
      >> logs/launcher.log 2>&1 < /dev/null &
  else
    setsid nohup "$PY" "$ROOT/deploy/launch.py" >> logs/launcher.log 2>&1 < /dev/null &
  fi
  echo "[launch] 已启动 pid=$! 平台=${QT_QPA_PLATFORM}"
fi

IP="$(hostname -I | awk '{print $1}')"
PORT="${FLASK_PORT:-6100}"
echo
echo "管理后台：http://${IP}:${PORT}/"
echo "日志：$ROOT/logs/launcher.log  $ROOT/logs/web_admin.log"
