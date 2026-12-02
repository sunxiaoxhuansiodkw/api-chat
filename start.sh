#!/usr/bin/env bash
# API 聊天 · 一键启动脚本（Linux / macOS / Android Termux）
# 用法：chmod +x start.sh && ./start.sh
# 想指定解释器：PYTHON=/path/to/python ./start.sh
set -e

cd "$(dirname "$0")"

# 依次找可用的 python：有的系统只有 python，没有 python3
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for c in python3 python python3.13 python3.12 python3.11 python3.10 python3.9 python3.8; do
    if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
  done
fi

if [ -z "$PY" ] || ! command -v "$PY" >/dev/null 2>&1; then
  echo "没找到可用的 Python。先手动确认一下："
  echo "    python --version"
  echo "    python3 --version"
  echo "哪条有输出，就直接用它启动："
  echo "    <那条命令> app.py"
  echo
  echo "如果两条都没有：Termux 系执行 pkg install python；"
  echo "用 Pydroid 这类图形 App 装的 Python，命令行里是没有命令的，得在 App 界面里打开 app.py 运行。"
  exit 1
fi

echo "[1/2] 使用 $PY，安装依赖"
"$PY" -m pip install -r requirements.txt

# 想让局域网里的手机也能连，就把下面默认值改成 0.0.0.0
# 注意：0.0.0.0 不要暴露到公网，本程序没有鉴权
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-5000}"
export HOST PORT

echo "[2/2] 启动：http://${HOST}:${PORT}"
echo "      （Ctrl+C 停止）"
exec "$PY" app.py
