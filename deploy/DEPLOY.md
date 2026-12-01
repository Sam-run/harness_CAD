# 部署到北京轻量服务器（cad.agent2agent.chat）

服务器：81.70.186.83（北京，宝塔镜像，Ubuntu 系）。应用监听 `127.0.0.1:8000`，由 Caddy 在 443 上反向代理并做 HTTPS 与门禁。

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
git clone -b deploy/cad-agent2agent https://github.com/Sam-run/harness_CAD.git /opt/harness_CAD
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

## 七、验证

```sh
curl -I https://cad.agent2agent.chat/healthz            # 未带门禁账号应返回 401
curl -u <用户名>:<密码> https://cad.agent2agent.chat/healthz   # 应返回 {"status":"ok"}
```
