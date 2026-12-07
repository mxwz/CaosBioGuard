#!/usr/bin/env bash
# Linux 一键部署：建 venv → 装依赖 → 自检 → 可选开机自启。
# 支持 Debian/Ubuntu 及其衍生版；其他发行版先手动装系统库，再运行本脚本。
# 用法：
#   bash deploy/install.sh             # 部署 + 自检
#   bash deploy/install.sh --deps      # 顺便装系统/Python 依赖（首次部署用）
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

ARCH="$(uname -m)"
SITE_ARGS=()

if [ "$DO_DEPS" = "1" ]; then
  if command -v apt-get >/dev/null 2>&1; then
    echo "[apt] 安装系统依赖（需要 sudo）"
    sudo apt-get update -qq
    sudo apt-get install -y --no-install-recommends \
      python3-venv git-lfs \
      libgl1 libegl1 libxkbcommon-x11-0 libxcb-cursor0 libglib2.0-0 libdbus-1-3 \
      libportaudio2 libasound2 build-essential python3-dev
    # aarch64（树莓派等）优先用发行版 PySide6，避免 pip 没有轮子；
    # x86_64 直接用 pip 安装，避免依赖旧发行版里不存在的包名。
    if { [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; } \
       && apt-cache show python3-pyside6.qtwidgets >/dev/null 2>&1; then
      echo "[apt] aarch64：安装 python3-pyside6.qtwidgets，venv 使用系统包"
      sudo apt-get install -y --no-install-recommends python3-pyside6.qtwidgets
      SITE_ARGS=(--system-site-packages)
    fi
  else
    echo "[apt] 非 Debian/Ubuntu，跳过系统依赖安装；请先按文档装好 libGL/libxkbcommon/ALSA。"
  fi
fi

if [ ! -x "$ROOT/.venv/bin/python" ]; then
  echo "[venv] 创建 $ROOT/.venv ${SITE_ARGS[*]:-}"
  python3 -m venv "${SITE_ARGS[@]}" "$ROOT/.venv"
fi
PY="$ROOT/.venv/bin/python"

if [ "$DO_DEPS" = "1" ]; then
  "$PY" "$ROOT/deploy/install.py" --install-deps "${PASSTHRU[@]}"
else
  "$PY" "$ROOT/deploy/install.py" "${PASSTHRU[@]}"
fi
