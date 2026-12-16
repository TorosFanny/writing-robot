#!/usr/bin/env sh
# Linux / macOS 启动脚本（Windows 用 运行.bat）
#   ./run.sh              启动图形界面
#   ./run.sh --info       查看平台与字体目录
#   ./run.sh --list-ports 列出串口
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  PY=python
fi
exec "$PY" app.py "$@"
