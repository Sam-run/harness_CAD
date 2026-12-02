# 部署到腾讯云 CVM（cad.agent2agent.chat）

部署目标：新 CVM `43.143.216.99`（`ins-buh461il`，aicad-app-cvm，北京三区，内网 `10.10.1.6`，VPC `aicad-vpc`）。应用监听 `127.0.0.1:8000`，由 Caddy 在 443 上反向代理并做 HTTPS 与门禁。

`81.70.186.83` 是 FreeCAD 执行环境，不部署 Web 服务。FreeCAD 的安装和验证见 `docs/ops/freecad-runbook.md`。

## 〇、部署前检查

FreeCAD 执行节点 `81.70.186.83` 已接入，部署 web 服务前先确认它可用：

```sh
# 本机：专用密钥只能执行 guard，ping 应返回 0
ssh -i ~/.config/harness_cad/freecad_node_key -o IdentitiesOnly=yes -o BatchMode=yes root@81.70.186.83 ping
```

节点的组成和访问控制见 `docs/ops/freecad-runbook.md` 第 8 节。

在本机对将要推送的代码做以下检查，全部通过再部署：

1. `uv lock --check`：锁文件与 `pyproject.toml` 一致。
2. `.venv` 下 `pytest tests/unit`：204 项通过（2026-12-02）。
3. `Settings().missing_required()` 为空：`.env` 中 `KIMI_*`、`E2B_*`、`DATABASE_URL`、`COS_*` 均已填写。
4. 待提交文件的敏感信息扫描：不含 `.env` 中的密钥、`AKID…`、`ark_…`、`e2b_…` 格式字符串。

部署后还需要在服务器上完成第七节的验证。

## 〇-2、FreeCAD 节点连接配置（web 服务所需）

web 服务通过 SSH 访问节点，需要三项配置，都写在 `/etc/harness_cad/app.env`：

```sh
FREECAD_NODE_HOST=81.70.186.83
FREECAD_NODE_KEY_PATH=/etc/harness_cad/freecad_node_key
FREECAD_NODE_KNOWN_HOSTS=/etc/harness_cad/known_hosts
```

- `freecad_node_key` 是专用私钥，权限 600，属主 `harnesscad`。不要使用管理员密钥。公钥已在节点上绑定 guard，见 runbook 第 8.2 节。
- `known_hosts` 固定节点的主机指纹（`ssh-keyscan 81.70.186.83` 的结果，经核对后写入）。`StrictHostKeyChecking=yes`，指纹变化时连接会被拒绝。

## 一、服务器一次性准备

在 CVM 上先确认系统版本和已有状态：

```sh
cat /etc/os-release
systemctl is-active cad-agent2agent caddy 2>/dev/null
ls /opt/harness_CAD 2>/dev/null
```

如果 `cad-agent2agent` 和 Caddy 已在运行，直接进入第二节做更新，不重复创建用户。

```sh
# 系统用户与目录
useradd --system --home /opt/harness_CAD --shell /usr/sbin/nologin harnesscad
mkdir -p /opt/harness_CAD /etc/harness_cad /var/log/harness_cad
chown -R harnesscad:harnesscad /opt/harness_CAD /var/log/harness_cad

# uv（用于建 Python 3.12 虚拟环境）
curl -LsSf https://astral.sh/uv/install.sh | sh   # 按官方说明安装到 /usr/local/bin 或 harnesscad 可执行路径
```

## 二、拉取代码并安装依赖

首次部署：

```sh
git clone -b feat/web-pydantic-ai https://github.com/Sam-run/harness_CAD.git /opt/harness_CAD
```

已存在时更新（只允许快进，不覆盖服务器上的改动）：

```sh
cd /opt/harness_CAD
git fetch origin
git checkout feat/web-pydantic-ai
git pull --ff-only origin feat/web-pydantic-ai
```

然后安装依赖。

2026-12-02 实测：CVM 访问 `files.pythonhosted.org` 的下载速度约 7 KB/s，`uv sync` 下载 110 个包需要 20 分钟以上，并且会卡住。CVM 访问腾讯云 PyPI 镜像 `mirrors.tencent.com` 约 1.8 MB/s。因此在 CVM 上改用下面的方式：

```sh
# 1. 从已提交的 uv.lock 导出带哈希的精确版本（在能访问 PyPI 的机器上做，或在 CVM 上用 uv export --locked）
uv export --locked --no-dev --no-emit-project --no-header --no-annotate -o /tmp/req-locked.txt

# 2. 用 root 建 venv（harnesscad 不能在 /opt 下建目录），再交给 harnesscad
uv venv --python 3.12 /opt/harness_CAD.venv-new
chown -R harnesscad:harnesscad /opt/harness_CAD.venv-new

# 3. 用 uv 装，指定腾讯云镜像；--require-hashes 保证每个包与 lockfile 一致
uv pip install --python /opt/harness_CAD.venv-new/bin/python --no-deps --require-hashes \
  -r /tmp/req-locked.txt --index-url https://mirrors.tencent.com/pypi/simple

# 4. 把 venv 放到代码目录下
mv /opt/harness_CAD.venv-new /opt/harness_CAD/.venv
```

注意：`uv venv` 创建的 `python` 链接指向 root 的 uv 目录（`/tmp/...` 或 `/root/...`），`harnesscad` 访问不到，服务会以 `203/EXEC` 失败。把解释器复制到可读的路径（例如 `/opt/python312`），再把 `.venv/bin/python` 指过去。

服务的 `ExecStart` 使用 `.venv/bin/python -m uvicorn`，不要用 `.venv/bin/uvicorn`：脚本的 shebang 是绝对路径，搬动 venv 后会失效。

## 三、写入环境变量

```sh
cp .env.example /etc/harness_cad/app.env
chmod 600 /etc/harness_cad/app.env
chown harnesscad:harnesscad /etc/harness_cad/app.env
# 编辑 app.env，填入真实值。PG 密码从本机 ~/.config/harness_cad/cloud.env 复制，不要写进 Git。
```

变量名与 `.env.example` 一致：LLM 为 `KIMI_BASE_URL`、`KIMI_MODEL`、`KIMI_API_KEY`，`LLM_PROVIDER=kimi`。不要用 `~/.dsh/.env` 里的 `llm_url`、`llm_model`、`llm_key`，它们属于 DeepSeek Harness。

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

门禁凭据只保存在 `override.conf`（权限 600）。如果 CVM 上已有 `/etc/caddy/gate.env`，把它改为 `EnvironmentFile=/etc/caddy/gate.env` 后只保留一种来源，不要两处同时配置。

## 六、防火墙

- 放行 80、443（Caddy 证书签发与 HTTPS）。
- 放行 22。不限制来源 IP（2026-12-02 决定）。
- 不放行 8000 和宝塔面板端口。

## 七、验证

```sh
curl -I https://cad.agent2agent.chat/healthz            # 未带门禁账号应返回 401
curl -u <用户名>:<密码> https://cad.agent2agent.chat/healthz   # 应返回 {"status":"ok"}
```

在 CVM 上还要确认：

1. PostgreSQL 可达：`10.10.1.17:5432` 在 `aicad-vpc` 内。本机不在该网络，无法替代这项检查。
2. Kimi 可达：`curl -sI https://api.moonshot.cn/v1` 有响应。
3. E2B 沙箱鉴权通过：应用发起一次沙箱调用，确认返回成功。

## 八、腾讯云资源与配置状态（2026-12-02）

本节只记录资源标识和状态，不记录任何密钥、密码或完整 Key 值。真实值只存在于本机 `.env`（未被 Git 跟踪）和服务器 `/etc/harness_cad/app.env`（权限 600）。

### 8.1 已在腾讯云创建的资源

| 资源 | 标识 | 地域 | 状态与备注 |
|---|---|---|---|
| 部署目标 CVM | `ins-buh461il`（aicad-app-cvm），公网 `43.143.216.99`，内网 `10.10.1.6` | 北京三区 | 部署目标。VPC 内，可访问 PostgreSQL。本机可用 `ssh root@43.143.216.99` 登录（密钥 `~/.ssh/aicad_cvm`，已在 `~/.ssh/config` 配置），也可用 `ubuntu` 账号登录（sudo 免密）。SSH 登录问题已于 2026-12-02 解决（见 8.3 第 0 项） |
| FreeCAD 执行环境 | 轻量服务器 `lhins-ikd4pz3e`（宝塔Linux面板-QJQq），公网 `81.70.186.83`，内网 `10.2.0.5` | 北京 | 只运行 FreeCAD 1.1.4 与测试，不部署 Web 服务。系统 OpenCloudOS 6.6，本机默认 SSH 密钥可以 root 登录。FreeCAD 在 `/opt/freecad`，测试副本在 `/opt/aicad-verify` |
| 云解析 DNSPod | `cad.agent2agent.chat` A 记录，指向 `43.143.216.99` | — | 已生效（2026-12-02 解析核实）。域名有“解析套餐升级”提示，未处理 |
| 证书 | Let's Encrypt，`cad.agent2agent.chat`，到 2027-03-02 | — | 由 Caddy 自动签发与续期 |
| 私有网络 VPC | `aicad-vpc`（`vpc-0nnj0mxa`，10.10.0.0/16） | 北京 | 已创建，CVM 在其中 |
| 子网 | `aicad-subnet-1`（`subnet-5zdihasx`，10.10.1.0/24，北京三区） | 北京 | 已创建 |
| 安全组 | `aicad-pg-sg`（`sg-cae8j36l`），入站仅 10.10.0.0/16 的 TCP 5432 | 北京 | 已绑定 `aicad-pg` |
| PostgreSQL | `aicad-pg`（`postgres-qaecmosq`），PG 16.15，高可用版，1 核 2 GB，20 GB | 北京 | 运行中。内网 `10.10.1.17:5432`，无公网。自动备份有成功记录。包年包月，到期 2027-01-01 |
| 子用户 | `aicad-app`（UIN 300000540616），仅编程访问，无控制台登录 | — | 已关联策略 `QcloudPostgreSQLFullAccess` 与 `aicad-cad-cos-rw` |
| 自定义策略 | `aicad-cad-cos-rw`（策略 ID 296343277） | — | 允许 10 个 COS 操作，资源 `qcs::cos:ap-guangzhou:uid/1305146123:aicad-cad-1305146123/*` |
| COS 存储桶 | `aicad-cad-1305146123` | 广州 | 私有读写，多 AZ 冗余。用 `aicad-app` 密钥列桶验证返回 200 |
| Agent 沙箱工具 | `aicad-sandbox`（`sdt-aoq2jb9j`），类型 codeinterpreter，超时 86400 秒，网络沙箱内网 | 广州 | 控制台列表显示 0 条，但 SDK 能用该模板名创建沙箱，见 `docs/ops/freecad-runbook.md` 第 1 节 |
| Agent 沙箱 API Key | `e2b_` 格式，已写入 `E2B_API_KEY` | — | 尚未通过实际沙箱调用验证，见 8.3 第 3 项 |

门禁账号（Caddy `basic_auth`）的用户名为 `harness_cad`。密码哈希保存在服务器上（见第五节）。

### 8.2 项目 `.env` 状态

文件位置：项目根目录 `.env`，已被 `.gitignore` 忽略。同步到服务器 `/etc/harness_cad/app.env` 时权限为 600，属主 `harnesscad`。

| 变量 | 状态 | 来源 |
|---|---|---|
| `KIMI_BASE_URL` | 已填 | `https://api.moonshot.cn/v1`（Moonshot 官方，本机可达） |
| `KIMI_MODEL` | 已填 | `kimi-k3.1-pro` |
| `KIMI_API_KEY` | 已填 | Moonshot API Key |
| `LLM_PROVIDER` | `kimi` | 固定值 |
| `E2B_DOMAIN` | `ap-guangzhou.tencentags.com` | 沙箱控制台固定值 |
| `E2B_API_KEY` | 已填（`e2b_` 格式） | Agent 沙箱 API Keys |
| `SANDBOX_TOOL` | `aicad-sandbox` | 沙箱工具名 |
| `DATABASE_URL` | 已填（含密码） | 本机 `~/.config/harness_cad/cloud.env` 的 `PG_ADMIN_PASSWORD` |
| `COS_BUCKET` | `aicad-cad-1305146123` | 存储桶名 |
| `COS_REGION` | `ap-guangzhou` | 地域 |
| `COS_SECRET_ID` | 已填 | 子用户 `aicad-app` 编程访问密钥 |
| `COS_SECRET_KEY` | 已填 | 同上 |
| `AICAD_JOB_TIMEOUT` | `600` | 默认值 |
| `AI_CAD_THINKING` | 空 | 未设置 |

`ark_` 开头的内部格式 Key 不写入配置。

### 8.3 部署还需要的腾讯云操作

0. **CVM SSH 登录（已解决，2026-12-02）**：原因是服务器 `/root/.ssh/authorized_keys` 为空文件，`sshd` 本身允许 root 登录（`PermitRootLogin yes`）。处理方式：通过 `ubuntu` 账号（密钥 `~/.ssh/aicad_cvm`）用 sudo 把 `aicad_cvm.pub` 写入 `/root/.ssh/authorized_keys`，权限 600。`~/.ssh/config` 增加 `Host 43.143.216.99` 条目，指定 `IdentityFile ~/.ssh/aicad_cvm` 与 `IdentitiesOnly yes`。验证：`ssh root@43.143.216.99` 与 `ssh ubuntu@43.143.216.99` 均可登录。注意：不写用户名的 `ssh 43.143.216.99` 会以本机用户名 `shenzhu` 登录，服务器上没有该账号，仍会失败。
1. **PostgreSQL 网络**：CVM 在 `aicad-vpc` 内，理论上可直连 `10.10.1.17:5432`。在 CVM 上用 `pg_isready` 或 `psql` 验证。
2. **LLM 网关**：已切换为 Moonshot 官方地址。在 CVM 上验证出网到 `api.moonshot.cn` 可达。
3. **验证沙箱 Key**：应用发起一次建模请求，确认 E2B 鉴权通过。
4. **核实旧沙箱 Key**：`aicad-sandbox-key`（北京，创建于 2026-12-02 09:52:23）是否已删除，需在控制台确认。
5. **密钥轮换**：见 8.4。
6. **CVM 内存**：确认 CVM 规格。FreeCAD 不在该机运行，Web 服务的内存需求较小。
7. **防火墙**：22 与 8888 对全部 IPv4 开放，已确认不收紧到办公 IP（2026-12-02 决定）。
8. **域名解析套餐**：DNSPod 提示需要更新最新 DNS 服务器，更新前需确认影响。
9. **降低数据库权限**：`QcloudPostgreSQLFullAccess` 权限偏宽，可改为只针对 `aicad-pg` 的自定义策略。
10. **COS 存储桶级权限**：`aicad-cad-cos-rw` 只有对象路径资源。若列桶失败，再增加一条不带 `/*` 的存储桶资源。
11. **旧服务上的应用**：已完成（2026-12-02）。`81.70.186.83` 上的 `cad-agent2agent` 与 Caddy 已停止并禁用，该机只运行 `freecad-node`。

### 8.4 凭据安全事项

以下凭据的明文曾出现在对话或会话记录中，建议轮换：

- COS 密钥（子用户 `aicad-app`）的 SecretKey，曾在工具输出中出现。
- 沙箱 `ark_` 格式 Key（`aicad-sandbox-key`）的明文，曾出现在子代理会话文件中。
- 门禁密码，曾在对话中作为命令参数出现。
- `e2b_` 格式的 `E2B_API_KEY`，曾在对话中提供。

另外，子用户的旧密钥（以 `AKIDbCj7` 开头）仍处于启用状态。如果不再使用，建议删除。
