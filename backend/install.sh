#!/usr/bin/env bash
# 事务管家 · 内核层 M0  环境安装（macOS / Linux）
set -e
cd "$(dirname "$0")"

echo
echo "  事务管家 · 内核层 M0  环境安装"
echo "  ------------------------------------"

if [ ! -d ".venv" ]; then
  echo "  [1/3] 创建虚拟环境 ..."
  python3 -m venv .venv
else
  echo "  已存在 .venv，跳过创建。"
fi

echo "  [2/3] 安装依赖 ..."
.venv/bin/python -m pip install --upgrade pip -q
.venv/bin/python -m pip install -r requirements.txt -q

echo "  [3/3] 初始化数据库 ..."
[ -f .env ] || cp .env.example .env
.venv/bin/python -m alembic upgrade head

echo
echo "  完成。启动： .venv/bin/python run.py"
echo
