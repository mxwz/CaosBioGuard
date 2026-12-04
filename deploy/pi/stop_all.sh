#!/usr/bin/env bash
# 停止一体化运行（UI + Web 后台）。
# 用 [x] 括号技巧，避免 pkill -f 把执行本脚本的 shell 自己匹配掉。
set -uo pipefail

kill_pattern() {
  local pattern="$1" label="$2"
  if pkill -f "$pattern" 2>/dev/null; then
    echo "[$label] 已停止"
  fi
}

kill_pattern "[d]eploy/launch.py" "launch"
# 兼容旧脚本直接起的两个进程
kill_pattern "[s]ideUI.terminal" "terminal"
kill_pattern "[s]ideUI.kiosk.app" "kiosk"
kill_pattern "[w]eb_admin.app" "web_admin"
