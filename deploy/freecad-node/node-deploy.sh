#!/bin/sh
# FreeCAD 节点上的部署脚本，由 CI 上传代码包后，经 sudo 以 root 执行。
# 安装位置：/usr/local/sbin/freecad-node-deploy（root 所有，部署账号不可修改）。
# 代码包只含三个目录：mcp/freecad-mcp/freecad_mcp、runtime/freecad、deploy/freecad-node。
# 流程：校验代码包 -> 备份 -> 同步 -> 按变化范围决定是否重启 freecad-node -> 失败回滚。
#
# 重启规则：
#   runtime/ 变化：不重启。执行器每个任务新起一个 freecadcmd 子进程，下一个任务就会加载新文件。
#   mcp/ 或 deploy/freecad-node/*.py 变化：重启 freecad-node，worker 才会加载新代码。重启会中断正在
#     执行的任务，所以队列和执行中不为空时不重启，部署失败退出，等空闲后重新触发。
#   freecad-node.service 变化：只提示，不自动安装。单元里有内存限制等，换单元要人工确认。
#
# 用法：freecad-node-deploy /tmp/freecad-node-<名字>.tar.gz
set -eu

PKG="${1:?用法: freecad-node-deploy <代码包.tar.gz>}"
ROOT=/opt/freecad-node
SERVICE=freecad-node
DATA="$ROOT/data/freecad"
STAMP=$(date +%Y%m%d%H%M%S)
BACKUP_DIR="$ROOT/backup"
BACKUP="$BACKUP_DIR/code-$STAMP.tar.gz"
# 只同步这三个目录，data/ 和 FreeCAD 本体（/opt/freecad）不在其中。
SYNC_DIRS="mcp/freecad-mcp/freecad_mcp runtime/freecad deploy/freecad-node"
KEEP_BACKUPS=5

# 只接受 /tmp/freecad-node-<名字>.tar.gz 这一种路径，名字里不能有 / 或 ..，
# 防止 sudo 的通配符被用来指向其他文件。
case "$PKG" in
  /tmp/freecad-node-*.tar.gz) ;;
  *) echo "代码包路径不合法: $PKG" >&2; exit 2 ;;
esac
NAME="${PKG#/tmp/}"
case "$NAME" in
  */*|*..*) echo "代码包路径不合法: $PKG" >&2; exit 2 ;;
esac
[ -f "$PKG" ] && [ ! -L "$PKG" ] || { echo "代码包不存在或是符号链接: $PKG" >&2; exit 2; }
command -v rsync >/dev/null 2>&1 || { echo "节点上没有 rsync，请先安装" >&2; exit 2; }

# 代码包里的每个条目都必须在三个目录之下，不能有绝对路径、.. 和符号链接、硬链接。
# 这一步在解压之前做：CI 密钥泄露时，攻击者也写不出这三个目录以外的文件。
LIST=$(mktemp)
trap 'rm -f "$LIST"; [ -z "${TMP:-}" ] || rm -rf "$TMP"' EXIT
tar -tzf "$PKG" > "$LIST"
while IFS= read -r entry; do
  case "$entry" in
    /*|*..*) echo "代码包含不合法的路径: $entry" >&2; exit 2 ;;
  esac
  ok=0
  for dir in $SYNC_DIRS; do
    case "$entry" in
      "$dir"|"$dir"/*) ok=1 ;;
      # 父目录条目（mcp/、mcp/freecad-mcp/ 等）是 tar 自带的，必须以 / 结尾才算目录
      */) case "$dir" in "$entry"*) ok=1 ;; esac ;;
    esac
  done
  [ "$ok" = 1 ] || { echo "代码包含三个目录以外的路径: $entry" >&2; exit 2; }
done < "$LIST"
if tar -tvzf "$PKG" | cut -c1 | grep -q '[lh]'; then
  echo "代码包含符号链接或硬链接，拒绝部署" >&2
  exit 2
fi

TMP=$(mktemp -d)
tar -xzf "$PKG" -C "$TMP"
for dir in $SYNC_DIRS; do
  [ -d "$TMP/$dir" ] || { echo "代码包缺少目录: $dir" >&2; exit 2; }
done

# 先看哪些文件会变，决定是否重启。-c 按内容比较，-i 逐项列出。
changed() {
  dir="$1"
  rsync -rnci --delete --exclude '__pycache__' "$TMP/$dir/" "$ROOT/$dir/" | grep -v '^\.' | grep -v '^$' || true
}
need_restart=0
service_changed=0
any_diff=0
for dir in mcp/freecad-mcp/freecad_mcp deploy/freecad-node; do
  diff_out=$(changed "$dir")
  [ -n "$diff_out" ] || continue
  any_diff=1
  echo "== $dir 有变化:"
  echo "$diff_out"
  # deploy/freecad-node 里只有 worker.py 和 guard.py 被服务进程或强制命令加载。
  # guard.py 每次 SSH 连接都新起进程，不用重启；cleanup.py 由定时器新起进程，也不用。
  if [ "$dir" = mcp/freecad-mcp/freecad_mcp ]; then
    need_restart=1
  elif echo "$diff_out" | grep -q 'worker\.py'; then
    need_restart=1
  fi
  if echo "$diff_out" | grep -q '\.service\|\.timer'; then
    service_changed=1
  fi
done
runtime_diff=$(changed runtime/freecad)
[ -z "$runtime_diff" ] || { echo "== runtime/freecad 有变化:"; echo "$runtime_diff"; }
if [ -z "$runtime_diff" ] && [ "$need_restart" = 0 ] && [ "$service_changed" = 0 ] && [ "$any_diff" = 0 ]; then
  rm -f "$PKG"
  echo "节点上的代码与代码包一致，无需部署"
  exit 0
fi

# 要重启时必须空闲，先检查，不空闲就不动任何文件。
if [ "$need_restart" = 1 ]; then
  busy=$(find "$DATA/jobs/queue" "$DATA/jobs/running" -maxdepth 1 -type f -name 'fc-*.json' 2>/dev/null | wc -l)
  if [ "$busy" -gt 0 ]; then
    echo "节点上有 ${busy} 个任务在排队或执行，此次改动要重启 ${SERVICE}，会中断它们。未做任何改动，空闲后重新触发部署" >&2
    exit 3
  fi
fi

mkdir -p "$BACKUP_DIR"
tar -czf "$BACKUP" -C "$ROOT" $SYNC_DIRS

rollback() {
  echo "部署失败，回滚到 $BACKUP" >&2
  for dir in $SYNC_DIRS; do rm -rf "${ROOT:?}/$dir"; done
  tar -xzf "$BACKUP" -C "$ROOT"
  [ "$need_restart" = 0 ] || { systemctl restart "$SERVICE" || true; }
  exit 1
}

for dir in $SYNC_DIRS; do
  # -c 与上面检测变化时一致，都按内容比较。只按大小和时间会漏掉“内容变了但长度和时间戳相同”的文件
  rsync -rlptc --delete --exclude '__pycache__' "$TMP/$dir/" "$ROOT/$dir/" || rollback
done
rm -f "$PKG"

if [ "$need_restart" = 1 ]; then
  restarted_at=$(date '+%Y-%m-%d %H:%M:%S')
  systemctl restart "$SERVICE" || rollback
  # worker 启动后会打印 executor ready。只看重启之后的日志，最多等 30 秒，服务退出就回滚。
  i=0
  until journalctl -u "$SERVICE" --since "$restarted_at" --no-pager 2>/dev/null | grep -q 'executor ready'; do
    systemctl is-active --quiet "$SERVICE" || { echo "服务已退出，未通过启动检查" >&2; rollback; }
    i=$((i + 1))
    [ "$i" -lt 30 ] || { echo "启动检查超时（30 秒）" >&2; rollback; }
    sleep 1
  done
  systemctl is-active --quiet "$SERVICE" || rollback
  echo "已重启 $SERVICE"
fi

if [ "$service_changed" = 1 ]; then
  echo "注意：deploy/freecad-node 里的 .service 或 .timer 有变化，这些文件没有自动安装到 /etc/systemd/system/。" >&2
  echo "要生效请人工确认后复制并 systemctl daemon-reload。" >&2
fi

# 只留最近 $KEEP_BACKUPS 份备份
ls -1t "$BACKUP_DIR"/code-*.tar.gz 2>/dev/null | tail -n +"$((KEEP_BACKUPS + 1))" | while IFS= read -r old; do rm -f "$old"; done

echo "节点部署完成: $STAMP"
