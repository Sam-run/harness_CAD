# FreeCAD 沙箱 P0 操作手册

更新时间：2026-12-02。本文只记录资源标识和步骤，不记录任何密码、密钥或 Token。真实值见本机 `.env`（已被 `.gitignore` 忽略）和服务器 `/etc/harness_cad/app.env`（权限 600）。

## 1. 当前状态

| 项目 | 状态 | 说明 |
|---|---|---|
| 新 CVM | 运行中 | `ins-buh461il`（aicad-app-cvm），北京三区，公网 `43.143.216.99`，内网 `10.10.1.6`，VPC `aicad-vpc` |
| 应用部署 | 已完成 | systemd `cad-agent2agent`，`/healthz` 返回 200 |
| HTTPS 与门禁 | 已完成 | `cad.agent2agent.chat` 证书有效至 2027-03-02，不带账号返回 401，带账号返回 200 |
| DNS | 已切换 | `cad` A 记录指向 `43.143.216.99`，两台权威和 8.8.8.8 一致 |
| FreeCAD 执行节点 | **运行中（已接入）** | `81.70.186.83`（轻量 `lhins-ikd4pz3e`）。systemd `freecad-node` 常驻执行器；web 应用经 SSH 调用，密钥受 forced command 限制。旧 `cad-agent2agent` 与 Caddy 已停用，见第 8 节 |
| Kimi | 已验证 | 模型 `kimi-k3.1-pro`，base URL `https://api.moonshot.cn/v1` |
| E2B 通用沙箱 | 已验证 | 模板 `aicad-sandbox` 能创建、执行命令、销毁；镜像内无 FreeCAD |
| FreeCAD 镜像 | 构建成功 | 本地镜像 `aicad-freecad:1.1.4`（CVM 上，ID `b60aa051e98c`），`freecadcmd -c` 输出 `['1','1','4']` |
| TCR 个人版 | 已推送 | `ccr.ccs.tencentyun.com/aicad/freecad:1.1.4`，digest `sha256:b60aa051e98cd9d0c34e245eb2f2eccc094cd33b848ea16eaf26393c805a6373` |
| AGS 自定义镜像入口 | 不再阻塞 | 北京和广州都没有自定义镜像入口。FreeCAD 改由执行节点 `81.70.186.83` 执行，见第 8 节 |
| 路径 A（FreeCAD 服务器建模验证） | **已通过** | 2026-12-02，FreeCAD 服务器上 FreeCAD 1.1.4 的 38 项测试通过，见第 2 节 |

**更正**：之前写过 `aicad-sandbox` 在广州。这不准确。AGS 控制台的沙箱工具列表在北京和广州都是 0 条，列表里看不到 `aicad-sandbox`（工具 ID `sdt-aoq2jb9j`）。但 E2B SDK 用这个模板名能成功创建沙箱。两者矛盾，见第 6 节第 4 项。

**镜像缺口**：AGS 文档要求自定义镜像内有 `/usr/bin/envd`。当前镜像里没有这个文件。`e2b` SDK 2.67.1 里只有客户端代码，没有 envd 二进制，所以它的来源仍未确认。

## 2. 路径 A：用 FreeCAD 服务器验证 FreeCAD 建模（不依赖 AGS）

目的：验证执行器（`runtime/freecad`）在 FreeCAD 1.1.4 上能完成一次建模并导出文件。

**结果（2026-12-02）：通过。** 在FreeCAD 服务器 `81.70.186.83` 上，`test_freecad_flow.py`（5 项）、`test_export_glb.py`（10 项）、`test_glb.py`（22 项）和 `test_executor_env.py`（1 项）共 38 项通过，1 项跳过（Khronos 校验器需要 `node`，服务器上没有）。测试峰值内存约 250 MB。没有运行整个 `tests/py` 目录。

### 2.1 前提检查

FreeCAD 服务器实际情况（2026-12-02 检查）：

- 系统：OpenCloudOS（内核 6.6），不是 Ubuntu。
- 内存：总计 940 MB，可用约 350 MB。FreeCAD 测试峰值约 250 MB，够用。
- swap：已有 3 GB（`/www/swap` 1 GB 和 `/swapfile` 2 GB），不需要临时加 swap。
- 应用 `cad-agent2agent`（uvicorn 监听 `127.0.0.1:8000`）和 Caddy 在运行。操作时不要停止它们。
- 登录：`ssh root@81.70.186.83` 用本机默认 SSH 密钥即可，不需要 `deploy_local_key`。

```sh
free -m; df -h /; swapon --show
```

### 2.2 安装 FreeCAD 1.1.4

AppImage 在本机 `/tmp/fc-appimage/`，完整 SHA-256 为 `f6dc6ba676e5ac96a565ebc8d657232f94c6158e85b4352141bd1a46f6b43434`。`/tmp` 可能被清理，缺失时从 GitHub release `1.1.4` 重新下载。

服务器直接从 GitHub 下载会超时（curl 退出码 28，只下到约 4.3 MB），不要用这种方式。改用分块上传：本机脚本 `/tmp/fc-appimage/upload_chunks.sh` 把文件切成 13 块（每块 64 MB），每块上传后在服务器端校验 SHA-256，最后合并并校验整文件。失败的块可以重跑，已通过的块会跳过。

```sh
# 本机执行：上传到 FreeCAD 服务器 /tmp/fc
HOST=root@81.70.186.83 KEY= REMOTE_BASE=/tmp/fc bash /tmp/fc-appimage/upload_chunks.sh
# 通过标准：输出 "chunks ok=13 fail=0" 和 "合并校验通过：f6dc6ba6..."
```

```sh
# 服务器上执行（路径和用户按实际情况替换）
cd /tmp/fc
chmod +x FreeCAD_1.1.4-Linux-x86_64-py311.AppImage
./FreeCAD_1.1.4-Linux-x86_64-py311.AppImage --appimage-extract
rm -rf /opt/freecad && mv squashfs-root /opt/freecad

# 包装脚本：必须把 freecadcmd 这个名字传给 AppRun，不能传路径。
# 传路径会报 "File format not supported"，然后进入交互模式。
# 必须设置 UTF-8 locale。FreeCAD 内嵌的 Python 在 ASCII locale 下无法保存中文文件名，
# doc.saveAs 会报 surrogate 错误。只设置 PYTHONUTF8 无效，只有 LANG/LC_ALL 生效。
cat > /usr/local/bin/freecadcmd <<'EOF'
#!/bin/sh
export LANG=C.UTF-8 LC_ALL=C.UTF-8
exec /opt/freecad/AppRun freecadcmd "$@"
EOF
chmod +x /usr/local/bin/freecadcmd

freecadcmd -c "import FreeCAD; print(FreeCAD.Version()[0:3])"
```

通过标准：输出 `['1', '1', '4']`，退出码为 0。

### 2.3 跑测试

代码同步：`runtime/freecad`、`mcp/freecad-mcp`、`tests/py` 打包上传到 `/opt/aicad-verify`。这个目录独立于应用目录 `/opt/harness_CAD`，pytest 装在它自己的 `.venv` 里，不动应用环境。

```sh
cd /opt/aicad-verify/tests/py
env -i PATH=/usr/bin:/bin HOME=/root TMPDIR=/tmp \
  AICAD_FREECADCMD=/usr/local/bin/freecadcmd AICAD_DATA_DIR=/opt/aicad-verify/data AICAD_JOB_TIMEOUT=600 \
  PYTHONPATH=/opt/aicad-verify/mcp/freecad-mcp:/opt/aicad-verify/runtime \
  /opt/aicad-verify/.venv/bin/python -m pytest test_freecad_flow.py test_export_glb.py test_glb.py test_executor_env.py -q -p no:cacheprovider
```

- 已知问题：本机整套 `tests/py` 运行时卡在 FreeCAD 子进程，没有结束。服务器上的验证只跑了上面四个文件，改为逐个用例运行，并设置超时（环境变量 `AICAD_JOB_TIMEOUT`，默认 600 秒）。
- 执行器（`mcp/freecad-mcp/freecad_mcp/executor.py`）已修复：子进程环境变量白名单现在包含 `LANG=C.UTF-8` 和 `LC_ALL=C.UTF-8`。没有这两项时，中文文件名的测试全部失败。修复在本机仓库中未提交，尚未部署到应用服务器。

通过标准：

1. 用例退出码为 0。
2. 生成 FCStd、STEP、GLB 中的目标文件，并记录耗时。
3. 内存峰值不超过服务器可用内存（用 `/usr/bin/time -v` 或 `ps` 记录）。

### 2.4 安全要求

- 不要开放 8000、宝塔面板端口给公网。
- 执行器只通过文件队列或 SSH 与后端交互，不新增公网入口。

## 3. 路径 B：确认 AGS 自定义镜像入口

目标：让 AGS 用 `ccr.ccs.tencentyun.com/aicad/freecad:1.1.4` 创建自定义工具，规格 2 核 4 GiB，生命周期不超过 24 小时。

### 3.1 需要向腾讯云确认的问题

1. 北京和广州的 AGS 是否开放“自定义沙箱工具”（自定义镜像）？是否需要白名单或工单开通？
2. 自定义镜像是否必须包含 `/usr/bin/envd`？如果必须，envd 从哪里获取，是否可以由平台注入？
3. 个人版 TCR（`ccr.ccs.tencentyun.com`）镜像能否被 AGS 拉取？需要配置哪种镜像源或凭证？
4. 控制台登录的账号和创建 `aicad-sandbox` 的 API Key 是否属于同一个账号？控制台列表显示 0 条，SDK 却能用该模板创建沙箱。
5. 自定义工具的 CPU、内存、生命周期上限与可选值。

### 3.2 入口开放后的创建参数

| 字段 | 值 |
|---|---|
| 工具名称 | `aicad-freecad` |
| 地域 | 北京（与 TCR 同地域）或广州 |
| 镜像 | `ccr.ccs.tencentyun.com/aicad/freecad:1.1.4` |
| CPU | 2 核 |
| 内存 | 4 GiB |
| 生命周期 | 86400 秒（24 小时） |
| 启动命令 | 按表单要求，先留空 |
| 网络 | 沙箱内网，不开公网 |

### 3.3 创建后的验证

```python
# 在服务器上用 E2B SDK 验证（凭证从 /etc/harness_cad/app.env 读取，不要写进命令行）
# SANDBOX_TOOL 改为新工具名 aicad-freecad
from e2b_code_interpreter import Sandbox
sb = Sandbox.create(template="aicad-freecad", api_key=..., domain=..., timeout=120)
r = sb.commands.run("freecadcmd -c \"import FreeCAD; print(FreeCAD.Version()[0:3])\"")
print(r.exit_code, r.stdout)
sb.kill()
```

- 创建成功但连接失败：多半是 envd 缺失，回到 3.1 第 2 项。
- 拉取镜像失败：回到 3.1 第 3 项。
- 验证后记录启动耗时和 `freecadcmd` 输出。

## 4. 路径 C：保留 TCR 镜像

- 地址：`ccr.ccs.tencentyun.com/aicad/freecad:1.1.4`，个人版，命名空间 `aicad`，仓库 `freecad`，私有。
- 凭证：用户名是控制台子账号的个人版用户名（不是密码）。密码已在本机 `.env` 的 `TCR_PASSWORD` 中。
- CVM 上 `sudo docker login` 把凭证明文存在 `/root/.docker/config.json`。建议改用凭证助手，或登录后执行 `sudo docker logout ccr.ccs.tencentyun.com`。

## 5. 安全待办

以下凭证曾在对话中明文出现，建议轮换：

1. TCR 个人版访问密码（对话中输入过）。
2. 门禁账号 `harness_cad` 的密码（部署时生成，输出过一次）。
3. COS 子用户 `aicad-app` 的 SecretKey，以及它的旧密钥（仍处于启用状态，应删除）。
4. E2B API Key 和沙箱 `ark_` 格式的 Key（DEPLOY.md 第 8.4 节）。

轮换后，同步更新本机 `.env` 和服务器 `/etc/harness_cad/app.env`，然后重启 `cad-agent2agent`。

## 6. 未决问题

1. AGS 自定义镜像入口在哪些地域开放（第 3.1 节）。
2. envd 的获取方式和是否必须（第 3.1 节第 2 项）。
3. FreeCAD 服务器内存是否够用，以及登录方式（第 2.1 节）。路径 A 已确认内存够用、可用 root 登录，此项可关闭。
4. 控制台为何显示 0 条沙箱工具，而 SDK 能用 `aicad-sandbox`（第 3.1 节第 4 项）。
5. 仓库有未提交的改动（`app/config.py`、`.env.example`、`deploy/DEPLOY.md`、`deploy/sandbox/freecad/Dockerfile`、`mcp/freecad-mcp/freecad_mcp/executor.py` 等），部署的代码是从本机同步的，不是从远端分支拉取的。提交或合并前需要确认。

## 7. 文件索引

| 位置 | 内容 |
|---|---|
| 本机 `.env` | KIMI、E2B、DATABASE_URL、COS、TCR 变量（已忽略） |
| 本机 `/tmp/fc-appimage/` | FreeCAD 1.1.4 AppImage、`chunks/` 分块、`upload_chunks.sh`（分块上传脚本） |
| 本机 `deploy/sandbox/freecad/Dockerfile` | FreeCAD 镜像构建文件（未提交） |
| 本机 `deploy/DEPLOY.md` | 部署步骤与腾讯云资源记录 |
| 本机 `mcp/freecad-mcp/freecad_mcp/executor.py` | FreeCAD 子进程环境变量，含 UTF-8 locale 修复（未提交） |
| 本机 `tests/py/test_executor_env.py` | 执行器环境变量测试（未提交） |
| CVM `/opt/harness_CAD` | 应用代码与 `.venv` |
| CVM `/etc/harness_cad/app.env` | 应用环境变量（600） |
| CVM `/etc/caddy/gate.env` | 门禁用户名与密码哈希（600） |
| CVM `~/sandbox-build/freecad/` | 镜像构建目录（Dockerfile 与 AppImage） |
| CVM `~/fc-build.log` | 最近一次镜像构建日志 |
| FreeCAD 服务器 `81.70.186.83` `/opt/freecad` | FreeCAD 1.1.4 解包目录（路径 A） |
| FreeCAD 服务器 `/usr/local/bin/freecadcmd` | 包装脚本，设置 UTF-8 locale |
| FreeCAD 服务器 `/opt/aicad-verify` | 测试代码副本、`.venv`（pytest 9.2.0），测试数据在 `data/` |
| FreeCAD 服务器 `/tmp/fc` | 分块上传目录 `chunks/`，以及两份 AppImage 副本（`FreeCAD.AppImage` 与 `FreeCAD_1.1.4-...AppImage`），清理前确认不再需要 |
| 腾讯云控制台 | CVM rid=8（北京），AGS 沙箱管理 rid=8 与 rid=1，TCR 个人版 rid=1 |

## 8. FreeCAD 执行节点（已接入）

FreeCAD 不再放在 AGS 沙箱里，改由 `81.70.186.83` 执行。web 应用（`43.143.216.99`）通过 SSH 把任务写入节点的队列，节点上的执行器取走任务、运行 FreeCAD，再把结果写回。

### 8.1 组成

| 位置 | 内容 |
|---|---|
| `/opt/freecad-node/` | 代码：`mcp/freecad_mcp`、`runtime/freecad`、`deploy/`（guard.py、worker.py） |
| `/opt/freecad` | FreeCAD 1.1.4 AppImage 解包目录，root 所有 |
| `/usr/local/bin/freecadcmd` | 包装脚本，设置 UTF-8 locale，`exec /opt/freecad/AppRun freecadcmd` |
| `/opt/freecad-node/data/freecad` | 数据根：`jobs/{queue,running,results,logs}`、`models/`、`instances/` |
| systemd `freecad-node` | 常驻执行器：`deploy/worker.py`，`MemoryHigh=550M`、`MemoryMax=700M`，开机自启。单元文件见仓库 `deploy/freecad-node/freecad-node.service` |
| `/root/.ssh/authorized_keys` 第 2 行 | web 应用的专用公钥，`command=` 指向 guard.py |
| web 端 `/etc/harness_cad/freecad_node_key`、`/etc/harness_cad/known_hosts` | 私钥与固定的主机指纹（权限 600） |

### 8.2 访问控制

- 专用公钥只能执行 `deploy/guard.py`。guard 只接受 `ping`、`test -d`、`find`、`stat`、`kill -0`、`read`、`write`，路径必须在数据根下，符号链接指向外部会被拒绝。其他命令返回退出码 5。
- 管理员公钥仍可 root 登录（按决定保留）。
- sshd：`X11Forwarding no`、`AllowTcpForwarding no`、`AllowAgentForwarding no`。X11 设置在 `/etc/ssh/sshd_config.d/50-ocs.conf` 中，原文件备份为 `50-ocs.conf.bak-20261202`。
- 22 端口不限制来源 IP（2026-12-02 决定）。

### 8.3 已验证（2026-12-02）

- `freecad-node` 服务 active，日志 `executor ready`。
- 经 `SshSandboxClient` 提交 `cad_create_document`，状态 `COMPLETED`，生成 `models/E2ETest.FCStd`，日志显示 FreeCAD 1.1.4。
- `FreecadReader.verify_dir()` 返回 `ok`，`read_records()` 返回已完成的记录。
- 专用密钥执行 shell 命令返回 5，读取数据根以外的路径返回 5。

### 8.4 踩过的坑

- sshd 的 `command=` 选项值必须加引号，否则密钥被拒绝（认证失败，exit 255）。
- 执行器的 FreeCAD 进程以 `freecad-node` 用户运行时崩溃：FreeCAD 安装目录不可写，并且要求可写的 HOME。服务改为 root 运行，数据根仍是唯一可写路径。这是 2026-12-02 确认的方案，`freecad-node` 用户保留但不再使用。
- 执行器默认的 runner 路径按仓库布局计算，节点布局不同，因此 worker 显式传入 `runner`。
- FreeCAD 的 `Application unexpectedly terminated` 在 `HOME` 不可写时出现，exit 码不明确，需要看 stderr 首行。

### 8.5 定期清理与内存限制（2026-12-04，待部署）

仓库里已有文件，生产节点上还没有安装。部署前节点仍是旧状态：没有清理任务，`MemoryMax=1200M`。

**为什么要做**

- 节点每个建模步骤都会留下 `jobs/results/<id>.json` 和 `jobs/logs/<id>.log`，FreeCAD 覆盖保存模型时还会留下 `.FCBak`。没有任何东西删除它们。
- 磁盘并不紧张：40 GB 盘用了 13 GB，节点数据目录约 2 MB，每次建模约增加几十 KB。清理的目的是不让它无限增长，不是抢救空间。
- 内存才是紧的：物理内存 940 MB，系统和面板进程常驻约 550 MB，可用约 390 MB。旧的 `MemoryMax=1200M` 大于物理内存，服务自己的限制永远触发不到。节点有 3 GB swap（当前用量 0），FreeCAD 内存涨上去时先挤占其他进程的页缓存、再进入 swap，整机变慢；耗尽后由系统 OOM 选进程杀，不一定杀 FreeCAD。限制调到物理内存以内，是为了让出问题的是 FreeCAD 任务本身。

**清理规则**（`deploy/freecad-node/cleanup.py`，每天 03:30 左右由 `freecad-node-cleanup.timer` 触发）

| 删除 | 保留期 | 原因 |
|---|---|---|
| `jobs/results/fc-*.json` | 7 天 | 只在一次建模的轮询期间读取，web 端最长等 1 小时 |
| `jobs/logs/fc-*.log` | 7 天 | 同上。失败步骤的日志末尾已复制进 web 端任务记录；读不到按空日志处理，不报错 |
| `models/*.<时间戳>.FCBak` | 3 天 | FreeCAD 自动生成的备份，没有读取方 |

不会删除：`.FCStd` 模型、`models/previews/` 预览图、导出的 GLB/STEP/STL、`queue/` 和 `running/`、任何符号链接和目录。历史会话的结果页还要读模型和预览图，所以这些不删。代价是 `models/` 会一直增长，需要定期人工查看；节点磁盘用到 70% 以上时再决定怎么处理。

保留天数不能小于 1 天，数据目录里没有 `jobs/results` 时拒绝执行，避免配置写错时删到别处。

**内存限制**：`MemoryHigh=550M`（超过后内核限速并回收，进程变慢但不被杀），`MemoryMax=700M`（超过才终止）。已知 FreeCAD 单次运行峰值约 380 MB。风险：更大的模型（如涡扇）峰值可能超过 700 MB，那个任务会被杀并报失败，其他服务不受影响。部署后观察 `systemctl show freecad-node -p MemoryPeak`（systemd 255 以上显示峰值）或 `/sys/fs/cgroup/system.slice/freecad-node.service/memory.peak`，必要时调高 `MemoryMax`。

**部署步骤**（在节点上以 root 执行；仓库文件先同步到 `/opt/freecad-node/deploy/freecad-node/`）

```sh
# 1. 先看清理会删什么（只统计，不删除）
AICAD_DATA_DIR=/opt/freecad-node/data/freecad python3 /opt/freecad-node/deploy/freecad-node/cleanup.py --dry-run

# 2. 安装清理任务
cp /opt/freecad-node/deploy/freecad-node/freecad-node-cleanup.service /etc/systemd/system/
cp /opt/freecad-node/deploy/freecad-node/freecad-node-cleanup.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now freecad-node-cleanup.timer
systemctl list-timers freecad-node-cleanup.timer      # 确认下次触发时间
systemctl start freecad-node-cleanup.service          # 手动跑一次，确认退出码 0
journalctl -u freecad-node-cleanup.service -n 5 --no-pager

# 3. 更新内存限制。先确认没有正在执行的建模，否则这一步会中断它
ls /opt/freecad-node/data/freecad/jobs/queue /opt/freecad-node/data/freecad/jobs/running   # 应当都是空的
cp /etc/systemd/system/freecad-node.service /etc/systemd/system/freecad-node.service.bak-20261204
cp /opt/freecad-node/deploy/freecad-node/freecad-node.service /etc/systemd/system/freecad-node.service
systemctl daemon-reload
systemctl restart freecad-node
systemctl show freecad-node -p MemoryHigh -p MemoryMax   # 期望 576716800 和 734003200
journalctl -u freecad-node -n 3 --no-pager               # 期望 "executor ready"
```

**回滚**：`cp /etc/systemd/system/freecad-node.service.bak-20261204 /etc/systemd/system/freecad-node.service && systemctl daemon-reload && systemctl restart freecad-node`；清理任务用 `systemctl disable --now freecad-node-cleanup.timer` 停用。已被删除的结果、日志和备份文件不可恢复，但它们不影响页面功能。
