#!/usr/bin/env bash
# 启动前轮转日志，避免旧 Traceback 长期堆在同一文件里误导排查。
# 默认单文件 5MB，保留 3 份（.1/.2/.3）；可用环境变量覆盖：
#   CAOS_LOG_MAX_BYTES=10485760  CAOS_LOG_KEEP=5  bash deploy/pi/run_all.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LOG_DIR="${1:-$ROOT/logs}"
MAX_BYTES="${CAOS_LOG_MAX_BYTES:-5242880}"
KEEP="${CAOS_LOG_KEEP:-3}"

[ -d "$LOG_DIR" ] || exit 0

shopt -s nullglob
for f in "$LOG_DIR"/*.log; do
  size="$(stat -c%s "$f" 2>/dev/null || echo 0)"
  [ "$size" -ge "$MAX_BYTES" ] || continue
  i=$((KEEP - 1))
  while [ "$i" -ge 1 ]; do
    [ -f "$f.$i" ] && mv -f "$f.$i" "$f.$((i + 1))"
    i=$((i - 1))
  done
  mv -f "$f" "$f.1"
  : > "$f"
  echo "[logs] 已轮转 $f（${size} 字节）"
done
