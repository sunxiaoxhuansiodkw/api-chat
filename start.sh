#!/usr/bin/env bash
# API 聊天 · 一键启动脚本（Linux / macOS）
# 用法：chmod +x start.sh && ./start.sh
set -e

cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || { echo "找不到 $PY，请先安装 Python 3.8 以上版本"; exit 1; }

echo "[1/2] 安装依赖"
"$PY" -m pip install -r requirements.txt

# 想让局域网里的手机也能连，就把下面默认值改成 0.0.0.0
# 注意：0.0.0.0 不要暴露到公网，本程序没有鉴权
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-5000}"
export HOST PORT

echo "[2/2] 启动：http://${HOST}:${PORT}"
echo "      （Ctrl+C 停止）"
exec "$PY" app.py
