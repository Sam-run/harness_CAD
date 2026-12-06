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

这个账号和 CI 用的 `deployci` 是两个账号（CI 的私钥存在 GitHub Secrets 里，见 [deploy.yml](../.github/workflows/deploy.yml)）。下面凡是写 `sudo` 的命令，都要求 `ubuntu` 有 sudo 权限，这一点还没有核实，首次使用时先执行 `sudo -n true` 确认。

### 首次安装

```sh
# 在本机上传到服务器的 /tmp
scp deploy/cvm-deploy.sh 43.143.216.99:/tmp/cvm-deploy.sh

# 登录服务器（ssh 43.143.216.99）后，以 root 执行（ubuntu 需要有 sudo 权限，见上）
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
