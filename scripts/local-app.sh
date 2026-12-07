#!/bin/sh
# 本地启动 web 应用，行为与生产 cad-agent2agent 服务一致（同一条 uvicorn 命令、同一套必填项），
# 但数据库和 FreeCAD 节点指向本机：
#   - 数据库：本机 Docker 中的 harness-cad-pg（127.0.0.1:55432），不连 .env 里的生产库
#   - FreeCAD 节点：本机替身（SSH 到 127.0.0.1，经 guard.py 限制），配置见 ~/.config/harness_cad/local-node/
#
# 用法：sh scripts/local-app.sh [端口，默认 8000]
# 不会读取 .env；需要的环境变量全部在本脚本中显式给出，LLM 与 COS 的密钥从 .env 只读取对应行。
set -eu

ROOT=$(cd "$(dirname "$0")/.." && pwd)
PORT=${1:-8000}
NODE_DIR="$HOME/.config/harness_cad/local-node"
PG_PASSWORD=$(cat "$NODE_DIR/pg_password")

# 只从 .env 取 LLM 与 COS 的值，不 source 整个文件，避免把生产库地址带进来。
env_value() {
  grep -E "^$1=" "$ROOT/.env" | head -1 | cut -d= -f2-
}

set -a
. "$NODE_DIR/local-node.env"
set +a

export KIMI_BASE_URL=$(env_value KIMI_BASE_URL)
export KIMI_MODEL=$(env_value KIMI_MODEL)
export KIMI_API_KEY=$(env_value KIMI_API_KEY)
export LLM_PROVIDER=$(env_value LLM_PROVIDER)
export COS_BUCKET=$(env_value COS_BUCKET)
export COS_REGION=$(env_value COS_REGION)
export COS_SECRET_ID=$(env_value COS_SECRET_ID)
export COS_SECRET_KEY=$(env_value COS_SECRET_KEY)
export AICAD_JOB_TIMEOUT=600

# E2B 相关变量已从必填项移除，建模链路不使用 E2B，这里不设置。
export DATABASE_URL="postgresql://aicad:${PG_PASSWORD}@127.0.0.1:55432/aicad?sslmode=disable"

cd "$ROOT"
exec "$ROOT/.venv/bin/python" -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port "$PORT"
