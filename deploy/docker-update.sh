#!/usr/bin/env bash
# 服务器端更新脚本：由 GitHub Actions 或运维手动执行。
# 前提：服务器已 docker login ghcr.io；.env 已配置 CAOS_WEB_IMAGE。
set -euo pipefail

cd "$(dirname "$0")/.."

COMPOSE="${COMPOSE:-docker compose}"
SERVICE="${1:-web}"

echo "[deploy] pull ${SERVICE}"
${COMPOSE} pull "${SERVICE}"
echo "[deploy] up ${SERVICE}"
${COMPOSE} up -d --remove-orphans "${SERVICE}"
echo "[deploy] health"
${COMPOSE} ps "${SERVICE}"
