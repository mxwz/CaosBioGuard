#!/usr/bin/env bash
# 停止一体化运行（UI + Web 后台）。
set -euo pipefail

pkill -f "deploy/launch.py" 2>/dev/null && echo "[launch] 已停止" || true
# 兼容旧脚本直接起的两个进程
pkill -f "python -m sideUI.terminal" 2>/dev/null && echo "[terminal] 已停止" || true
pkill -f "python -m sideUI.kiosk.app" 2>/dev/null && echo "[kiosk] 已停止" || true
pkill -f "python -m web_admin.app" 2>/dev/null && echo "[web] 已停止" || true
