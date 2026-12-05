#!/usr/bin/env bash
# 启动共耕园灌溉维修协同 HTTP 后端（仅需 Python 3 标准库与自带 SQLite）。
set -euo pipefail
cd "$(dirname "$0")"

export GARDEN_HOST="${GARDEN_HOST:-127.0.0.1}"
export GARDEN_PORT="${GARDEN_PORT:-8000}"
export GARDEN_DB="${GARDEN_DB:-$(pwd)/data/garden.db}"

mkdir -p "$(dirname "$GARDEN_DB")"
echo "启动中：http://${GARDEN_HOST}:${GARDEN_PORT}  数据库：${GARDEN_DB}"
exec python3 -m garden
