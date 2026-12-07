#!/usr/bin/env bash
# 手动唤醒：清掉崩溃熔断标记，停掉残留进程，再按正常入口拉起整栈。
# 用法：bash deploy/pi/wake.sh
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

rm -f dd/launcher_blocked.json
echo "[wake] 已清除熔断标记"

bash deploy/pi/stop_all.sh >/dev/null 2>&1 || true
sleep 1

export DISPLAY="${DISPLAY:-:0}"
export XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"
export QT_IM_MODULE="${QT_IM_MODULE:-fcitx}"
export GTK_IM_MODULE="${GTK_IM_MODULE:-fcitx}"
export XMODIFIERS="${XMODIFIERS:-@im=fcitx}"

setsid nohup bash deploy/pi/run_all.sh >> logs/run_all.log 2>&1 < /dev/null &
sleep 2
echo "[wake] 已重新拉起；查看 logs/launcher.log 与 logs/web_admin.log"
