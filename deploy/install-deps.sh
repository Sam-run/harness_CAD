#!/bin/sh
# 在 CVM 上安装 web 依赖。锁文件检查用默认索引，下载走腾讯云 PyPI 镜像（直连 PyPI 约 7 KB/s）。
# 每个包都用 uv.lock 导出的哈希校验，镜像文件与锁定内容不一致会失败。
# 用法（以 root 执行，内部切换到 harnesscad）：sh deploy/install-deps.sh
set -eu
REPO=/opt/harness_CAD
PY=$REPO/.venv/bin/python
MIRROR=https://mirrors.tencent.com/pypi/simple
TMP=$(mktemp -d)
chown harnesscad:harnesscad "$TMP"
run() { runuser -u harnesscad -- env HOME="$TMP/home" UV_CACHE_DIR="$TMP/cache" UV_HTTP_TIMEOUT=60 UV_HTTP_RETRIES=5 "$@"; }
cd "$REPO"
run uv lock --check
run uv export --locked --no-dev --no-emit-project --no-header --no-annotate -o "$TMP/req.txt"
run uv pip install --python "$PY" --no-deps --require-hashes -r "$TMP/req.txt" \
  --index-url "$MIRROR" --no-progress
rm -rf "$TMP"
echo "依赖安装完成"
