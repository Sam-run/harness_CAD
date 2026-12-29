#!/usr/bin/env bash
# AI CAD 设计师（dsh-ai-cad）一键安装：装 FreeCAD、写 Kimi 配置、把插件装进 DeepSeek Harness、做启动检查。
#
# 用法：
#   curl -fsSL https://raw.githubusercontent.com/Sam-run/harness_CAD/main/install.sh | bash
#                                                    # 一行命令：从 GitHub 装最新的 main，配置时在终端里提问
#   bash install.sh                                  # 在克隆下来的仓库里运行：装的是这个目录，不联网下载
#   bash install.sh --ref v0.1.0                     # 从 GitHub 装指定的分支、标签或提交（默认 main）
#   bash install.sh --package ./dsh-ai-cad-0.1.0.tgz # 装一个已打好的包
#   bash install.sh --profile desktop                # 装进哪个 profile，默认 desktop
#   bash install.sh --link                           # 用 link: 装（改源码立即生效，开发用，需要在仓库里运行）
#   bash install.sh --yes                            # 不提问：配置全部取自环境变量，缺的跳过并提示
#   bash install.sh --skip-freecad                   # 不检查也不安装 FreeCAD
#   bash install.sh --skip-config                    # 不写 ~/.dsh/.env
#   管道方式传参：curl ... | bash -s -- --profile desktop --ref v0.1.0
#
# Kimi 配置（K3.1 网关）：llm_url 和 llm_key 必填；llm_model 可选，默认 kimi-k3.1-pro-highspeed。环境里已设置的直接采用，没有的会询问。
#   密钥只写进 ~/.dsh/.env（权限 600），不进命令行参数，不回显，不写进插件目录。已有的同名变量默认保留，问了才覆盖。
#
# 退出码：0 全部完成；1 有一步失败；2 参数错误。
set -u

PROFILE="desktop"
PACKAGE=""
MODE="package"
ASSUME_YES=0
SKIP_FREECAD=0
SKIP_CONFIG=0
REPO="Sam-run/harness_CAD"
REF="main"
# 脚本所在目录。从管道（curl | bash）进来时脚本没有文件路径，HERE 为空，表示没有本地插件目录
HERE=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  [ -f "$HERE/package.json" ] && [ -f "$HERE/cordis.patch.yml" ] || HERE=""  # 只复制了 install.sh 一个文件：同样当作没有插件目录
fi
DSH_DIR="${DSH_HOME:-$HOME/.dsh}"
ENV_FILE="$DSH_DIR/.env"
FREECAD_CMD_DEFAULT="/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd"

say() { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
warn() { printf '提示：%s\n' "$*" >&2; }
die() { printf '失败：%s\n' "$*" >&2; exit 1; }

# 帮助文字写成函数而不是读自己的注释：脚本从管道进来时 $0 是 bash，没有文件可读
usage() {
  cat <<'USAGE'
AI CAD 设计师（dsh-ai-cad）一键安装

  curl -fsSL https://raw.githubusercontent.com/Sam-run/harness_CAD/main/install.sh | bash
  curl -fsSL https://raw.githubusercontent.com/Sam-run/harness_CAD/main/install.sh | bash -s -- --profile desktop --ref v0.1.0

选项：
  --profile <名字>   装进哪个 profile，默认 desktop
  --ref <引用>       从 GitHub 装指定的分支、标签或提交，默认 main
  --package <文件>   装一个已打好的 .tgz
  --link             用 link: 装，改源码立即生效（只能在克隆下来的仓库里运行）
  --yes, -y          不提问：配置全部取自环境变量，缺的跳过并提示
  --skip-freecad     不检查也不安装 FreeCAD
  --skip-config      不写 ~/.dsh/.env
  -h, --help         显示这段说明

Kimi 配置需要 llm_url 和 llm_key；llm_model 可选，默认 kimi-k3.1-pro-highspeed。配置写进 ~/.dsh/.env（权限 600）。
退出码：0 全部完成；1 有一步失败；2 参数错误。
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --profile) [ $# -ge 2 ] || { warn "--profile 后面要跟名字"; exit 2; }; PROFILE="$2"; shift 2 ;;
    --package) [ $# -ge 2 ] || { warn "--package 后面要跟路径"; exit 2; }; PACKAGE="$2"; shift 2 ;;
    --ref) [ $# -ge 2 ] || { warn "--ref 后面要跟分支、标签或提交"; exit 2; }; REF="$2"; shift 2 ;;
    --link) MODE="link"; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    --skip-freecad) SKIP_FREECAD=1; shift ;;
    --skip-config) SKIP_CONFIG=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) warn "不认识的参数：$1"; usage >&2; exit 2 ;;
  esac
done

# profile 名会拼进路径和命令，只允许常见字符
case "$PROFILE" in
  ''|*[!A-Za-z0-9_-]*) warn "profile 名只能含字母、数字、下划线和连字符：$PROFILE"; exit 2 ;;
esac

# ref 会拼进 github:仓库#ref，只允许常见字符
case "$REF" in
  ''|*[!A-Za-z0-9._/-]*) warn "--ref 只能含字母、数字、点、下划线、连字符和斜杠：$REF"; exit 2 ;;
esac
if [ "$MODE" = "link" ] && [ -z "$HERE" ]; then
  warn "--link 要在克隆下来的仓库里运行：它链接的是脚本所在的目录"
  exit 2
fi

if [ -n "$PACKAGE" ] && [ ! -f "$PACKAGE" ]; then
  warn "找不到包文件：$PACKAGE"
  exit 2
fi

# 交互输入从哪里读：stdin 是终端就读它；脚本从管道进来（curl | bash）时 stdin 是脚本本身，改读 /dev/tty
TTY_IN=""
if [ -t 0 ]; then TTY_IN="/dev/stdin"
elif [ -r /dev/tty ] && (exec 3</dev/tty) 2>/dev/null; then TTY_IN="/dev/tty"; fi
# 交互：没有终端或指定 --yes 时不提问
interactive() { [ "$ASSUME_YES" -eq 0 ] && [ -n "$TTY_IN" ]; }

ask() { # ask <提示> <默认值> -> 输出回答
  local prompt="$1" default="${2:-}" reply
  if [ -n "$default" ]; then printf '%s [%s]: ' "$prompt" "$default" >&2; else printf '%s: ' "$prompt" >&2; fi
  IFS= read -r reply < "$TTY_IN" || reply=""
  printf '%s' "${reply:-$default}"
}

ask_secret() { # 不回显
  local prompt="$1" reply
  printf '%s: ' "$prompt" >&2
  IFS= read -rs reply < "$TTY_IN" || reply=""
  printf '\n' >&2
  printf '%s' "$reply"
}

confirm() { # confirm <提示> -> 0 是 1 否；不交互时按否
  interactive || return 1
  local reply
  printf '%s [y/N]: ' "$1" >&2
  IFS= read -r reply < "$TTY_IN" || reply=""
  case "$reply" in y|Y|yes|YES) return 0 ;; *) return 1 ;; esac
}

FAILED=0
note_fail() { warn "$*"; FAILED=1; }

# ---------------------------------------------------------------- 1. 系统
step "检查系统"
OS="$(uname -s)"; ARCH="$(uname -m)"
say "系统：$OS $ARCH"
if [ "$OS" != "Darwin" ]; then
  warn "只在 macOS arm64 上验证过。其他系统需要自己装 FreeCAD，并用环境变量 AICAD_FREECADCMD 指定 freecadcmd 的路径。"
elif [ "$ARCH" != "arm64" ]; then
  warn "Intel Mac 没有测试过，遇到问题请反馈。"
fi

command -v python3 >/dev/null 2>&1 || die "找不到 python3（需要 3.9 及以上，macOS 一般自带，也可以 xcode-select --install）"
python3 - <<'PY' || die "python3 版本太低，需要 3.9 及以上"
import sys
sys.exit(0 if sys.version_info >= (3, 9) else 1)
PY
command -v dsh >/dev/null 2>&1 || die "找不到 dsh 命令。先安装并打开一次 DeepSeek Harness，再重新运行本脚本"

# ---------------------------------------------------------------- 2. FreeCAD
FREECAD_CMD="${AICAD_FREECADCMD:-$FREECAD_CMD_DEFAULT}"
if [ "$SKIP_FREECAD" -eq 1 ]; then
  step "FreeCAD：已跳过"
else
  step "检查 FreeCAD"
  if [ -x "$FREECAD_CMD" ]; then
    say "已有：$FREECAD_CMD"
  elif [ "$OS" = "Darwin" ] && command -v brew >/dev/null 2>&1; then
    if [ "$ASSUME_YES" -eq 1 ] || confirm "没找到 FreeCAD，现在用 brew install --cask freecad 安装吗（约 1 GB）"; then
      brew install --cask freecad || note_fail "brew 安装 FreeCAD 失败。可以手动安装后重新运行，或用 AICAD_FREECADCMD 指定路径"
    else
      note_fail "没有 FreeCAD。请先运行 brew install --cask freecad，或用环境变量 AICAD_FREECADCMD 指定 freecadcmd 的路径"
    fi
  else
    note_fail "没有 FreeCAD，也没有 Homebrew。请从 https://www.freecad.org/downloads.php 安装 1.1.4，装好后重新运行；路径不在默认位置时设置 AICAD_FREECADCMD"
  fi
fi

# ---------------------------------------------------------------- 3. Kimi 配置
# 读 ~/.dsh/.env 里某个变量的当前值（只认 KEY=VALUE 一行，去掉两侧引号）
env_value() {
  [ -f "$ENV_FILE" ] || return 0
  local line
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1=" "$ENV_FILE" | tail -n 1)" || return 0
  line="${line#*=}"
  line="${line%\"}"; line="${line#\"}"; line="${line%\'}"; line="${line#\'}"
  printf '%s' "$line"
}

# 写入或替换一个变量。文件不存在就新建，权限始终是 600。值里不允许换行
set_env() {
  local key="$1" value="$2" tmp
  case "$value" in *$'\n'*|*$'\r'*) note_fail "$key 的值里有换行，没有写入"; return 1 ;; esac
  mkdir -p "$DSH_DIR" || return 1
  [ -f "$ENV_FILE" ] || { : > "$ENV_FILE"; }
  chmod 600 "$ENV_FILE"
  tmp="$(mktemp "$DSH_DIR/.env.XXXXXX")" || return 1
  chmod 600 "$tmp"
  # 去掉旧行，再追加新值。用 awk 按变量名精确匹配，不经过正则，值里的特殊字符不会被解释
  awk -v k="$key" '{ line=$0; sub(/^[ \t]*(export[ \t]+)?/, "", line); if (index(line, k "=") == 1) next; print }' "$ENV_FILE" > "$tmp"
  printf '%s=%s\n' "$key" "$value" >> "$tmp"
  mv "$tmp" "$ENV_FILE" && chmod 600 "$ENV_FILE"
}

# 决定一个变量用什么值：已在 .env 里就保留（交互时问是否覆盖）；环境里有就用环境的；否则交互询问
configure() { # configure <变量名> <说明> <secret|plain> [默认值]
  local key="$1" label="$2" kind="$3" default="${4:-}" current envval value
  current="$(env_value "$key")"
  envval="${!key:-}"
  if [ -n "$current" ]; then
    if [ -n "$envval" ] && [ "$envval" != "$current" ]; then
      confirm "$key 已在 $ENV_FILE 里，当前环境里的值不同，用环境里的覆盖吗" && { set_env "$key" "$envval" && say "${key}：已更新"; return; }
    fi
    say "${key}：沿用 $ENV_FILE 里已有的值"
    return
  fi
  if [ -n "$envval" ]; then
    set_env "$key" "$envval" && say "${key}：取自当前环境，已写入 $ENV_FILE"
    return
  fi
  if ! interactive; then
    # 有默认值的变量不算缺项，代码里会用默认值
    [ -n "$default" ] || MISSING+=("$key")
    return
  fi
  if [ "$kind" = "secret" ]; then value="$(ask_secret "$label")"; else value="$(ask "$label" "$default")"; fi
  if [ -z "$value" ]; then MISSING+=("$key"); return; fi
  set_env "$key" "$value" && say "${key}：已写入 $ENV_FILE"
}

MISSING=()
if [ "$SKIP_CONFIG" -eq 1 ]; then
  step "Kimi 配置：已跳过"
else
  step "配置 Kimi（K3.1 网关）"
  say "地址和密钥必填，模型名直接回车使用默认值；填写的值会写进 ${ENV_FILE}，密钥不会出现在命令行或日志里。"
  configure llm_url "网关地址，填到 /v1 这类前缀，代码会追加 /chat/completions" plain
  configure llm_model "模型名（直接回车用默认值；网关上叫法不同时填网关的名字）" plain kimi-k3.1-pro-highspeed
  configure llm_key "API Key（输入时不显示）" secret
  if [ -f "$ENV_FILE" ]; then
    # 地址必须是 http(s)，写错了运行时才报错不好找
    url="$(env_value llm_url)"
    case "$url" in ''|http://*|https://*) ;; *) note_fail "llm_url 不是以 http:// 或 https:// 开头：$url" ;; esac
  fi
  if [ "${#MISSING[@]}" -gt 0 ]; then
    note_fail "还缺 Kimi 配置：${MISSING[*]}。到 $ENV_FILE 里补上（每行一个 变量名=值），没有配完，建模请求会返回缺哪一项"
  fi
fi

# ---------------------------------------------------------------- 4. 装进 Harness
step "安装插件到 DeepSeek Harness（profile：${PROFILE}）"
say "dsh plugin 要求 Harness 已完全退出，否则会拒绝。"
# AICAD_INSTALL_SKIP_RUNNING_CHECK 只给测试用：测试机上 Harness 本来就开着
if [ -z "${AICAD_INSTALL_SKIP_RUNNING_CHECK:-}" ] && pgrep -f "DeepSeek Harness.app/Contents/MacOS" >/dev/null 2>&1; then
  if confirm "检测到 DeepSeek Harness 还在运行，请先退出（Cmd+Q）。退出后按 y 继续"; then :; else
    note_fail "Harness 还在运行，没有安装插件。退出后重新运行 bash install.sh"
    SPEC=""
  fi
fi

if [ -z "${SPEC+x}" ]; then
  if [ -n "$PACKAGE" ]; then
    SPEC="$(cd "$(dirname "$PACKAGE")" && pwd)/$(basename "$PACKAGE")"
  elif [ "$MODE" = "link" ]; then
    SPEC="link:$HERE"
  elif [ -z "$HERE" ]; then
    # 没有本地插件目录（一行命令的情形）：让 pnpm 直接从 GitHub 取。只会装 package.json 的 files 里列出的文件（运行所需，不含测试）
    SPEC="github:${REPO}#${REF}"
  else
    # 先打成 tgz 再装：和别人拿到的包完全一致，装出来的目录里不会带 .venv、node_modules。
    # profile 的 package.json 里记的是这个文件的路径，以后重装依赖还要用它，所以放在固定目录，不放临时目录
    PACK_DIR="$DSH_DIR/ai-cad/packages"
    if command -v npm >/dev/null 2>&1; then
      mkdir -p "$PACK_DIR" || die "无法创建 $PACK_DIR"
      NAME="$(cd "$HERE" && npm pack --silent --pack-destination "$PACK_DIR" 2>/dev/null | tail -n 1)"
      [ -n "$NAME" ] && [ -f "$PACK_DIR/$NAME" ] || die "npm pack 失败"
      SPEC="$PACK_DIR/$NAME"
    else
      warn "没有 npm，改用 link: 方式安装（插件目录必须一直保留在 ${HERE}）"
      SPEC="link:$HERE"
    fi
  fi
fi

if [ -n "${SPEC:-}" ]; then
  say "安装：$SPEC"
  if dsh plugin --profile "$PROFILE" add "$SPEC"; then
    say "插件已装进 profile $PROFILE"
  else
    note_fail "dsh plugin 安装失败。常见原因：Harness 没有完全退出、或没有打开过一次 Harness 来初始化 profile（${PROFILE}）"
  fi
fi

# ---------------------------------------------------------------- 5. 启动检查
step "启动检查"
CHECK=""
[ -n "$HERE" ] && CHECK="$HERE/scripts/check_env.py"
# 一行命令安装时没有本地目录，用 profile 里装好的那份
[ -f "$CHECK" ] || CHECK="$DSH_DIR/profiles/$PROFILE/node_modules/dsh-ai-cad/scripts/check_env.py"
if [ -f "$CHECK" ]; then
  if [ "$SKIP_FREECAD" -eq 1 ] && [ ! -x "$FREECAD_CMD" ]; then
    say "没有 FreeCAD，跳过检查"
  else
    # 检查脚本读环境变量找 FreeCAD；把 ~/.dsh/.env 里的路径变量带上
    AICAD_FREECADCMD="${AICAD_FREECADCMD:-$(env_value AICAD_FREECADCMD)}"
    export AICAD_FREECADCMD
    [ -n "$AICAD_FREECADCMD" ] || unset AICAD_FREECADCMD
    python3 "$CHECK" || note_fail "启动检查有失败项，见上面的原因"
  fi
else
  warn "找不到启动检查脚本，跳过。插件装好后可以运行：python3 <插件目录>/scripts/check_env.py"
fi

# ---------------------------------------------------------------- 6. 收尾
step "完成"
if [ "$FAILED" -eq 0 ]; then
  say "全部完成。接下来："
else
  say "有步骤没有完成（见上面的提示）。处理后重新运行 bash install.sh 即可，已完成的步骤不会重复破坏。"
  say "全部完成后："
fi
say "  1. 打开 DeepSeek Harness，新建会话，选 preset「AI CAD 设计师」。"
say "  2. 传一张图，或直接描述，开始建模。"
say "  修改 $ENV_FILE 后要重启 Harness 才生效。"
say ""
say "两个容易混的模型："
say "  - 会话主模型：聊天框里选的那个，只负责把你的话和图片转给建模工具。传图片要求它支持图片输入，"
say "    不支持时聊天框会直接提示「当前模型不支持图片」，请求到不了本插件，所以也不会出现「缺少 Kimi 配置」的提示。"
say "    遇到时在聊天框里换一个支持图片的模型，不是 llm_url 这几项的问题。"
say "  - 建模模型：就是上面配置的 llm_url、llm_model、llm_key，只在 cad_build_model 内部使用。"
say "    没配齐时，发出建模请求后会返回「缺少 Kimi 配置」，并列出缺的变量名。"
[ "$FAILED" -eq 0 ] || exit 1
