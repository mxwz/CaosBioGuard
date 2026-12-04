#!/usr/bin/env bash
# Linux / Debian / Ubuntu / 树莓派 一键部署：建 venv → 装依赖 → 自检 → 可选开机自启。
# 用法：
#   bash deploy/install.sh             # 部署 + 自检
#   bash deploy/install.sh --deps      # 顺便装 Python 依赖（首次部署用）
#   bash deploy/install.sh --autostart # 部署并开启开机自启
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

DO_DEPS=0
PASSTHRU=()
for arg in "$@"; do
  case "$arg" in
    --deps) DO_DEPS=1 ;;
    *) PASSTHRU+=("$arg") ;;
  esac
done

if [ ! -x "$ROOT/.venv/bin/python" ]; then
  echo "[venv] 创建 $ROOT/.venv（--system-site-packages，树莓派 PySide6 走 apt 包）"
  python3 -m venv --system-site-packages "$ROOT/.venv"
fi
PY="$ROOT/.venv/bin/python"

if [ "$DO_DEPS" = "1" ]; then
  echo "[apt] 安装系统依赖（需要 sudo）"
  sudo apt-get update -qq
  sudo apt-get install -y --no-install-recommends \
    python3-venv python3-pyside6.qtwidgets git-lfs \
    libgl1 libegl1 libxkbcommon-x11-0 libxcb-cursor0 libglib2.0-0 libdbus-1-3 \
    build-essential python3-dev
fi

if [ "$DO_DEPS" = "1" ]; then
  "$PY" "$ROOT/deploy/install.py" --install-deps "${PASSTHRU[@]}"
else
  "$PY" "$ROOT/deploy/install.py" "${PASSTHRU[@]}"
fi
