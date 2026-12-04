# AI CAD Web 应用迁移技术文档

- 分支：`feat/web-pydantic-ai`（从 `main` 的 `c3ddfc3` 分出）
- 状态：草案，待确认标注“待验证”的项
- 日期：2026-12-01

## 1. 目标与非目标

**目标**

- 把 DeepSeek Harness 插件（`dsh-ai-cad`）迁移成独立 Web 应用。
- 底层 Agent 从 Node 编排改为 pydantic-ai。
- 页面可以切换会话。每新增一个会话，就在腾讯云沙箱里新建一个沙箱。
- 建模、校验、导出在沙箱内执行，不再依赖本机 FreeCAD.app。

**非目标（首版不做）**

- 用户登录。没有账号体系；同时使用的人靠浏览器 cookie 区分，见 6.1 的“会话归属与建模准入”。
- 沙箱调度、成本控制、配额告警。
- 新增 CAD 能力。功能与现有版本对齐。

## 2. 现状

| 部分 | 位置 | 说明 |
|---|---|---|
| 宿主 | DeepSeek Harness | 插件入口 `index.js`，依赖 preset、`cordis.patch.yml`、`plugin_manager` |
| 模型调用 | `lib/kimi.js`、`lib/analysis.js` | Kimi（moonshot）OpenAI 兼容接口，手写的 JSON 提取、校验、带错误重试 |
| 编排与工具 | `lib/tools.js`（684 行）、`lib/progress.js`（419 行） | 注册 7 个 Kimi 侧工具，推导 FreeCAD 任务进度 |
| 任务记录 | `lib/jobs.js`，`data/jobs/<job_id>/job.json` | 本地 JSON 文件，状态机见第 6.4 节 |
| 建模执行 | `mcp/freecad-mcp/`、`runtime/freecad/` | FreeCAD MCP（stdio）+ 任务队列（文件），每个任务起一个 `freecadcmd` |
| 契约 | `contracts/*.json` | 场景、计划、修复、自评的 JSON Schema，以及 FreeCAD 工具参数契约 |
| 提示词与技能 | `prompts/*.md`、`skills/*/SKILL.md` | 提示词给 Kimi，技能由 Harness 按需加载给主模型 |
| 前端 | `client-src/`（three.js），`client.js` 为构建产物 | 右侧结果页，通过 Harness 的 `workspaceFiles` 读清单 |

## 3. 目标架构

```mermaid
flowchart LR
  U["浏览器 Web 界面"] -->|HTTP 与 SSE| API["FastAPI 后端"]
  API --> AG["pydantic-ai Agent"]
  AG -->|OpenAI 兼容接口| LLM["Kimi k3.1 Pro"]
  API --> DB[("PostgreSQL：会话、任务")]
  API --> COS[("COS：附件、导出文件、预览图")]
  API --> SA["沙箱适配层"]
  SA -->|E2B 兼容 SDK| SB["腾讯云沙箱，每会话一个"]
  SB --> FC["FreeCAD 1.1 + FreeCAD 执行器"]
```

后端负责会话、任务状态、Agent 编排和文件搬运。沙箱只跑 FreeCAD，不接触模型和数据库。

## 4. 决策记录

| 编号 | 决策 | 理由 | 放弃的方案 |
|---|---|---|---|
| D1 | 后端整体改为 Python（FastAPI） | pydantic-ai 是 Python 库；复用 `mcp/freecad-mcp` 和 `runtime/freecad` 的 Python 代码 | Node 保留编排，pydantic-ai 作为 sidecar：两种语言的边界多，任务状态要跨进程同步 |
| D2 | Web 应用自建界面，不依赖 Harness | 会话切换、会话与沙箱 1:1 绑定，都需要应用自己管理 | 保留 Harness 插件形态：无法自定义会话与沙箱的关系 |
| D3 | 模型只用 Kimi k3.1 Pro（`kimi-k3.1-pro`），经 OpenAI 兼容网关，由 pydantic-ai 调用 | 产品范围已确认（见第 16 节）：只用这一个模型 | 保留 DeepSeek 切换：首版不需要，会增加测试和配置成本 |
| D4 | 每个会话 1:1 绑定一个沙箱 | 用户要求；FCStd 文件和 FreeCAD 进程状态归会话所有 | 按任务建沙箱：沙箱数量和创建耗时都会上升 |
| D5 | 沙箱在会话创建时建立，删除会话时销毁 | 切换会话不影响沙箱；删除前可以导出文件 | 任务结束即销毁：下一次修改要重新加载模型 |
| D6 | 腾讯云沙箱用 E2B 兼容 SDK（`e2b-code-interpreter`），外加适配层 | 官方文档给出的 Python 接入方式；适配层隔离 SDK 变动 | 直接调用云 API（AGS 控制面）：接口文档不完整，签名流程更复杂 |
| D7 | 会话和任务存 PostgreSQL，文件存 COS | 支持并发与多次重启；文件体积大，不适合放数据库 | SQLite 与本地目录：无法横向扩展，沙箱文件仍要单独搬运 |
| D8 | 沙箱网络用“沙箱内网”（默认） | 建模不需要外网；模型调用在后端进行。隔离更安全 | 公网：沙箱可直接访问外部，但增加攻击面和费用 |
| D9 | 契约（JSON Schema）保留为唯一来源 | MCP 与测试共用；Node 与 Python 两份实现容易漂移 | 改成 Pydantic 输出模型并丢弃 Schema 文件（已否决）：契约含自定义关键字和语义规则，生成的模型无法完整表达；再维护一份规则副本会与契约漂移 |
| D10 | 密钥只从环境变量读取 | 与现有约定一致；Web 应用不做密钥存储 | 数据库存密钥：首版不需要 |

## 5. 模块映射

| 现有文件 | 新位置 | 处理方式 |
|---|---|---|
| `index.js` | `app/main.py` | 改写为 FastAPI 应用入口 |
| `lib/kimi.js` | `app/llm/client.py` | 用 pydantic-ai 的 OpenAICompatibleProvider 加自定义 profile 替代，不用内置 Kimi 或 OpenAI 提供方：内置提供方会改写请求体（reasoning_effort、response_format），与 lib/kimi.js 的 thinking 与 max_completion_tokens 字段不一致。保留重试策略（见 6.2） |
| `lib/analysis.js` | `app/llm/agents.py`（`analyze_scene`、`create_plan`、`propose_repair`、`review_preview`） | 每类请求一个 Agent，`output_type` 为 `TextOutput`，输出 JSON 对象，由 `app/contracts` 的 `check_*` 在 `output_validator` 中校验 |
| `lib/contracts.js` | `app/contracts/` | `checkScene`、`checkPlan`、`normalizePlan`、`expectedSolids`、`diffPlans`、`checkRepair`、`checkReview` 逐个移植。JSON Schema 用 `jsonschema` 校验 |
| `lib/tools.js` | `app/agents/tools.py`（规划中，未实现） | 工具改为 pydantic-ai 的 `@agent.tool`。返回文本格式保持不变 |
| `lib/jobs.js` | `app/services/jobs.py` | 改为 PostgreSQL 读写，状态机不变 |
| `lib/progress.js` | `app/services/progress.py` | 进度数据来源从本地目录改为沙箱内的 FreeCAD 任务存储（见 6.3） |
| `lib/freecad-store.js` | `app/sandbox/store.py` | 通过沙箱文件 API 读取，不再读本地目录 |
| `lib/result.js` | `app/services/result.py` | 清单不再写成文件，改为 API 返回 JSON |
| `lib/images.js` | `app/services/attachments.py` | 图片上传到 COS，按 sha256 去重 |
| `lib/skill-provider.js`、`skills/` | `app/prompts/` | 技能内容拼入主 Agent 的系统提示，不再由 Harness 加载 |
| `prompts/*.md` | `app/prompts/` | 内容不变 |
| `contracts/*.json` | `contracts/` | 不变 |
| `mcp/freecad-mcp/` | 沙箱镜像内 | 执行器与任务存储保留。是否保留 MCP 层见 6.3 |
| `runtime/freecad/` | 沙箱镜像内 | 不变。`AICAD_FREECADCMD` 指向 Linux 上的 FreeCAD |
| `client-src/viewer.js`、`model.js`、`views.js`、`style.js`、`locale.js` | `web/src/` | 保留，与宿主无关 |
| `client-src/entry.js` | `web/src/` | 改写。去掉 Harness 的侧栏、文件读取和确认面板的“复制”流程，换成会话列表和 API 调用 |
| `scripts/check_env.py` | `scripts/check_env.py` | 检查项改为：模型密钥、腾讯云凭证、沙箱工具是否存在、镜像内 FreeCAD 能否运行 |
| `tests/py/` | `tests/` | 保留，多数用例可直接在沙箱镜像内运行 |
| `tests/js/` | 逐个重写为 pytest，或删除对应 Harness 的用例 | 见第 11 节 |

## 6. 后端设计

### 6.1 API

接口按会话和异步任务 ID（`task_id`）组织，不按 `job_id`。理由：当前代码里的分析、规划、建模都是 HTTP 异步调用，状态由 `async_tasks` 表保存（见 6.5）；`job_id`（`jobs` 表）是 CAD 任务的完整记录，与一次异步调用不是一一对应的。页面和对话都只需要知道“这次调用的结果”，因此沿用 `task_id`。这一做法是 2026-12-03 用户提出并采纳的，待用户复核。

| 方法与路径 | 作用 |
|---|---|
| `POST /api/sessions` | 新建会话 |
| `GET /api/sessions` | 未删除的会话列表（用于切换） |
| `GET /api/sessions/{id}` | 会话详情：对话记录 |
| `DELETE /api/sessions/{id}` | 软删除会话（沙箱销毁与 COS 导出待沙箱功能） |
| `POST /api/sessions/{id}/attachments` | 上传图片，返回 `sha256:` 形式的附件 ID |
| `POST /api/sessions/{id}/analyze` | 提交看图分析，返回 `ana-` 开头的任务 ID |
| `GET /api/sessions/{id}/analyze/{task_id}` | 分析结果（MechanicalScene） |
| `POST /api/sessions/{id}/analyze/{task_id}/dimensions` | 页面写回确认的尺寸；待确认项清零时自动开始规划 |
| `POST /api/sessions/{id}/plan` | 手动规划。有待确认尺寸时返回 409 |
| `POST /api/sessions/{id}/build` | 提交建模，返回 `build-` 开头的任务 ID |
| `GET /api/sessions/{id}/build/{task_id}` | 规划或建模的状态、步骤和结果 |
| `GET /api/sessions/{id}/build/{task_id}/files/{fmt}` | 读取建模导出的文件（`GLB`、`STL`、`STEP`、`FCStd`、`PNG`）。路径不由调用方给出，只能读本次导出清单里的文件 |
| `POST /api/sessions/{id}/build/{task_id}/repair` | 对失败步骤生成修复方案 |
| `POST /api/sessions/{id}/build/{task_id}/review` | 预览自评 |
| `POST /api/sessions/{id}/build/{task_id}/review-decision` | 用户对预览自评的决定（`accepted` 或 `skipped`） |
| `POST /api/sessions/{id}/chat` | 发送一条对话消息，返回 `waiting`（有澄清问题）或 `done` |
| `POST /api/sessions/{id}/chat/answers` | 提交澄清答案（采用候选值 或 跳过），续跑本轮 |

**会话归属与建模准入**（2026-12-04）

没有登录，但多人会同时使用，所以加了两层保护。

- 会话归属：首次请求时服务端下发 cookie `aicad_owner`（`own-` 加 32 位十六进制，HttpOnly、SameSite=Lax、保留一年，https 下加 Secure），`sessions.owner_id` 记录归属。会话的列表、读取、删除、分析、规划、建模、对话和文件读取都只认自己的会话，别人的会话返回 404。清掉 cookie 就看不到原来的会话。加这一列之前创建的会话 `owner_id` 为空，所有人都看不到，行和对话记录仍保留。
- 建模准入：`POST /build` 在提交前检查正在运行的建模任务数（`app/services/build_admission.py`）。同一会话已有 1 个返回 409；同一客户端地址达到 `BUILD_MAX_PER_CLIENT` 返回 429；全局达到 `BUILD_MAX_ACTIVE` 返回 503。429 和 503 带 `Retry-After: 30`。任务结束（成功、失败、超时）后名额自动释放。

限制：cookie 只区分使用者，不验证身份，拿到 cookie 的人就是这个使用者。计数只在当前进程内，与任务注册表一致。客户端地址取自 uvicorn 解析的 `X-Forwarded-For`（只信任本机反向代理），同一出口地址的人共用 `BUILD_MAX_PER_CLIENT` 个名额。准入只限制建模，分析、规划和对话仍不限流，会消耗模型额度。

**建模结果轮询**（2026-12-04）

建模提交后，后台每 2 秒通过 SSH 读取节点上各步骤的结果（`app/api/build.py` 的 `_wait_for_jobs`）。两点处理：

- 已经进入终态（`COMPLETED`、`FAILED`、`CANCELLED`）的步骤只读一次，之后不再读取。一批 12 步时，后期每轮只读还没结束的步骤，SSH 次数随之下降。
- SSH 连不上或读取超时，不再立即判整批失败：下一轮重试，连续 `POLL_MAX_TRANSIENT_FAILURES`（5）轮都失败才报“FreeCAD 节点暂时不可用”。成功读到一次就清零。配置错误、节点拒绝执行这类重试也不会好的错误仍然立即报错。节点上的步骤不受轮询影响，会继续执行。

限制：连续 5 轮约 10 秒。节点持续不可达超过这个时间，页面仍会显示建模失败，但节点上的步骤可能已经跑完，此时需要重新建模。轮询仍是每步一次 SSH；只读队头一步需要节点端新增接口，没有做。

### 6.2 Agent 设计

系统里有两层模型调用。

**主对话 Agent**：和用户对话，决定调用哪个工具。对应现在 Harness 中的主模型。

```python
main_agent = Agent(
    model,                       # OpenAI 兼容模型，由配置决定
    instructions=load_skills(),  # 原 skills/*/SKILL.md 的内容
    deps_type=SessionDeps,       # 会话、沙箱句柄、数据库会话
)
```

**结构化子 Agent**：每个只做一件事，输出一个 JSON 对象，由 `app/contracts` 的 `check_*` 函数校验。

| Agent | 输出类型 | 输入 | 对应现在 |
|---|---|---|---|
| `analysis` | JSON，经 `check_*` 校验 | 文字需求 + 图片 | `cad_analyze_image` |
| `planner` | JSON，经 `check_*` 校验 | 已确认的 Scene | `cad_create_plan` |
| `repair` | JSON，经 `check_*` 校验 | 失败步骤、错误、日志 | `cad_propose_repair` |
| `review` | JSON，经 `check_*` 校验 | 预览图 + 场景摘要 | `cad_review_preview` |

校验失败时的重试，用 pydantic-ai 的输出校验器实现：

- 语义校验（`checkScene`、`checkPlan`、`checkRepair`、`checkReview`）写在 `@agent.output_validator` 里，失败时抛 `ModelRetry`，把错误回传给模型。
- 最多两次尝试（对应现在的 `MAX_ATTEMPTS = 2`）。

网络层重试保持现在的规则，写在 HTTP 传输层：

- 重试：连接失败、429、502、503、504。等待时间取 `Retry-After`，没有则指数退避，上限 15 秒，最多 1 次。
- 不重试：超时、500、其他 4xx。
- 用户取消时立即结束。

模型参数只针对 Kimi k3.1 Pro：

- 现在的 `thinking: {type: disabled}` 和 `max_completion_tokens` 是 Kimi 网关的写法。
- DeepSeek 的思考开关和长度参数不同，需要在提供方配置中单独写。

### 6.3 FreeCAD 调用方式

FreeCAD 执行器在沙箱内运行。后端调用它有两种方式。

| 方式 | 做法 | 优点 | 缺点 |
|---|---|---|---|
| A：文件队列（推荐先做） | 后端通过沙箱文件 API 把任务 JSON 写入沙箱的 `jobs/queue/`，再读 `results/` 和 `logs/`。执行器不改 | 沙箱不需要暴露端口；与现有的任务存储一致 | 需要自己包一层工具函数，代替 pydantic-ai 的 MCP 客户端 |
| B：MCP over HTTP | 执行器改成 Streamable HTTP 传输，沙箱暴露端口，后端用 pydantic-ai 的 MCP 客户端连接 | 工具定义不变；工具调用可直接由 pydantic-ai 管理 | 需要端口访问地址和鉴权令牌（⚠︎ 待验证：文档里的端口访问方式未读到） |

两种方式下，进度都从沙箱内的任务存储推导，不由模型上报。这一点与现有设计一致（见 `lib/progress.js` 的说明）。

### 6.4 任务状态机

沿用现有状态机，不做改动：

```
CREATED -> ANALYZING -> PLANNING -> MODELING -> VALIDATING -> REVIEWING -> EXPORTING -> COMPLETED
FAILED -> REPAIRING -> MODELING          （失败修复）
FAILED -> ANALYZING                      （重新分析）
COMPLETED / EXPORTING / REVIEWING -> MODELING, VALIDATING   （模型被改后回退）
```

`REVIEWING` 是预览自评闸门。导出和完成都要等它放行。

### 6.5 数据模型（PostgreSQL）

| 表 | 主要字段 | 说明 |
|---|---|---|
| `sessions` | `id`、`title`、`sandbox_id`、`sandbox_tool`、`sandbox_state`、`created_at`、`deleted_at` | 一行一个会话，`sandbox_id` 与会话一一对应 |
| `messages` | `id`、`session_id`、`role`、`content`、`tool_calls`（jsonb）、`created_at` | 对话记录，用于恢复上下文 |
| `jobs` | `job_id`、`session_id`、`state`、`data`（jsonb）、`updated_at` | `data` 保存原 `job.json` 的完整内容（scene、plan、progress、repairs、reviews 等），迁移时字段结构不变 |
| `job_history` | `job_id`、`from_state`、`to_state`、`at`、`note` | 状态转换记录 |
| `attachments` | `id`（`sha256:...`）、`cos_key`、`media_type`、`size` | 图片去重 |
| `artifacts` | `job_id`、`kind`、`cos_key`、`sha256`、`created_at` | 导出文件与预览图的位置 |
| `async_tasks` | `task_id`、`session_id`、`kind`（analysis、plan、build）、`status`、`data`（jsonb）、`finished_at` | 异步调用的状态。`data` 保存分析结果、规划、Scene、修复与自评记录。尺寸写回后同步到这里，服务重启后恢复 |
| `chat_states` | `session_id`、`history`（jsonb）、`waiting_call_ids`、`waiting_questions` | 对话的消息历史。有未作答的澄清问题时 `waiting_call_ids` 非空 |

### 6.6 对象存储（COS）

路径规则：

```
sessions/{session_id}/attachments/{sha256}
sessions/{session_id}/jobs/{job_id}/models/{name}.{ext}     # FCStd、STEP、STL、GLB
sessions/{session_id}/jobs/{job_id}/previews/{view}.png
```

- FCStd 是几何的唯一来源。每次几何变化的任务完成后，都要把 FCStd 同步到 COS。这样沙箱过期后可以在新沙箱里恢复。
- STEP、STL、GLB 在导出时写入 COS。

## 7. 沙箱设计

### 7.1 生命周期

| 事件 | 动作 |
|---|---|
| 新建会话 | 创建沙箱（`Sandbox.create`，工具名为自定义沙箱工具），记录 `sandbox_id` |
| 切换会话 | 不动沙箱。空闲后由平台自动暂停，请求时自动恢复 |
| 发送消息或建模 | 通过沙箱适配层执行。沙箱已暂停时，平台自动恢复（⚠︎ 恢复耗时待验证） |
| 删除会话 | 导出 FCStd 等文件到 COS，然后 `kill` 沙箱，最后标记会话删除 |
| 沙箱超时或被回收 | 会话记录保留。下一次操作时新建沙箱，把 COS 中的 FCStd 上传回去，再继续 |

沙箱生命周期由工具的“生命周期”设定控制。文档中该值的上限为 24 小时，默认 5 分钟。

建议把工具生命周期设为 24 小时，减少超时回收。

### 7.2 沙箱镜像

镜像内容：

- FreeCAD 1.1（Linux 版）。
- `mcp/freecad-mcp` 与 `runtime/freecad`（执行器、几何代码、GLB 与 STEP 导出）。
- Python 3.12 及 `uv`，用于安装执行器依赖。
- 环境变量：`AICAD_DATA_DIR`（任务目录）、`AICAD_FREECADCMD`（Linux 上 `freecadcmd` 的路径）、`AICAD_JOB_TIMEOUT`。
- 必须有 UTF-8 locale。FreeCAD 内嵌的 Python 在 ASCII locale 下无法保存中文文件名。执行器已在子进程环境里设置 `LANG=C.UTF-8`、`LC_ALL=C.UTF-8`。只设置 `PYTHONUTF8` 无效。镜像里也要保证 `C.UTF-8` 可用。

已验证（FreeCAD 服务器，FreeCAD 1.1.4 AppImage，见 `docs/ops/freecad-runbook.md` 第 2 节）：建模、校验、FCStd/STEP/STL/GLB 导出与读回，共 38 项通过。这些结果不能代替沙箱内的验证。

镜像要求（⚠︎ 待验证）：

- 文档未说明自定义镜像是否必须设置启动命令或服务端口。
- 需要先建一个测试工具，确认能否启动，并能跑通 `tests/py` 中的建模用例。

### 7.3 网络

采用“沙箱内网”（文档中的默认选项）。原因见 D8。

- 沙箱内不需要访问外网、COS 或模型接口。文件通过 SDK 搬运。
- 若以后需要沙箱内直接下载依赖，再改成公网或 VPC 方案。

### 7.4 规格与配额

自定义工具的 CPU 规格可选 0.5 至 32 核，CPU 与内存比例为 1:1、1:2、2:1。

内存的具体规格文档未给出，需要在控制台确认。`1、5、10、20 GiB` 是自定义工具的系统盘选项（发布说明，2026-06-08），不是内存。

单地域配额（默认值，可申请提升）：

| 配额项 | 默认值 | 对本设计的影响 |
|---|---|---|
| 沙箱实例数（运行中加空闲中） | 50 | 同一地域最多 50 个会话持有运行或空闲中的沙箱 |
| 运行中 CPU | 50 核 | 每个沙箱用 4 核时，同时运行最多约 12 个（50 ÷ 4） |
| 运行中内存 | 100 GiB | 与 CPU 配额一起限制并发数 |
| 暂停实例数 | 20 | 超过后暂停的会话无法继续保留 |
| 沙箱工具数 | 10 | 只用一个自定义工具，不受影响 |

启动时会同时检查这些配额，任一项不足都会导致启动失败。

（⚠︎ 待验证：暂停中的实例是否计入 50 个的上限。）

规格建议：先用 4 核。CPU 与内存的比例与规格待 P0 验证后确定。

### 7.5 适配层

业务代码只依赖下面这个接口，SDK 的细节留在适配层内：

```python
class SandboxClient(Protocol):
    async def create(self, tool: str, timeout_s: int) -> SandboxRef: ...
    async def run(self, ref: SandboxRef, cmd: str, *, timeout_s: int) -> CommandResult: ...
    async def write(self, ref: SandboxRef, path: str, data: bytes) -> None: ...
    async def read(self, ref: SandboxRef, path: str) -> bytes: ...
    async def kill(self, ref: SandboxRef) -> None: ...
    async def status(self, ref: SandboxRef) -> SandboxStatus: ...
```

对应 SDK 的方法（来自公开文档）：

| 接口 | SDK 调用 |
|---|---|
| `create` | `Sandbox.create(template=工具名, timeout=秒)` |
| `run` | `sandbox.commands.run(cmd, user=...)`；代码执行用 `sandbox.run_code(...)` |
| `write` | `sandbox.files.write(path, data)` |
| `read` | `sandbox.files.read(path, "bytes")` |
| `kill` | `sandbox.kill()` |
| `status` | `sandbox.get_info()` |

适配层负责：

- 超时与重试。
- 把 SDK 的异常转为业务错误。
- 记录沙箱 ID，写入数据库。

### 7.6 文件大小

FCStd、STEP、GLB 的体积可能较大（现有 R4 的 STEP 约 25 MB）。SDK 的单文件大小上限文档未给出，需要在 P0 验证。

## 8. 前端设计

- 页面结构（2026-12-03 改版，设计稿为「阶段条 + 决策面板」方案）：顶部是品牌、历史会话入口和五阶段进度条（需求、尺寸、规划、建模、自评）；左栏是 Agent 叙述流，底部固定一块决策面板，当前阶段需要用户做的事都放在这里（确认尺寸、回答提问、开始规划、开始建模、预览自评），下面是输入框；右栏是 3D 模型和部件列表。会话列表收进顶部的历史入口，不再占一栏。
- 决策面板按阶段切换：本页发起的分析显示尺寸确认表（可改数值，逐项或全部采用候选值），对应 `POST .../analyze/{task_id}/dimensions`；尺寸全部确认后自动规划。分析不是本页发起的会话（刷新或切换后没有分析任务 ID）改走对话：点“让 Agent 逐项确认”，面板里显示 Agent 的提问和“采用候选值 / 跳过”两个选项，对应 `POST .../chat` 和 `.../chat/answers`。
- 3D 结果查看器复用 `client-src/viewer.js`（three.js 0.187），由 `web/src/viewer-entry.js` 打包成 `web/static/viewer.js`，挂到 `window.AiCadViewer`，不依赖 DSH 的模块加载器。建模完成后，页面调用 `GET /api/sessions/{id}/build/{task_id}/files/GLB` 取得 GLB 字节，交给查看器（`load(bytes, 'glb')`）。视角、线框、轮廓线、爆炸视图、自动旋转、重置视角，以及部件列表的显示/隐藏、选中、悬停高亮、聚焦都已接入。
- 图标来自 Phosphor Icons（MIT），打成 `web/static/icons.svg` 雪碧图，页面用 `<use href>` 引用，不手写 SVG。
- 尺寸确认改为页面直接写回：`POST /api/sessions/{id}/analyze/{task_id}/dimensions`。现在的“复制确认内容”流程已删除。
- 构建保留 esbuild，产物由 FastAPI 静态托管（`/static`）。

## 9. 配置

| 变量 | 必填 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | 是 | 模型网关，OpenAI 兼容 |
| `LLM_MODEL` | 是 | 模型名 |
| `LLM_API_KEY` | 是 | 模型密钥 |
| `LLM_PROVIDER` | 否 | 固定为 `kimi`，首版不支持其他值 |
| `E2B_DOMAIN` | 是 | `ap-guangzhou.tencentags.com` |
| `E2B_API_KEY` | 是 | 沙箱 API Key（控制台创建） |
| `SANDBOX_TOOL` | 是 | 自定义沙箱工具名 |
| `DATABASE_URL` | 是 | PostgreSQL 连接串 |
| `COS_BUCKET`、`COS_REGION`、`COS_SECRET_ID`、`COS_SECRET_KEY` | 是 | 对象存储 |
| `AICAD_JOB_TIMEOUT` | 否 | 单个 FreeCAD 任务超时，默认 600 秒 |
| `BUILD_MAX_ACTIVE` | 否 | 同时运行的建模任务总数上限，默认 6。超过返回 503 |
| `BUILD_MAX_PER_CLIENT` | 否 | 同一客户端地址同时运行的建模任务上限，默认 3。超过返回 429 |

`ai_cad_thinking` 一项保留，映射到 Kimi 请求里的 `thinking` 参数。

密钥只从环境变量读取，不进入配置文件或日志。

## 10. 与 Harness 版本的行为差异

| 项目 | 现在（Harness） | 迁移后 |
|---|---|---|
| 会话 | 由 Harness 管理 | 应用自己管理，支持切换 |
| 沙箱 | 本机 FreeCAD.app | 每个会话一个云沙箱 |
| 尺寸确认 | 页面生成文字，用户复制到对话 | 页面直接写回 |
| 文件 | 本地 `data/freecad/` | COS |
| 技能 | Harness 按需加载 | 拼入主 Agent 系统提示 |
| 进度恢复 | 会话中断后从本地任务记录恢复 | 从数据库和沙箱恢复；沙箱丢失时从 COS 的 FCStd 重建 |

## 11. 测试

| 层级 | 内容 | 运行环境 |
|---|---|---|
| 契约 | Schema 校验，工具参数与 `contracts/cad-tools.json` 的一致性 | 本地 |
| 纯逻辑 | `checkScene`、`normalizePlan`、`expectedSolids`、`diffPlans`、状态机、进度推导 | 本地，移植 `tests/js` 的断言 |
| Agent | 结构化输出、重试、网络层重试；用固定响应模拟模型 | 本地 |
| 建模 | `tests/py` 的 FreeCAD 用例 | 沙箱镜像内 |
| 固定计划回归 | `tests/fixtures/mini_engine_plan.json` 在真实 FreeCAD 中执行 | 沙箱镜像内 |
| 端到端 | 新建会话、建模、切换会话、删除会话、沙箱回收后恢复 | 测试沙箱 |

## 12. 实施阶段

| 阶段 | 内容 | 完成标准 |
|---|---|---|
| P0 验证 | 建一个自定义沙箱工具，装入 FreeCAD 1.1，确认启动、文件大小上限、暂停与恢复、端口访问方式 | 能在沙箱内运行 `tests/py` 的一个建模用例 |

**进展（2026-12-02）**：在FreeCAD 服务器 `81.70.186.83`（非沙箱）上，FreeCAD 1.1.4 的 `test_freecad_flow.py`、`test_export_glb.py`、`test_glb.py` 和 `test_executor_env.py` 共 38 项通过，1 项跳过。这证明执行器和建模代码在 FreeCAD 1.1.4 上能跑通，但不等于沙箱内 P0 完成。沙箱部分仍待 AGS 自定义镜像入口开放（见 `docs/ops/freecad-runbook.md` 第 3 节）。过程中发现的执行器 locale 问题已修复，见 7.2 节。
| P1 执行链路 | 适配层；通过文件队列（方式 A）提交一个建模任务并读回结果 | mini 计划在云沙箱中跑通 |
| P2 纯逻辑迁移 | contracts、jobs、progress、result 移植到 Python | 对应的 pytest 通过 |
| P3 Agent | 四个结构化子 Agent；主对话 Agent 与工具 | 用真实模型跑通分析与规划 |
| P4 后端 API | 会话、沙箱生命周期、SSE、COS 存取 | 会话创建与删除能同步沙箱 |
| P5 前端 | 会话列表、对话、结果页；改写 `entry.js` | 能切换会话，结果页可读文件 |
| P6 验收 | 固定计划回归；R4 完整计划；沙箱回收后的恢复 | 结果与现有版本一致 |

P0 的结果决定 6.3 的方式选择和 7.4 的规格。P0 之前不要开始 P3 以后的工作。

## 13. 风险

| 风险 | 影响 | 应对 |
|---|---|---|
| 并发配额不足 | 会话数超过约 12 个运行中时，新沙箱启动失败 | 空闲会话自动暂停；前端提示；申请配额 |
| 沙箱过期 | 会话的几何丢失 | FCStd 每次变化后同步到 COS，用于重建 |
| 文件过大 | 上传或下载失败 | P0 测量；必要时分段或压缩 |
| 自定义镜像的 FreeCAD 版本或依赖缺失 | 建模失败 | 镜像构建时校验；`check_env` 检查 |
| 模型提供方不支持图片 | 图片分析失败 | DeepSeek 的图片能力待确认；视觉步骤可单独指定模型 |
| 暂停恢复耗时 | 请求延迟 | P0 测量；UI 显示“沙箱恢复中” |
| SDK 版本变化 | 适配层需要修改 | 只改适配层，业务代码不动 |

## 14. 未决问题

1. 自定义镜像是否必须设置启动命令或服务端口。
2. 沙箱端口访问方式与鉴权（决定 6.3 选 A 还是 B）。（当前建模走 FreeCAD 节点的文件队列，尚未使用沙箱，本项暂缓。）
3. 单文件大小上限。
4. 闲置自动暂停的时长，以及暂停恢复的耗时。
5. 暂停中的实例是否计入 50 个实例上限。
6. 内存规格的具体取值。
7. 持久化运行模式（文档中可以不受超时回收）是否对本账号开放，以及是否适合会话长期保留。
8. DeepSeek 是否支持图片输入。不支持时，视觉步骤固定用 Kimi。
9. 沙箱回收后，会话是否自动重建沙箱并恢复文件，还是要用户确认。

## 15. 参考

- 腾讯云 Agent 沙箱概述、快速入门、配额与使用限制、文件系统、终端命令、代码运行、创建沙箱工具（公开文档，抓取于 2026-12-01）。整理在 `tencent-ags-docs.md`（位于会话产物目录）。
- 腾讯云 Agent 沙箱的 API 参考页（如 `StartSandboxInstance`、`UpdateSandboxInstance`）部分为“访问受限”，需要登录控制台查看。


## 16. 已确认的产品范围（2026-12-02）

本节优先于前文的同类描述。

| 项 | 决定 |
|---|---|
| 运行环境 | 腾讯云。后端、数据库、对象存储和沙箱都部署在腾讯云，不依赖本机或内网。 |
| 模型 | 只用 Kimi k3.1 Pro（`kimi-k3.1-pro`），由 pydantic-ai 调用。不做 DeepSeek 切换（D3 已更新）。 |
| 沙箱 | 腾讯云 Agent 沙箱已开通。P0 验证可以开始。 |

### 对方案的影响

- 后端在腾讯云上运行，可与沙箱处于同一 VPC。沙箱仍用“沙箱内网”，模型调用全部在后端进行，不需要沙箱访问外网。
- 视觉分析（图片）也用 Kimi k3.1 Pro，不再分模型。这一点需要一次真实的图片请求来确认（见待确认第 4 项）。
- 密钥不再放在 `~/.dsh/.env`。部署到腾讯云后，改用腾讯云的凭据管理服务注入环境变量。
- Agent 框架：pydantic-ai 统一所有模型调用。四个结构化子 Agent 的输出是 JSON，由 `app/contracts` 的 `check_*` 函数校验，校验失败时抛出 `ModelRetry`。结构化输出不生成数据模型类，契约文件仍是唯一规则来源（见 D9）。2026-12-02 已由用户确认。

### 待确认

1. 沙箱工具名（`SANDBOX_TOOL`）和 `E2B_API_KEY`。请通过环境变量提供，不要贴在对话里。
2. 后端部署形态：CVM、TKE 或其他。决定后端与沙箱的网络连通方式。
3. PostgreSQL 和 COS 用腾讯云托管版，还是自建。实例和凭证由谁创建。
4. Kimi k3.1 Pro 的图片输入能力。需要用一张真实图片调用一次确认。
5. P0 所需的具体验证：自定义镜像的启动命令和端口、文件大小上限、暂停与恢复的耗时、暂停实例是否计入 50 个配额。
6. PostgreSQL `aicad-pg` 是否开启 SSL。`DATABASE_URL` 使用 `sslmode=require`，服务端拒绝 SSL 升级。需要在控制台确认 SSL 设置，或确认是否允许在 VPC 内改用其他 sslmode。
   - 已解决（用户确认，2026-12-03）。

### 实测结果（2026-12-02）

- Kimi 文字分析：`analyze_scene` 的输出通过 `check_scene`。
- 图片输入：`kimi-k3.1-pro` 接受了图片输入。测试图片只有 136 字节，更大的图片尚未测试。
- COS：真实环境测试通过。
- PostgreSQL（本地替身库）：`tests/unit/test_db.py` 使用 FakeDb，未连接真实数据库。
- PostgreSQL（腾讯云 `aicad-pg`，2026-12-02 验证）：
  - 开发机无法连接 `10.10.1.17:5432`，报错 `Network is unreachable`。开发机不在 `aicad-vpc` 内。
  - 部署目标 CVM（`10.10.1.6`，位于 `aicad-vpc` 内）可以 TCP 连接 `10.10.1.17:5432`。
  - 使用 `DATABASE_URL`（`sslmode=require`）从 CVM 连接时，服务端拒绝 SSL 升级，报错 `rejected SSL upgrade`。未完成登录、建表和读写验证。
  - 结论：网络层已通，TLS 层未通。`tests/live/test_db_live.py` 尚未在腾讯云实例上运行。

### 状态更新（2026-12-03）

- 生产部署：已解决（用户确认）。
- PostgreSQL TLS：已解决（用户确认）。上面的 `rejected SSL upgrade` 记录是 2026-12-02 的结果，不再代表当前状态。
- 本地验证：`127.0.0.1:8000` 使用本机 PostgreSQL 16 与 FreeCAD 节点替身，不代表生产环境。
- 3D 结果查看器：已接入（建模完成后加载 GLB）。
- 提问顺序：有候选值的尺寸先问，无候选值的尺寸放在最后（`ask_user` 工具校验，并用提示词约束）。

### 本地验证记录（2026-12-03）

- 对话写回落库并在重启后保留：`Shaft.diameter` 写回为 10.0 / `user_input`，重启服务后仍是该值。
- 建模文件路由读取真实节点：GLB 3028 字节（文件头 `glTF`），STL 8284 字节，与导出清单一致；本次未导出的 PNG 返回 404。
- 节点上导出文件缺失时返回 404（临时移走 GLB 验证，之后已恢复，恢复后返回 200）。
- 3D 查看器：页面脚本引用的 28 个 DOM id 均存在，调用的查看器方法均在句柄上。渲染效果尚未在浏览器中确认。
- 沙箱端口访问（第 14 节第 2 项）：当前建模不使用沙箱，本项对现有功能没有影响，保持未决。
