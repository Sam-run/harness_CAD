#!/bin/sh
# CVM 上的部署脚本，由 CI 上传代码包后，经 sudo 以 root 执行。
# 安装位置：/usr/local/sbin/cad-deploy（root 所有，deployci 不可修改）。
# 流程：备份当前目录 -> 同步代码包 -> 依赖变化时重装 -> 重启服务 -> 检查 /healthz。
# 任一步失败都回滚到备份，并以非零状态退出。
# 用法：cad-deploy /tmp/harness_cad-<commit>.tar.gz
set -eu

PKG="${1:?用法: cad-deploy <代码包.tar.gz>}"
REPO=/opt/harness_CAD
SERVICE=cad-agent2agent
STAMP=$(date +%Y%m%d%H%M%S)
BACKUP="/opt/harness_CAD.bak-$STAMP"

# 只接受 /tmp/harness_cad-<名字>.tar.gz 这一种路径，且名字中不能有 / 或 ..，
# 防止 sudo 的通配符被用来指向其他文件。
case "$PKG" in
  /tmp/harness_cad-*.tar.gz) ;;
  *) echo "代码包路径不合法: $PKG" >&2; exit 2 ;;
esac
NAME="${PKG#/tmp/}"
case "$NAME" in
  */*|*..*) echo "代码包路径不合法: $PKG" >&2; exit 2 ;;
esac
[ -f "$PKG" ] && [ ! -L "$PKG" ] || { echo "代码包不存在或是符号链接: $PKG" >&2; exit 2; }

rollback() {
  echo "部署失败，回滚到 $BACKUP" >&2
  systemctl stop "$SERVICE" || true
  rm -rf "$REPO"
  mv "$BACKUP" "$REPO"
  systemctl start "$SERVICE" || true
  exit 1
}

# 备份当前版本。
cp -a "$REPO" "$BACKUP"

# 解压到临时目录，再同步到仓库目录。
# data/、artifacts/、.venv/ 是运行数据和环境，不随代码包更新，也不会被 --delete 删除。
TMP=$(mktemp -d)
tar -xzf "$PKG" -C "$TMP"
rsync -a --delete \
  --exclude 'data/' --exclude 'artifacts/' --exclude '.venv/' \
  --exclude '.local/' --exclude '.git/' --exclude '.env' \
  "$TMP"/ "$REPO"/
rm -rf "$TMP" "$PKG"
chown -R harnesscad:harnesscad "$REPO"

# 锁文件或 pyproject 有变化时才重装依赖。安装脚本会校验锁定哈希。
if ! cmp -s "$BACKUP/uv.lock" "$REPO/uv.lock" || ! cmp -s "$BACKUP/pyproject.toml" "$REPO/pyproject.toml"; then
  echo "依赖有变化，重新安装" >&2
  /usr/local/sbin/aicad-install-deps || rollback
fi

systemctl restart "$SERVICE" || rollback

# 轮询 /healthz，最多等 HEALTH_TIMEOUT 秒。服务启动时间不固定，固定 sleep 不可靠。
# 每秒检查一次；服务进程退出时提前回滚，不必等满时限。
HEALTH_TIMEOUT=60
i=0
until curl -fsS --max-time 3 http://127.0.0.1:8000/healthz >/dev/null 2>&1; do
  if ! systemctl is-active --quiet "$SERVICE"; then
    echo "服务已退出，未通过健康检查" >&2
    rollback
  fi
  i=$((i + 1))
  if [ "$i" -ge "$HEALTH_TIMEOUT" ]; then
    echo "健康检查超时（${HEALTH_TIMEOUT} 秒）" >&2
    rollback
  fi
  sleep 1
done
systemctl is-active --quiet "$SERVICE" || rollback

echo "部署完成: $STAMP"
