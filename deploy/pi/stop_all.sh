#!/usr/bin/env bash
# 停止树莓派一体化运行的两个进程。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

for name in kiosk web_admin; do
  pid_file="$ROOT/logs/$name.pid"
  if [ -f "$pid_file" ]; then
    pid="$(cat "$pid_file")"
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" && echo "[$name] 已停止 pid=$pid"
    fi
    rm -f "$pid_file"
  fi
done

# pid 文件丢失时按进程名兜底
pkill -f "python -m sideUI.kiosk.app" 2>/dev/null && echo "[kiosk] 已按进程名停止" || true
pkill -f "python -m web_admin.app" 2>/dev/null && echo "[web] 已按进程名停止" || true
