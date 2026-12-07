# 部署到北京 CVM（cad.agent2agent.chat）

> [!IMPORTANT]
> 生产机是 **43.143.216.99**，即腾讯云 CVM `aicad-app-cvm`（实例 ID `ins-buh461il`，北京三区，内网 10.10.1.6）。`cad.agent2agent.chat` 解析到该 IP，证书和 `/healthz` 都由它提供。
> 81.70.186.83 是另一台腾讯云轻量服务器「宝塔Linux面板-QJQq」（实例 ID `lhins-ikd4pz3e`），**不是生产机**，不要部署到它。FreeCAD 执行节点的地址由 `FREECAD_NODE_HOST` 指定。

服务器：43.143.216.99。应用监听 `127.0.0.1:8000`，由 Caddy 在 443 上反向代理并做 HTTPS 与门禁。

## 一、服务器一次性准备

```sh
# 系统用户与目录
useradd --system --home /opt/harness_CAD --shell /usr/sbin/nologin harnesscad
mkdir -p /opt/harness_CAD /etc/harness_cad /var/log/harness_cad
chown -R harnesscad:harnesscad /opt/harness_CAD /var/log/harness_cad

# uv（用于建 Python 3.12 虚拟环境）
curl -LsSf https://astral.sh/uv/install.sh | sh   # 按官方说明安装到 /usr/local/bin 或 harnesscad 可执行路径
```

## 二、拉取代码并安装依赖

```sh
git clone -b deploy/combined https://github.com/Sam-run/harness_CAD.git /opt/harness_CAD
cd /opt/harness_CAD
uv sync --locked --no-dev --python 3.12
chown -R harnesscad:harnesscad /opt/harness_CAD
```

## 三、写入环境变量

```sh
cp .env.example /etc/harness_cad/app.env
chmod 600 /etc/harness_cad/app.env
chown harnesscad:harnesscad /etc/harness_cad/app.env
# 编辑 app.env，填入真实值。PG 密码从本机 cloud.env 复制，不要写进 Git。
```

## 四、启动应用

```sh
cp deploy/cad-agent2agent.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cad-agent2agent
curl -s http://127.0.0.1:8000/healthz    # 应返回 {"status":"ok"}
```

## 五、安装 Caddy 并配置门禁

```sh
# 安装 Caddy（官方 apt 源或二进制，按 caddyserver.com 说明）
cp deploy/Caddyfile /etc/caddy/Caddyfile

mkdir -p /etc/systemd/system/caddy.service.d
cat > /etc/systemd/system/caddy.service.d/override.conf <<'EOF'
[Service]
Environment=GATE_USER=<用户名>
Environment=GATE_PASSWORD_HASH=<caddy hash-password 生成的哈希>
EOF
systemctl daemon-reload
systemctl restart caddy
```

生成哈希：`caddy hash-password --plaintext '<密码>'`

## 六、防火墙

- 放行 80、443（Caddy 证书签发与 HTTPS）。
- 放行 22，并限制为办公 IP。
- 不放行 8000、宝塔面板端口。

## 七、自动部署与 cad-deploy 的安装

推送到 `deploy/combined` 后，[deploy.yml](../.github/workflows/deploy.yml) 会把当前提交打成代码包，用 `deployci` 账号经 SSH 上传到服务器，再执行 `sudo -n /usr/local/sbin/cad-deploy <代码包>`。该脚本备份当前目录、同步代码、重启服务并检查 `/healthz`，任一步失败都回滚到备份。

脚本源文件是 [cvm-deploy.sh](cvm-deploy.sh)，但**服务器上运行的是 `/usr/local/sbin/cad-deploy` 这份副本**。副本由 root 所有，`deployci` 无权修改，这是有意的：CI 密钥泄露时，攻击者也不能通过改部署脚本取得 root。代价是脚本本身的改动不会随部署自动生效，必须在服务器上手动安装。

### 登录服务器

手动操作（安装脚本、看日志）从本机以 `ubuntu` 登录生产机，密钥是 `~/.ssh/aicad_cvm`。本机 `~/.ssh/config` 里加一条：

```
Host 43.143.216.99
    User ubuntu
    IdentityFile ~/.ssh/aicad_cvm
```

之后直接 `ssh 43.143.216.99` 即可。对应的公钥已经在服务器 `ubuntu` 用户的 `~/.ssh/authorized_keys` 里。

这个账号和 CI 用的 `deployci` 是两个账号（CI 的私钥存在 GitHub Secrets 里，见 [deploy.yml](../.github/workflows/deploy.yml)）。`ubuntu` 在 `sudo` 组里，可以免密 `sudo`（2026-12-06 已在服务器上核实），下面写 `sudo` 的命令直接执行即可。

### 首次安装

```sh
# 在本机上传到服务器的 /tmp
scp deploy/cvm-deploy.sh 43.143.216.99:/tmp/cvm-deploy.sh

# 登录服务器（ssh 43.143.216.99）后，以 root 执行
sudo install -m 0755 -o root -g root /tmp/cvm-deploy.sh /usr/local/sbin/cad-deploy
sudo sh -n /usr/local/sbin/cad-deploy && echo 语法OK
sha256sum /usr/local/sbin/cad-deploy deploy/cvm-deploy.sh   # 两个哈希应一致（后者在本机用 shasum -a 256）
rm /tmp/cvm-deploy.sh
```

CI 用 `sudo -n` 调用它，所以服务器上必须已配置让 `deployci` 免密执行 `/usr/local/sbin/cad-deploy`（配置在 `/etc/sudoers.d/`，仓库里没有留存，需要重建服务器时另行补上）。

依赖变化时，`cad-deploy` 还会调用 `/usr/local/sbin/aicad-install-deps`。这个路径写在 [cvm-deploy.sh](cvm-deploy.sh) 里，它的安装方式仓库里没有说明，可能对应 [install-deps.sh](install-deps.sh)，改动该文件后请先在服务器上确认再装。

### 什么时候要重新安装

只有 `deploy/cvm-deploy.sh` 或 `deploy/install-deps.sh` 本身有改动时才需要。只改应用代码（`app/`、`web/`、`prompts/` 等）不用动，CI 会照常打包部署。

**改了这两个脚本的提交，说明里写一句"需要在服务器重新安装 cad-deploy"**，并在推送前先装好，否则推送触发的部署仍跑旧脚本。

例：2026-12-04 的 `039c120` 把健康检查从"固定 `sleep 3` 后检查一次"改成"最多轮询 60 秒"。2026-12-06 的一次部署（`3f1017e`）失败时，日志里仍是旧脚本的行为（没有等待、直接 `curl` 被拒绝后回滚），说明修复没有装到服务器上。

### 确认服务器上的版本

```sh
sha256sum /usr/local/sbin/cad-deploy      # 与本机 shasum -a 256 deploy/cvm-deploy.sh 对比
grep -c HEALTH_TIMEOUT /usr/local/sbin/cad-deploy   # 新版为 4，旧版为 0
```

### 部署失败时

CI 日志只显示脚本的最后几行。要看服务本身为什么没起来，在服务器上执行（也可以在本机直接 `ssh 43.143.216.99 'sudo journalctl -u cad-agent2agent -n 80 --no-pager'`）：

```sh
sudo journalctl -u cad-agent2agent -n 80 --no-pager
```

## 八、验证

```sh
curl -I https://cad.agent2agent.chat/healthz            # 未带门禁账号应返回 401
curl -u <用户名>:<密码> https://cad.agent2agent.chat/healthz   # 应返回 {"status":"ok"}
```

## 九、FreeCAD 执行节点的自动部署

节点（地址由 `FREECAD_NODE_HOST` 指定，不是生产机 43.143.216.99）上跑的是 `/opt/freecad-node/{mcp,runtime,deploy}`，和 CVM 上的 `/opt/harness_CAD` 是两份独立的代码。CVM 的 `cad-deploy` 不碰节点，节点由 [deploy.yml](../.github/workflows/deploy.yml) 的 `deploy-node` job 单独更新。

### 流程

推送到 `deploy/combined` 后，`deploy-node` 与 `deploy` 同时运行。它只打包 `mcp/freecad-mcp/freecad_mcp`、`runtime/freecad`、`deploy/freecad-node` 三个目录，上传到节点，再执行 `sudo -n /usr/local/sbin/freecad-node-deploy <代码包>`。脚本源文件是 [freecad-node/node-deploy.sh](freecad-node/node-deploy.sh)，节点上运行的是安装到 `/usr/local/sbin/` 的那份副本，root 所有，部署账号不能改，原因同第七节。

脚本的行为：

- **只改 `runtime/`**（几何、校验、导出等 FreeCAD 侧代码）：同步文件，不重启。执行器每个任务新起一个 `freecadcmd` 子进程，下一个任务就加载新文件。排队和执行中的任务不受影响。
- **改了 `mcp/` 或 `deploy/freecad-node/worker.py`**：要重启 `freecad-node`，worker 才会加载新代码。重启会中断正在执行的任务，所以队列或执行中不为空时脚本退出（退出码 3），不改任何文件，空闲后在 Actions 里重新运行即可。重启后等日志出现 `executor ready`，30 秒内没出现就回滚。
- **只改 `guard.py` 或 `cleanup.py`**：同步文件，不重启。它们每次被 SSH 连接或定时器新起进程。
- **改了 `.service` 或 `.timer`**：同步到仓库副本，但不自动安装到 `/etc/systemd/system/`，日志里提示人工处理。单元里有内存限制等，换之前要人看过。
- **没有变化**：直接退出，不备份。
- **安全校验**：解压之前先检查代码包，所有路径必须在上面三个目录之下，不能有绝对路径、`..`、符号链接和硬链接。部署账号的密钥泄露时，也写不出这三个目录以外的文件。
- **备份与回滚**：每次部署前把这三个目录打成 `/opt/freecad-node/backup/code-<时间>.tar.gz`，保留最近 5 份。同步或重启失败时用它回滚。`data/` 和 FreeCAD 本体 `/opt/freecad` 不在同步范围内。

### 节点上一次性准备

用有 root 权限的账号登录节点（登录方式见节点的管理员记录，不要用 `FREECAD_NODE_KEY_PATH` 那把受限密钥）。

```sh
# 1. 依赖。脚本用 rsync 比较和同步
command -v rsync || apt-get install -y rsync        # CentOS 系用 yum install -y rsync

# 2. 部署账号：只用于部署，不能交互登录以外的用途，没有密码
useradd --system --create-home --home-dir /home/nodedeploy --shell /bin/sh nodedeploy
install -d -m 700 -o nodedeploy -g nodedeploy /home/nodedeploy/.ssh

# 3. 安装脚本（在本机把 deploy/freecad-node/node-deploy.sh 传到节点的 /tmp 之后）
install -m 0755 -o root -g root /tmp/node-deploy.sh /usr/local/sbin/freecad-node-deploy
sh -n /usr/local/sbin/freecad-node-deploy && echo 语法OK
sha256sum /usr/local/sbin/freecad-node-deploy        # 与本机 shasum -a 256 deploy/freecad-node/node-deploy.sh 对比，应一致

# 4. 只允许 nodedeploy 免密执行这一个脚本
cat > /etc/sudoers.d/freecad-node-deploy <<'SUDO'
nodedeploy ALL=(root) NOPASSWD: /usr/local/sbin/freecad-node-deploy /tmp/freecad-node-*.tar.gz
SUDO
chmod 440 /etc/sudoers.d/freecad-node-deploy
visudo -cf /etc/sudoers.d/freecad-node-deploy

# 5. 备份目录
install -d -m 700 -o root -g root /opt/freecad-node/backup
```

本机生成一对只给 CI 用的密钥，私钥只放进 GitHub Secrets，不留在本机：

```sh
ssh-keygen -t ed25519 -N '' -C 'github-actions-freecad-node' -f /tmp/node_deploy_key
cat /tmp/node_deploy_key.pub        # 把这一行写进节点的 /home/nodedeploy/.ssh/authorized_keys
```

节点上 `authorized_keys` 里这一行前面加限制（只能执行 sudo 脚本和 scp 上传到 /tmp，不开终端和转发）：

```
restrict ssh-ed25519 AAAA...  github-actions-freecad-node
```

`restrict` 会关掉端口转发、X11、agent 转发和 pty，但保留 scp 和执行命令，足够 CI 使用。

### GitHub Secrets

仓库 Settings → Secrets and variables → Actions 里新增四个。四个没配全时 `deploy-node` 自动跳过，不影响 CVM 部署。

| Secret | 内容 |
| --- | --- |
| `NODE_SSH_KEY` | 上面生成的私钥，整个文件内容 |
| `NODE_HOST` | 节点地址，和 CVM 的 `.env` 里 `FREECAD_NODE_HOST` 相同 |
| `NODE_HOST_KEY` | 节点的主机公钥一行，如 `ssh-ed25519 AAAA...`。在本机用 `ssh-keyscan -t ed25519 <节点地址>` 取，**要和 `FREECAD_NODE_KNOWN_HOSTS` 文件里记的指纹核对一致**，不要直接信任 keyscan 的结果 |
| `NODE_USER` | `nodedeploy` |

配完删掉本机的 `/tmp/node_deploy_key*`。

### 验证

首次配置后，在 Actions 里手动运行 `deploy`（workflow_dispatch），看 `deploy-node` 的日志。节点上：

```sh
ls -l /opt/freecad-node/backup/                              # 有 code-<时间>.tar.gz 说明脚本跑过
sha256sum /opt/freecad-node/runtime/freecad/geometry/ops.py  # 与本机同一文件的 shasum -a 256 一致
systemctl is-active freecad-node                             # active
```

### 什么时候要重新安装节点上的脚本

只有 `deploy/freecad-node/node-deploy.sh` 本身有改动时。和第七节一样，改了它的提交要在说明里写"需要在节点重新安装 freecad-node-deploy"，并在推送前先装好，否则推送触发的部署仍跑旧脚本。安装后用 `sha256sum` 与仓库里的文件对比。

### 回滚

```sh
ls -1t /opt/freecad-node/backup/                              # 选一份
tar -xzf /opt/freecad-node/backup/code-<时间>.tar.gz -C /opt/freecad-node
systemctl restart freecad-node                                # 只有当时改了 mcp/ 或 worker.py 才需要
```
