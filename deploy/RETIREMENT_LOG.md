# 腾讯云 Web 服务下架记录与恢复指南

记录时间：2026-12-29（含 2026-12-17 镜像创建）。

本次下架将 `https://cad.agent2agent.chat/` 切换为由 `main` 分支通过 GitHub Pages 托管静态安装介绍页（`web/install.html`），并下架原 Web 服务依赖的腾讯云计算、存储与日志资源。所有密钥、密码均不写入本文件；本地 `.env` 保持未动。

---

## 一、腾讯云后台操作记录

### 1. DNSPod 域名解析（`agent2agent.chat`）

- 控制台：`https://console.cloud.tencent.com/cns/detail/agent2agent.chat/records`
- 操作：将主机记录 `cad` 原 `A` 记录（`43.143.216.99`，TTL `600`）修改为：
  - 主机记录：`cad`
  - 记录类型：`CNAME`
  - 线路类型：`默认`
  - 记录值：`sam-run.github.io`
  - TTL：`600`
  - 状态：`启用`（最后操作时间 `2026-12-29 13:14:50`）
- 保护核验：同域名下另 2 条记录（`3d`、`_dnsauth.3d`）未改动。

### 2. CVM 自定义镜像（保留）

- 创建时间：2026-12-17
- 控制台：`https://console.cloud.tencent.com/cvm/image/index?rid=8`
- 镜像 ID：`img-9yxz44ll`
- 镜像名称：`aicad-app-cvm-retire-20261217`
- 地域：北京（`ap-beijing`）
- 来源：`ins-buh461il`（`aicad-app-cvm`，Ubuntu Server 22.04 LTS 64位，系统盘 50GiB，创建过程未停机）
- 2026-12-29 复核状态：`正常`（注意：镜像为 2026-12-17 快照，2026-12-22 线上部署过提交 `57ca4ad`，恢复起机后重新部署一次即可同步最新代码）

### 3. CVM 实例与公网 IP（已销毁 / 释放）

- 实例 ID：`ins-buh461il`（`aicad-app-cvm`，北京三区，原内网 `10.10.1.6`，原公网 `43.143.216.99` / `eip-34wkjmi7`，原系统盘 `disk-cwg94ef5`）
- 操作：在 `https://console.cloud.tencent.com/cvm/instance?rid=8` 执行 `销毁/退还` -> `立即销毁`（勾选立即释放关联公网 IP 与按量云盘）。
- 复核结果：
  - `https://console.cloud.tencent.com/cvm/instance/index?rid=8`：实例已从列表消失（显示 `还未选购云服务器?`）。
  - `https://console.cloud.tencent.com/vpc/ip?rid=8`：北京公网 IP 列表 `共 0 条`，`eip-34wkjmi7`（`43.143.216.99`）已释放。

### 4. 对象存储 COS（已清空并删除）

- 桶名：`aicad-cad-1305146123`（地域 `ap-guangzhou`，原大小约 `139.89 MB`）
- 操作：在 `https://console.cloud.tencent.com/cos5/bucket` 清空桶内全部对象与文件碎片后删除存储桶。
- 复核结果：再次访问该桶提示 `存储桶不存在`（`NoSuchBucket`）。
- 保护核验：同账号下无关桶 `agent-3d-1305146123`（`ap-guangzhou`）与 `storyforge-1305146123`（`ap-beijing`）未改动。

### 5. 日志服务 CLS（已删除）

- 日志集：`harness-cad`（`440d7b71-6490-4327-958c-6170ae639053`，`ap-beijing`）
- 日志主题：`cad-app`（`20918012-827c-46c9-85ca-1f3f08e91158`，`ap-beijing`）
- 操作：在 `https://console.cloud.tencent.com/cls/topic?rid=8` 删除日志主题 `cad-app`，随后在 `管理日志集` 删除空日志集 `harness-cad`。
- 复核结果：北京地域日志主题与日志集均显示 `共 0 条`。

### 6. 前端性能监控 RUM（已删除）

- 应用：`160334.harness_CAD`（上报 ID `LlrK1ijxoow4POG70G`）
- 操作：在 `https://console.cloud.tencent.com/monitor/rum/manage?currentTab=projects-manage` 删除该应用。
- 复核结果：`https://console.cloud.tencent.com/monitor/rum` 列表仅剩 `160285.Agent Design Pattern 3D`（`共 1 条`，未改动）。

### 7. 访问管理 CAM 子用户（已禁用密钥）

- 子用户：`aicad-app`（UIN `300000540616`，备注 `harness_CAD Web 应用（cad.agent2agent.chat）专用`）
- 操作：在 `https://console.cloud.tencent.com/cam/user` 检查权限策略（仅含 `QcloudCLSReadOnlyAccess`、`aicad-cls-uploader`、`aicad-cad-cos-rw`、`QcloudPostgreSQLFullAccess`），确认无其他项目共用后，将名下全部 2 组 API 密钥设为 `已禁用`。
- 保护核验：`3d-agent` 子用户未改动。

### 8. 包年包月资源处理状态（已停用自动续费，退费订单待确认）

以下两项为包年包月实例，已核实均未开启自动续费；因退还涉及退费确认订单，已停留在提交前供手动决定：

| 资源 | 地域 / 配置 | 到期时间 | 当前操作与状态 |
| --- | --- | --- | --- |
| PostgreSQL `postgres-qaecmosq`（`aicad-pg`） | 北京（主六区/备七区），原内网 `10.10.1.17:5432` | `2027-01-01 23:58:53` | 续费方式为 `手动续费`（未开启自动续费）。点击 `立即销毁` 会打开 `buy.cloud.tencent.com/refund/check`，未提交退还订单。 |
| Lighthouse `lhins-ikd4pz3e`（`宝塔Linux面板-QJQq`） | 北京，原 FreeCAD 执行节点 `81.70.186.83` | `2027-02-01 11:31:31` | 未勾选自动续费。`退还实例` 弹窗显示进入待回收 15 天、预计退还 `¥ 42.58` 至账户余额，未提交退还订单。 |

---

## 二、GitHub 侧与静态页配置

- **`main` 分支**：新增 `.github/workflows/pages.yml`，在 `push` 到 `main`（改动 `web/**` 或工作流本身）时自动将 `web/install.html`（作为 `index.html`）与 `web/static/xhs-qr.png` 部署至 GitHub Pages。
- **GitHub Pages 配置**：`Sam-run/harness_CAD` 已启用 `workflow` 模式，绑定自定义域名 `cad.agent2agent.chat` 并开启强制 HTTPS（证书状态 `approved`）。
- **`deploy/combined` 分支**：[.github/workflows/deploy.yml](../.github/workflows/deploy.yml) 已停用 `push` 自动触发，仅保留 `workflow_dispatch`。

---

## 三、日后恢复完整 Web 服务步骤

1. **从镜像恢复 CVM**：在控制台「镜像」页使用 `img-9yxz44ll`（北京）创建新实例，绑定新公网 IP，安全组放行 80/443 与受限 22（不放行 8000 和宝塔端口）。镜像内已包含 `/opt/harness_CAD`、`/etc/harness_cad/app.env`、Caddy 与 `/usr/local/sbin/cad-deploy`。
2. **重建数据与存储**：
   - 新建北京 PostgreSQL 实例；应用启动时会自动执行 `app/db/schema.sql` 建表。
   - 新建 `ap-guangzhou` COS 桶；在 CAM 为 `aicad-app` 启用或新建 API 密钥，并确保策略对新桶授权。
   - 如需 CLS 日志，新建北京日志主题并更新配置；如需 E2B 沙箱，确认沙箱密钥有效。
   - 若需要 FreeCAD 远程执行节点，准备好节点主机及 SSH 密钥。
3. **更新服务器环境变量**：登录新 CVM 更新 `/etc/harness_cad/app.env` 中的 `DATABASE_URL`、`COS_*`、`CLS_*`、`FREECAD_NODE_*` 等配置后执行 `sudo systemctl restart cad-agent2agent`，验证 `http://127.0.0.1:8000/healthz` 返回 `{"status":"ok"}`。
4. **切回域名解析**：停用 GitHub Pages 自定义域名（或在 DNSPod 将 `cad.agent2agent.chat` 改回新 CVM 公网 IP 的 `A` 记录），等待 Caddy 自动签发证书。
5. **更新 GitHub Secrets 并恢复部署**：在仓库 Settings 中更新 `CVM_HOST`、`CVM_HOST_KEY`（核对新机器 `/etc/ssh/ssh_host_ed25519_key.pub`）、`CVM_USER`、`CVM_SSH_KEY`（如丢失需重配），手动运行一次 `deploy` 工作流确认同步到最新代码后再恢复 `deploy.yml` 的 `push` 触发。
