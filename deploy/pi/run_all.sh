#!/usr/bin/env bash
# 树莓派一体化启动：同一个 venv 里跑边缘 Kiosk + Web 管理后台。
# 用法：bash deploy/pi/run_all.sh
#   CAOS_QT_PLATFORM=xcb|wayland|offscreen  强制指定 Qt 后端
#   FLASK_PORT=6100                         后台端口
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "缺少虚拟环境：$PY（先按 docs/run-modes.md 建 venv）" >&2; exit 1; }

mkdir -p logs sideUI/dd sideUI/face_images dd web_admin/uploads

PORT="${FLASK_PORT:-6100}"

# 有本地图形会话（XWayland/Xorg）就上屏，否则无头运行，保证能起来
if [ -n "${CAOS_QT_PLATFORM:-}" ]; then
  QT_PLATFORM="$CAOS_QT_PLATFORM"
elif [ -S /tmp/.X11-unix/X0 ] || [ -n "${DISPLAY:-}" ]; then
  QT_PLATFORM="xcb"
  export DISPLAY="${DISPLAY:-:0}"
  [ -f "$HOME/.Xauthority" ] && export XAUTHORITY="$HOME/.Xauthority"
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
else
  QT_PLATFORM="offscreen"
fi

start_web() {
  if pgrep -f "python -m web_admin.app" >/dev/null; then
    echo "[web] 已在运行，跳过"
    return
  fi
  FLASK_ENV="${FLASK_ENV:-production}" FLASK_PORT="$PORT" \
    setsid nohup "$PY" -m web_admin.app > logs/web_admin.log 2>&1 < /dev/null &
  echo $! > logs/web_admin.pid
  echo "[web] 已启动 pid=$! 端口=$PORT"
}

start_kiosk() {
  if pgrep -f "python -m sideUI.kiosk.app" >/dev/null; then
    echo "[kiosk] 已在运行，跳过"
    return
  fi
  QT_QPA_PLATFORM="$QT_PLATFORM" \
    setsid nohup "$PY" -m sideUI.kiosk.app > logs/kiosk.log 2>&1 < /dev/null &
  echo $! > logs/kiosk.pid
  echo "[kiosk] 已启动 pid=$! 平台=$QT_PLATFORM"
}

start_web
sleep 2
start_kiosk

IP="$(hostname -I | awk '{print $1}')"
echo
echo "管理后台：http://${IP}:${PORT}/"
echo "日志：$ROOT/logs/web_admin.log  $ROOT/logs/kiosk.log"
