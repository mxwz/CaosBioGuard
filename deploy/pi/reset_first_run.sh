#!/usr/bin/env bash
# 重置「首次启动」状态：下一次启动会重新弹出布局选择向导。
# 只改 [Terminal] layout_chosen / layout，不动人脸库、通行记录、管理员口令。
#
#   bash deploy/pi/reset_first_run.sh          # 只重置
#   bash deploy/pi/reset_first_run.sh --restart # 重置并立刻重启 UI
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

"$PY" - "$ROOT/config.ini" <<'PY'
import configparser
import shutil
import sys
import time

path = sys.argv[1]
shutil.copyfile(path, f'{path}.bak.{time.strftime("%Y%m%d-%H%M%S")}')
parser = configparser.ConfigParser()
parser.read(path, encoding='utf-8')
if 'Terminal' not in parser:
    parser['Terminal'] = {}
parser['Terminal']['layout_chosen'] = '0'
parser['Terminal']['layout'] = 'auto'
parser['Terminal']['layout_chooser_timeout'] = '60'
with open(path, 'w', encoding='utf-8') as fh:
    parser.write(fh)
print('[reset] 已重置首启布局选择；下次启动会弹向导（60 秒后自动用推荐布局）')
PY

if [ "${1:-}" = "--restart" ]; then
  bash "$ROOT/deploy/pi/stop_all.sh" >/dev/null 2>&1 || true
  sleep 2
  bash "$ROOT/deploy/pi/run_all.sh"
  echo "[reset] 已重启，屏幕应先出现「首次启动 · 选择屏幕布局」"
fi
