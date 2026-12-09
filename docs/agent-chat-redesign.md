# AI CAD 对话式重构：开发文档

状态（2026-12-08）：T0 到 T6、T8 已完成并提交到 `deploy/combined`，T7 部分完成，进度见 8.1。验证脚本和实验数据在 `scratch/`（未提交）：`codegen_spike/` 是第 2 节的原始实验，`t7/` 是 T7 的量图脚本，`eval/` 是 T7 各组 A/B 的输出。

## 1. 目标与范围

### 1.1 目标

用户在聊天页面里上传一张产品图（线稿或照片），agent 看图后直接写 FreeCAD 代码建出三维模型，并在之后的对话里按用户意见修改。产品的核心是人与 agent 的对话，模型生成的 CAD 内容是中间产物，在右侧展示。

- 生成的 CAD 要尽量贴合原图外形。图上没有比例尺，尺寸是 agent 估的，不做尺寸确认闸门。
- 精细的尺寸调整由用户下载 FCStd、STEP 文件后，在专业 CAD 软件里完成。
- 底层 agent 用 Pydantic AI，模型用 Kimi K3.1 Pro（输入支持文字和图片）。

### 1.2 不做的事

- 不迁移旧会话。旧会话（有 Scene、Plan、Build 记录的）在页面上不再展示，数据不删，也不做兼容。
- 不做尺寸确认、限制确认、规划预检、自评、修复审批等闸门。
- 不做 `lib/`、`client-src/`、`ui/`、`mcp/`、`cordis.patch.yml` 这套 DeepSeek Harness 插件的任何改动。它们与 web 链路无关，保持原样。
- 不在本期做节点降权执行（见 7.3），但文档里记录了风险。

### 1.3 已确认的决定

| 项 | 决定 |
|---|---|
| 旧会话 | 不管，不迁移 |
| 执行环境 | 先用现有 FreeCAD SSH 节点（方案 A），先跑通、外形可用为目标 |
| 实时通道 | SSE，先在部署环境实测，不通过则轮询（见 3.4） |
| 尺寸 | agent 估算，不问用户；精调靠下载文件 |

## 2. 已有的验证成果（直接复用）

`scratch/codegen_spike/` 是本机验证用的代码，未提交，是本次开发的起点。里面有：

| 文件 | 作用 | 如何用 |
|---|---|---|
| `fc_helpers.py` | 模型代码可调用的几何函数：`box cylinder cone sphere ellipsoid tube sweep fuse cut common move rotate mirror fillet part` | 搬到 `runtime/freecad/geometry/`，见 4.2 |
| `fc_wrapper.py` | 在 FreeCAD 进程里执行模型代码，输出零件实测、连接关系、四种格式导出、预览、剪影重合度 | 搬到 `runtime/freecad/`，见 4.2 |
| `runner_local.py` | 本机执行器，用 macOS `sandbox-exec` 隔离 | **仅本机验证用，不进生产** |
| `spike_agent.py` | 带 `run_freecad` 工具的 Pydantic AI agent，含系统提示词和历史图片裁剪 | 提示词和工具定义搬到 `app/agent/`，见 4.1 |
| `ref/ref.png`、`ref/ref_mask.png` | 验证用的耳机原图（线稿）和提取的剪影 | 作为回归测试的固定输入 |
| `runs/` | 全部实验的原始记录（含每轮代码、预览、`result.json`） | 只读参考 |

### 2.1 实验结论（影响设计的部分）

实验用同一张耳机线稿，K3.1 Pro，每组 3 次，每次包含一次建模和一次追问（"耳挂再细一点，出音嘴做圆润"）。

1. **链路能跑通**：看图、写代码、执行、四种格式导出、追问修改，全程不需要尺寸表和人工确认。
2. **外形大致像，不够贴合**：最好的结果轮廓走向和位置对得上，但耳挂偏窄偏矮，出音嘴偏小。剪影重合度（IoU）最好 0.53，多数在 0.2 到 0.45。IoU 标定见 2.2。
3. **追问能听懂但会连带改别的**：6 次里零件都没丢（第二轮），耳挂都按要求变细，但每次有 3 到 10 个别的零件体积被改动，而 agent 声称"其余保持不变"。
4. **执行失败率**：第二轮 44 个运行轮次里 12 个失败（27%）。其中扫掠自相交 7 次，OCC 内核报错 2 次，几何无效 3 次。扫掠自相交没有被提示词解决。
5. **耗时**：建模 195 到 260 秒，追问 36 到 140 秒，主要花在模型请求上。每次 FreeCAD 运行约 6 到 8 秒，其中含预览渲染。
6. **内存**：本机 FreeCAD 加沙箱，18 个零件的代码峰值约 320 MB。节点物理内存 940 MB，服务限额 `MemoryMax=700M`，节点上未实测。
7. **叠图反馈无证据支持**：给模型看和原图的叠图，IoU 均值（0.33）和不给（0.34）没有区别。3 次样本太少，不能说它有害，但不要把它当成已验证的功能。

### 2.2 IoU 的刻度（用原图自己做扰动标定）

| 扰动 | IoU |
|---|---|
| 原图自己 | 1.00 |
| 平移 0.5% 画幅宽 | 0.92 |
| 平移 2% | 0.71 |
| 平移 4% | 0.51 |
| 整体缩放 0.93 | 0.73 |
| 整体缩放 0.85 | 0.49 |
| 条带变细或变粗 4 px 每边 | 0.87 到 0.89 |
| 只留一只耳机 | 0.50 |

所以 0.5 在这套指标里是明显偏离（相当于平移 4% 或缩小 15%），不是"接近"。IoU 只能比外形剪影，比不了深度和内部结构。

## 3. 总体设计

### 3.1 架构

```
浏览器（单页）
  左：对话流（文字、图片、折叠的工具调用）
  右：当前版本的 3D 查看器、版本条、零件列表（含变化标注）、下载菜单
        ▲ SSE：文本增量 / 工具开始 / 工具结果 / 版本产出
FastAPI  POST /api/sessions/{id}/messages        （SSE 响应）
         GET  /api/sessions/{id}                 （消息、版本列表）
         GET  /api/sessions/{id}/versions/{n}/files/{fmt}
Pydantic AI Agent（K3.1 Pro，输入文字加图片）
  一个工具 run_freecad(code) → 结果事实 + 预览图
  历史处理：只保留最近一次预览图
FreeCAD 执行（现有 SSH 节点，经新增的"一次性脚本"通道，见 4.2）
```

### 3.2 一轮对话的流程

1. 用户发消息（可带图）。后端读取该会话的 pydantic-ai 消息历史，追加用户消息。
2. agent 运行，最多 6 次 `run_freecad`（见 4.1）。每次工具调用：
   - 把代码提交到节点执行，等待结果；
   - 成功时落一个"版本"（代码、四种格式、预览图、零件清单），并与上一版比对生成变化清单；
   - 返回给模型：零件实测、连接关系、导出是否成功、变化清单，附预览图。
3. agent 给出文字结论，对话结束。历史整条存库。
4. 全过程通过 SSE 推给页面。

### 3.3 追问保护（解决"顺手改别的"）

模型不可靠，保护在工具层做，不靠提示词：

1. **上一版代码常驻上下文**：每轮开始时，把当前版本的完整代码作为一条系统附加消息交给 agent，提示词要求"在这份代码上做最小修改"。不依赖模型从历史里自己找。
2. **工具返回变化清单**：每次 `run_freecad` 成功后，工具把本次与上一版的差异逐零件列出：新增、删除、体积变化超过 2%、包围盒位移超过 1 mm。返回给模型，让它自己发现"动了不该动的"。
3. **页面展示同一份清单**：右侧零件列表标出变化（见 5.4），用户能直接核对，不用相信文字说明。
4. **版本回退**：每一版都保留，用户可以一键把任一旧版设为当前（5.3）。这是最后一道、也是最可靠的保护。

变化的判定用体积和包围盒，不用零件名，因为同一个零件可能被重命名；但名字一致时优先按名字配对，名字不一致时按"包围盒中心距离最近且体积相近"配对，配不上的算新增或删除。

### 3.4 实时通道：SSE，需先验证

SSE 在直连 uvicorn 时逐条到达（已实测）。生产入口 Caddy 的配置带 `encode zstd gzip`（见 `deploy/Caddyfile`），压缩层在部分版本里会缓冲小块，导致事件攒到一起才送出。

**T0 已完成（2026-12-08）：经 Caddy 没有被缓冲，选定 SSE。** 在 `https://cad.agent2agent.chat/api/_sse_probe` 上实测，按原始字节块记录到达时刻（5 个事件，服务端每秒发一个）：

| Accept-Encoding | 响应 content-encoding | 事件到达时刻（距开始） |
|---|---|---|
| identity | 无 | 0.28、1.28、2.28、3.29、4.30 秒 |
| gzip | gzip | 0.22、1.21、2.21、3.21、4.24 秒 |
| zstd | zstd | 0.18、1.18、2.18、3.19、4.23 秒 |

三种编码下都是约每秒一块，压缩层没有把事件攒到最后。因此 3.4 里的 a、b、c 三种退路本期都不需要，代码按"响应头加 `X-Accel-Buffering: no` 和 `Cache-Control: no-cache`"实现即可（探针里就是这样写的，实测有效）。

这次实测的范围：
- 客户端是 `httpx`，走 HTTP/1.1。浏览器实际会用 HTTP/2 或 HTTP/3，**这一点没有单独测**。`encode` 在 Caddy 里位于协议层之上，预期行为一致，但 T5 在浏览器里做人工验收时要确认事件是逐条出现的。
- 只测了 5 个事件、总长 4 秒。`: ping` 保活（见下）在更长间隔下是否被 Caddy 或腾讯云入口的超时截断，没有测。
- 探针已删除（提交 `501de39` 加入、`6886aa3` 删除）。

下面保留当初的验证步骤作为记录，退路 c（轮询）仍写在文档里，以防 T5 发现浏览器侧有问题。

**当初的验证步骤（任务 T0）**：

1. 在后端加一个测试端点 `GET /api/_sse_probe`，每秒输出一个事件，共 5 个。
2. 在 CVM 上通过公网域名访问（带门禁账号），确认 5 个事件间隔约 1 秒到达，而不是最后一起到。
3. 不通过时的处理，按顺序尝试：
   a. 在 Caddyfile 里对该路径关闭压缩：`@sse path /api/sessions/*/messages` 加 `encode @sse` 之外的写法，或把 `encode` 限定到不含 SSE 的路径匹配。
   b. 响应头加 `X-Accel-Buffering: no` 和 `Cache-Control: no-cache`（代码里已按此写）。
   c. 仍不行就退回轮询：`POST /messages` 立即返回 `turn_id`，页面每 2 秒 `GET /api/sessions/{id}/turns/{turn_id}` 取事件游标之后的事件。事件格式与 SSE 相同，后端用同一个事件队列。**所以后端事件模型（4.3）要与传输方式解耦。**
4. 验证后删除探针端点。

长时间不出事件的间隔（模型思考、FreeCAD 排队）可能触发代理超时，SSE 里每 15 秒发一条 `: ping` 注释行保活。

## 4. 后端

### 4.1 Agent（`app/agent/`，新增）

- `app/agent/prompt.py`：系统提示词，来源是 `spike_agent.py` 的 `SYSTEM`。已验证的要点：目标是外形贴合；尺寸自己估、按真实大小（不要把像素当毫米）；坐标约定（X 右、Y 里、Z 上，正视看 XZ）；函数清单；每轮最多运行 6 次；追问时在上一版代码上做最小修改。
- `app/agent/tools.py`：`run_freecad(code: str) -> ToolReturn`。返回值是 JSON 字符串（零件实测、连接组、孤立零件、导出结果、变化清单、stdout），`content` 附预览图（`front`、`iso`）。预览图作为 `BinaryContent` 放在 `ToolReturn.content`。
- `app/agent/history.py`：`ProcessHistory` 处理器，每次请求前只保留最近一次的预览图，更早的替换成占位文字（已在 `spike_agent.py` 的 `_strip_old_previews` 实现，直接搬）。**必须保留**，否则多轮后图片累积会撑爆输入。
- `app/agent/runner.py`：封装一轮对话：加载历史、注入当前版本代码、运行 agent、保存历史、把 pydantic-ai 事件转换成 4.3 的页面事件。

要点：

- 使用 `Agent.run_stream_events`（pydantic-ai 2.77 已有）获取流式事件。
- `UsageLimits(request_limit=20)`。超限时给用户固定的中文说明（`request_limit_message`），写明已保存的版本，不再显示成“Kimi 服务调用失败”。
- 模型配置沿用 `app/llm/client.py` 的 `kimi_model`、`model_settings`（`thinking` 默认关闭）。
- 每轮最多 6 次 `run_freecad`，超出时工具返回错误并要求 agent 直接结束。每次工具返回（含失败）带 `runs_left`，剩 1 次和 0 次时附 `runs_hint`。次数用完时，`run_turn` 在回复末尾追加固定说明（`runs_exhausted_note`）：保存了哪个版本、能否下载、怎么继续。不靠模型自己措辞，因为它曾在已有版本时说“无法生成可下载模型”。
- 不使用 `ask_user`、尺寸确认、`CallDeferred`。

### 4.2 FreeCAD 执行（`runtime/freecad/`、`app/sandbox/`、`deploy/freecad-node/`）

现有节点只执行结构化工具（`runtime/freecad/geometry/ops.py` 的 `HANDLERS` 里登记了 13 个），明确"参数只是数据，不执行成代码"。新流程要在节点上执行模型写的代码，这是安全边界的改变，**必须单独处理**。

**4.2.1 新增一个节点任务类型 `cad_run_script`**

- 任务参数：`code`（字符串）、`document`（版本目录名）、`views`（预览视角列表）。
- 在 `runtime/freecad/geometry/` 新增 `fc_helpers.py`（来自 spike，已去掉 `expect_*`），在 `runtime/freecad/` 新增 `script_runner.py`（来自 spike 的 `fc_wrapper.py`，去掉对 `SPIKE_REF_MASK` 的硬依赖，见 4.2.3）。
- 在 `runtime/freecad/geometry/ops.py` 的 `HANDLERS`（第 1245 行起）里登记 `cad_run_script`，其余 13 个旧工具保留不动（旧会话不再展示，但代码留着，等稳定后再单独清理，见 8）。`runtime/freecad/runner.py` 按 `HANDLERS.get(job["tool"])` 分发，不需要改它。
- 结果写在 `jobs/results/<job_id>.json`，产物写在 `models/<document>/` 下：`model.FCStd`、`model.step`、`model.stl`、`model.glb`、`preview_front.png`、`preview_iso.png`、`result.json`。
- 复用现有队列、`Executor`、`guard.py` 的 `read`/`write`，不新增 SSH 能力。

**4.2.2 执行模型代码的隔离（本期的最低要求）**

节点上 FreeCAD 以 root 运行（见 `deploy/freecad-node/freecad-node.service` 和 DEPLOY.md 8.4 的说明：FreeCAD 安装目录不可写、HOME 要求可写，所以改为 root）。让 root 进程执行模型写的任意 Python 是高风险的。本期必须做到：

1. `script_runner.py` 用 `exec` 执行代码时，只暴露白名单命名空间（`fc_helpers.PUBLIC` 加 `FreeCAD Part Vector Matrix Placement Rotation math`）。`__builtins__` 限制为安全子集：去掉 `open`、`__import__`、`eval`、`exec`、`compile`、`input`、`breakpoint`，保留 `range len min max sum abs round sorted enumerate zip list dict tuple set float int str bool print isinstance`。
2. 拒绝包含 `import`、`__`（双下划线属性）、`open(`、`os.`、`sys.`、`subprocess`、`socket`、`eval`、`exec` 的代码，用 `ast` 解析判断（不用字符串匹配）：禁止 `Import`、`ImportFrom` 节点，禁止名字以 `__` 开头的属性访问，禁止调用 `open`、`eval`、`exec`、`compile`、`getattr`、`setattr`、`delattr`、`globals`、`locals`、`vars`。
3. 白名单只能降低风险，不能保证安全：`FreeCAD` 和 `Part` 对象本身可以做文件读写（`FreeCAD.open`、`Part.export` 等）。**所以这条不是安全边界**，只是减少误用。真正的边界在 7.3：节点降权执行，没有它之前，这个功能只能给受信任的内部使用者开放。**注意：线上当前没有生效的门禁，这个前提目前不成立，见 7.3。**
4. 单次执行超时沿用 `AICAD_JOB_TIMEOUT`（默认 600 秒）。**建议对 `cad_run_script` 单独设为 120 秒**，因为实测一次约 7 秒，超过 120 秒几乎一定是死循环。

**4.2.3 `script_runner.py` 与 spike 的差异**

- 去掉 `_run_checks` 和所有 `expect_*`（已从 `fc_helpers.py` 删除，确认 `fc_wrapper.py` 里没有残留引用）。
- 剪影重合度（`_silhouette_match`）依赖原图剪影。生产里把原图剪影作为任务参数传入（`ref_mask_png` 的 base64，或节点上按会话缓存的路径），没有原图时跳过。**这项是诊断用，不返回给模型，不显示给用户**（实验没证明它对模型有帮助），只写进 `result.json` 供评估和回归使用。
- 连接关系 `_connectivity`、四种格式导出和读回核对、`oriented_size` 保留。
- 导出的 FCStd 读回用 `zipfile` 核对，不要用 `FreeCAD.openDocument`：后者会在用户缓存目录建文件，在受限环境里直接崩溃（实测）。
- 一个零件允许由多块实体组成（`part()` 不要求单实体），块数在结果里报告。这条来自实验：强制单实体曾导致 10 次失败。

**4.2.4 Web 端的节点客户端**

- 沿用 `app/services/node_jobs.py` 的 `submit_steps`（单步批次）、`read_result`、`read_file`，新增 `run_script(client, data_root, code, document, views)`，内部提交一个 `cad_run_script` 任务并轮询到终态（间隔 `POLL_INTERVAL_S=2.0`，上限 120 秒加排队时间）。
- 节点同一时刻只跑一个 FreeCAD 任务，多个用户同时用会排队，`run_script` 最长等待排队 600 秒。T4 实际只做了同会话互斥（`app/services/turns.py` 的 `TurnRegistry`，第二条消息返回 409），没有沿用旧的跨会话并发准入：`build_admission.py` 在 T8 随旧链路删除，现在没有按客户端或全局限制同时进行的轮次数。

### 4.3 事件模型（与传输方式解耦）

后端内部统一产出 `TurnEvent`，SSE 和轮询两种传输都从同一个队列取：

```
{ "type": "text",        "delta": "..." }                       模型文字增量
{ "type": "tool_start",  "call_id": "...", "name": "run_freecad", "code": "..." }
{ "type": "tool_result", "call_id": "...", "ok": true|false,
                         "summary": {...}, "error": {...}|null }   summary 含零件数、孤立零件、变化清单摘要
{ "type": "version",     "version": 3, "parts": [...], "changes": {...},
                         "files": {"FCStd": url, "STEP": url, "STL": url, "GLB": url},
                         "previews": {"front": url, "iso": url} }   每次成功运行产出一个版本
{ "type": "done",        "message_id": 123 }
{ "type": "error",       "message": "..." }                      面向用户的中文说明，不含密钥和地址
```

- `tool_start` 的代码默认折叠展示，不进入文字流。
- 一轮对话的事件落库（见 4.4），页面刷新后能重放；SSE 断线重连时用 `Last-Event-ID` 从断点续传。

### 4.4 数据模型（`app/db/schema.sql`，追加，不改旧表）

```sql
-- 一个会话里的 CAD 版本。每次 run_freecad 成功产出一个版本，version 在会话内从 1 递增。
CREATE TABLE IF NOT EXISTS cad_versions (
    id          bigserial PRIMARY KEY,
    session_id  text NOT NULL REFERENCES sessions (id),
    version     integer NOT NULL,
    message_id  bigint REFERENCES messages (id),   -- 产出它的那条助手消息，可为空
    code        text NOT NULL,                      -- 完整的建模代码
    parts       jsonb NOT NULL,                     -- 每个零件的实测与块数
    changes     jsonb NOT NULL DEFAULT '{}'::jsonb, -- 与上一版的差异清单（3.3）
    files       jsonb NOT NULL DEFAULT '{}'::jsonb, -- {格式: COS 键}
    previews    jsonb NOT NULL DEFAULT '{}'::jsonb, -- {视角: COS 键}
    is_current  boolean NOT NULL DEFAULT false,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (session_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS cad_versions_one_current
    ON cad_versions (session_id) WHERE is_current;

-- 一轮对话的事件流，用于刷新后重放和 SSE 断线续传。
CREATE TABLE IF NOT EXISTS turn_events (
    id          bigserial PRIMARY KEY,
    session_id  text NOT NULL REFERENCES sessions (id),
    turn_id     text NOT NULL,
    seq         integer NOT NULL,
    event       jsonb NOT NULL,
    UNIQUE (turn_id, seq)
);
```

- 对话历史继续用现有 `chat_states.history`（pydantic-ai 序列化消息）。**注意体积**：实验里 6 到 8 次运行的历史序列化后是 1.2 到 2.1 MB，因为含图片。落库前把历史里的预览图替换成占位（只保留原图），否则 `jsonb` 会越来越大。原图保留，因为后续追问要继续参照它。
- 文件和预览存 COS，键布局新增 `sessions/{sid}/versions/{n}/{name}`，同步修改 `app/storage/keys.py` 的 `_KEY_RE` 和 `validate_key`，补对应单元测试。文件从节点读出后上传 COS，下载走 COS 预签名或后端转发（沿用现有 `files.py` 的做法）。
- 当前版本回退：事务内把原 `is_current` 置假、目标版本置真，并**把目标版本的代码作为"当前代码"**，下一轮追问基于它。

### 4.5 接口

| 方法与路径 | 说明 |
|---|---|
| `POST /api/sessions/{id}/messages` | 请求体 `{text, attachment_ids}`。响应 `text/event-stream`。有进行中的轮次时返回 409。 |
| `GET /api/sessions/{id}` | 返回消息列表、版本列表（不含代码）、当前版本号。沿用现有路由，扩展字段。 |
| `GET /api/sessions/{id}/versions/{n}` | 单个版本的详情，含代码。 |
| `POST /api/sessions/{id}/versions/{n}/restore` | 设为当前版本。 |
| `GET /api/sessions/{id}/versions/{n}/files/{fmt}` | `fmt` 为 `FCStd|STEP|STL|GLB|PNG`。 |
| `GET /api/sessions/{id}/turns/{turn_id}/events?after=<seq>` | 轮询兜底，3.4。 |
| `GET /api/sessions/{id}/process` | 已正常结束的各轮的过程（中间说明、每次建模的代码、结果、报错和耗时），按最终回复的消息 ID 归组，页面放在最终回复之前。从 `turn_events` 折出，不另存。 |

- 会话、附件、cookie 隔离、软删除的现有逻辑不动。新会话只走新路由。
- 同一会话同一时刻只允许一个进行中的轮次（内存锁加数据库状态），避免历史写冲突。服务重启时进行中的轮次标记为中断，页面显示"上次的回复被中断，可以重新发送"。

## 5. 前端（`web/index.html`）

页面现状是 2200 行单文件，核心是阶段条加决策面板（`STAGES`、`phaseOf` 的 10 个状态、`renderRail`、`renderDock`）。新流程里这些都不存在。**不要边改边留**，一次性删除，否则两套状态会互相干扰。

### 5.1 删除

- 阶段条：`STAGES`、`stageIndexOf`、`renderRail`、`#rail`。
- 阶段状态机：`phaseOf` 及其全部分支、`STATUS_OF`。
- 全部决策面板：`renderDock`、`builtDock`、`confirmTable`、`limitsCardHtml`、`reviewIssuesHtml`、`dockShell` 及相关 CSS（`.dock*`）。
- 旧流程的调用：`/analyze`、`/plan`、`/build`、`/chat`、`/accept-limitations`、`/review`、`/repair`、`/export` 对应的前端函数和轮询逻辑。
- 输入框里"分析完成后只能发送文字"的限制（`renderComposer` 里的 `$('btnAttach').disabled = ... hasScene`）。

### 5.2 保留

会话列表与软删除、ID 弹层、附件上传（缩略图、6 张上限、失败重试）、`#thread` 容器和气泡样式、右侧 `#viewerHost`（three.js 查看器，`window.AiCadViewer`，不改）、零件列表的显示/隐藏/高亮、工具条（线框、轮廓、爆炸视图、自动旋转、重置）、视角切换、深浅色样式。

### 5.3 新增：对话流

- 用户消息：文字加图片缩略图（沿用 `quote` 样式）。
- 助手消息：流式文字。每次 `run_freecad` 显示为一行紧凑的"建模 · 第 N 次 · 成功/失败 · 用时"，点开看代码和错误详情，默认折叠。
- 一轮进行中：输入框禁用，显示"正在建模…"和已用时间；提供"停止"按钮（调用取消接口，后端取消 agent 任务，已完成的版本保留）。
- 每次出新版本，在对话里插入一条"已生成 v3 · 11 个零件 · 查看"，点击在右侧切到该版本。
- 错误：模型失败、节点不可用、超时都用中文单行说明，不展示堆栈。

### 5.4 新增：右侧

- **版本条**：位于查看器上方，`v1 v2 v3 …`，当前版本高亮。点击切换预览（只看，不改当前）。旧版旁有"设为当前"按钮，调用 restore 接口。
- **零件列表标注变化**：相对上一版标出"新增"、"已删除（灰显，可点开看）"、"体积 +53%"、"位移 3.2 mm"。依据是后端 `changes`，不是 agent 的说明。这是追问保护对用户可见的一半。
- **对比原图**：查看器工具条加一个开关，把原图放在 3D 视图旁边（分屏）。这个功能和叠图指标无关，只是让用户肉眼比。
- **下载菜单**：右侧顶部常驻，FCStd、STEP、STL、GLB，文件名带会话短 ID 和版本号。始终下载"当前正在查看的版本"。
- 空状态：没有版本时显示引导文字"上传一张图，我来建模"。

### 5.5 页面状态

用一个很小的状态对象，不再有阶段：

```
S = { sessionId, messages[], versions[], viewingVersion, turn: null | {id, events[]}, attach[] }
```

页面刷新或重连时：`GET /api/sessions/{id}` 取回消息和版本；若有进行中的轮次，用 `events?after=` 或 SSE 的 `Last-Event-ID` 续上。

## 6. 配置与部署

- 新增环境变量：`AICAD_SCRIPT_TIMEOUT`（`cad_run_script` 超时，默认 300；最初是 120，户型这类零件多的模型不够用）。其余沿用。
- 新增环境变量：`AICAD_MEASURE_IMAGE`（设为 `enabled` 时第一轮先量图，见 7.1，默认关闭）。它依赖节点上的 `cad_measure_image`：**先部署节点代码，再打开开关**。节点没更新时，量图任务会以“未知的工具”失败，web 侧把它当作没有量图，这一轮照常进行，日志里有一条 warning。
- `numpy`、`PIL`、`scipy`、`matplotlib` 在 FreeCAD 自带 Python 里已有（实测 numpy 1.26、PIL 12、scipy 1.16、matplotlib 3.10），节点上执行的代码不需要新依赖。**web 应用自己的 venv 没有 numpy 和 PIL**，所以任何图像处理（剪影、叠图）都放在节点侧的 `script_runner.py` 里，不放进 web 应用。
- 节点代码由 `.github/workflows/deploy.yml` 的 `deploy-node` 自动更新，会重启 `freecad-node`，**中断正在跑的建模**。按 DEPLOY.md 第九节的要求，选空闲时间推送，并先确认 `jobs/queue` 和 `running` 为空。
- 本项目约定：提交和推送都在 `deploy/combined` 分支，推送即部署。**开发请在功能分支上做，合入前不要推到 `deploy/combined`。**

## 7. 风险与已知限制

### 7.1 外形贴合度不够

实验最好的 IoU 是 0.53，多数 0.2 到 0.45，肉眼看是"大致像"。已知的系统性偏差：耳挂偏窄偏矮，出音嘴偏小。**这是本期要尽量改善但不保证解决的问题**，见 8 的"外形提升"任务。验收不以 IoU 为准，以人眼对比为准（9.2）。

**量图（2026-12-09 接入，默认关闭）**：`AICAD_MEASURE_IMAGE=enabled` 时，第一轮对话先让节点执行 `cad_measure_image`（`runtime/freecad/image_measure.py`），从线稿原图量出每只耳机在 13 个高度上的 x 区间，由 `app/agent/measure.py` 拼成文字，附在发给模型的第一条用户消息后面。库里的用户消息仍是用户原话，数字只给模型。
- **单位是相对单位**：整体高度 = 100。图上没有标尺，真实高度量不出来，所以不假设；提示词要求模型先按产品常识估整体高度 H（mm），再乘 H / 100。
- **自动提取剪影**：灰度低于 160 的像素当线条，3 像素以内的断口先接上，再从画布边缘泛洪，没被灌到的区域就是主体。在耳机线稿上与手工剪影的 IoU 为 0.98。
- **前提不满足就不量**（返回原因，web 侧记 info 日志，这一轮照常进行）：中间调占比超过 0.15（不是线稿）、没有线条、剪影面积不到线条的 3 倍（轮廓没闭合）、主体不是左右两个、左右面积比低于 0.8。最后两条依赖左右对称，只对成对产品有效。长边超过 1800 像素的图先缩小；超过 1200 万像素或 2 MB 的图不量。
- **没有验证过的事**：量图是否提高线上建模质量。T7 里 IoU 从 0.39 升到 0.84 的结果用的是旧版量图（手工剪影、整体高度假设 75 mm），而且运行失败率从 6/29 升到 15/30。新版的单位和提示词都变了，**打开开关前要先用 `scripts/eval_codegen.py --measure` 在至少两张图上、每组 5 次重新对比，同时看建模成功率和运行失败率**，不只看 IoU。
- 只在这一张线稿上标定过阈值（160、0.15、3 像素、0.8）。笔画更细或带灰色阴影线的图可能被判成"不是线稿"而跳过，这是预期的保守行为。

### 7.2 追问的保护靠工具层，不靠模型

提示词写"保持不变"无效（实验里每次都有无关零件被改）。3.3 的四层保护里，变化清单和版本回退是必须做的，代码常驻上下文是辅助。

### 7.3 节点执行模型写的代码（最大的风险）

- 节点是 root 进程，白名单和 AST 检查只能挡误用，挡不住有意的攻击（`FreeCAD`/`Part` 本身能读写文件）。
- **线上当前没有门禁。** `deploy/Caddyfile` 写了 `basic_auth`，但 2026-12-08 实测 `https://cad.agent2agent.chat` 不带账号访问 `/`、`/healthz` 和接口都返回 200，响应里没有 `WWW-Authenticate`，服务器上实际生效的 Caddy 配置与仓库不一致，原因没有查。2026-12-08 用户决定先保持这个状态，不处理。
- 这意味着 `cad_run_script` 一旦部署，任何知道域名的人都能让节点上的 root 进程执行代码（白名单和 AST 只能挡误用）。原先"单用户门禁、只给受信任的内部使用者"的前提目前**不成立**。T1 到 T5 在功能分支上开发不受影响，**但合入 `deploy/combined`（推送即部署）之前，必须重新决定：恢复门禁，或做节点降权执行，或接受这个风险并记录。**
- 要对更多用户开放之前，必须做节点降权执行：给 `cad_run_script` 单独的低权用户、无网络、只写工作目录、内存与 CPU 限制。需要改 `freecad-node.service`、`guard.py`、`Executor` 的子进程启动，会重启节点。**这一项不在本期，但上线说明里要写清楚这个前提。**
- 记录（2026-12-08）：T8 提交后、推送前再次向用户说明上面的风险，用户选择接受并要求推送。门禁和节点降权都没有做，`cad_run_script` 随这次推送首次上线，线上仍无门禁，节点上以 root 执行。要对更多用户开放之前的前提见上一条。
- 另一条路是腾讯云 AGS 沙箱（E2B 兼容 SDK，适配层在 `app/sandbox/e2b.py`，目前无调用方）。2026-12-08 实测：北京、广州的 `tccli ags DescribeSandboxToolList` 都返回 0 个工具，0 个实例；`.env` 里的 E2B 凭证有效（`Sandbox.list` 调通），但 `SANDBOX_TOOL=aicad-sandbox` 在工具列表里查不到。历史上改走 SSH 节点的原因（见 git 提交 `a314b6f`、`6aa4fab`，以及被删的 `docs/ops/freecad-runbook.md`，用 `git show ac3a9a2^:docs/ops/freecad-runbook.md` 可读）是自定义镜像入口当时未开放、镜像里缺 `/usr/bin/envd`。`tccli ags CreateSandboxTool` 现在支持 `ToolType=custom` 和 `CustomConfiguration.Image`，值得再试，但会创建计费资源，要先征得同意。FreeCAD 镜像在 TCR：`ccr.ccs.tencentyun.com/aicad/freecad:1.1.4`（2026-12-02 记录，未重新核对）。

### 7.4 性能

- 一轮建模 195 到 260 秒，追问 36 到 140 秒。主要是模型请求，FreeCAD 每次 6 到 8 秒。
- 节点单任务串行，且内存只有 940 MB。多人同时使用会排队，需要在页面上显示排队位置（沿用 `queue_ahead`）。
- 扫掠自相交导致的失败占失败总数的一半以上（7/12），提示词里已写"点沿弯曲均匀取、转弯处密一些、不要折回"，没有解决。可选的改进：让 `sweep` 在检测到自相交时自动稀疏化路径点后重试一次，错误信息里给出最近的两个冲突点。**这项要单独验证再上，不要默认认为有效。**

### 7.5 其他

- 只用一张线稿图验证过。照片、有透视的图、结构差异大的产品都没测。
- thinking 模式没有对比测试，默认关闭。
- 导出文件的格式核对：STL 读回为闭合网格，GLB 读回核对面片数和体积比，STEP 读回核对实体总数，FCStd 用 zip 结构核对。这些在本机沙箱里通过，节点上（Linux、root）未验证。

## 8. 任务拆解与顺序

每个任务给出验收标准。**建议一个任务一次提交。**

| # | 任务 | 验收 |
|---|---|---|
| T0 | SSE 通道验证（3.4）：探针端点加在 CVM 上实测 | **已完成，选定 SSE**（结果见 3.4）。5 个事件间隔约 1 秒到达，探针已删除 |
| T1 | `fc_helpers.py`、`script_runner.py` 搬入 `runtime/freecad/`，登记 `cad_run_script`；AST 与白名单（4.2.2）；单元测试（普通 Python 可测的部分用假 FreeCAD，需要 FreeCAD 的放 `tests/py`） | 用 `scratch/codegen_spike/runs/` 里成功运行的 3 份代码（`runs/work/*/code.py`，挑 `result.json` 里 `ok` 为真的）在本机 `freecadcmd` 下跑通；恶意代码样例（`import os`、`open('/etc/passwd')`、`().__class__`）被拒绝 |
| T2 | 节点客户端 `run_script`、导出文件落 COS、`cad_versions` 表、`keys.py` 新布局 | 单元测试用假 SSH 客户端；本机替身节点（`scripts/local-app.sh` 里的 local-node）端到端跑通一次，文件进 COS |
| T3 | Agent：提示词、`run_freecad` 工具、历史图片裁剪、变化清单（3.3）、事件模型（4.3） | 用 `FunctionModel` 写 agent 层测试：工具返回结构、历史裁剪、变化清单对"新增、删除、体积变化、重命名"四种情况正确 |
| T4 | 接口（4.5）：`/messages`（SSE 或轮询）、版本接口、取消、重放、同会话互斥 | `TestClient` 测试；中断重连测试（`Last-Event-ID`） |
| T5 | 前端：删除旧阶段（5.1），实现 5.3、5.4 | 本机 `sh scripts/local-app.sh` 起服务，浏览器里上传耳机图完成一次建模加一次追问，右侧出版本、变化标注和下载 |
| T6 | 回归评估脚本：把 `scratch/codegen_spike/spike_agent.py` 整理成 `scripts/eval_codegen.py`，固定原图、固定追问，输出成功率、IoU、追问影响范围 | 能在 3 次运行内复现第 2.1 节的数量级（成功建模、IoU 0.2 到 0.5、追问变化清单非空） |
| T7 | 外形提升（7.1）：先量图再建模的提示词试验、扫掠自动稀疏化（7.4）。**每项先在 T6 的脚本上做 A/B，每组至少 5 次，有改善再合入** | 以 IoU 均值和人眼对比为准，不提升就不合入 |
| T8 | 清理旧链路：`app/api/analysis.py`、`build.py`、`chat.py`、`files.py`（旧），`app/contracts/`、`app/services/` 里不再使用的部分，`app/llm/agents.py` 旧的 `analyze_scene` 等，`prompts/*.md`，对应测试 | **放在新流程上线稳定之后**，单独一次提交，删之前确认 `grep` 无引用 |

顺序：T0 先行（它决定 T4 和 T5 的传输方式），T1 到 T4 后端可以并行，T5 依赖 T3 和 T4，T6 在 T3 之后，T7 在 T6 之后，T8 最后。

### 8.1 进度（2026-12-08）

- T0：已完成（`f89fa08`），选定 SSE。
- T1：已完成（`16080cb`）。T2：已完成（`05eea02`）。T3：已完成（`87cbae5`）。T4：已完成（`df1009a`）。
- T3 之后补了一处：一轮对话里多次成功运行只保留最后一个版本（`3c696f9`），页面里变化标注相对本轮开始时的当前版本，给模型看的变化清单仍相对上一次运行。
- T5：已完成（`123b582`）。页面由用户在本机验收，没有做浏览器自动化测试。
- T6：已完成（`9cfa7c2`、`d717cd9`）。`scripts/eval_codegen.py` 的 `result.json` 带每次运行的结果，`summary.json` 汇总失败原因。
- T7：部分完成。
  - 已合入：`sweep` 路径弯得比截面急时自动缩小截面（最多 25%），并通过 `notices` 告诉模型（`8ec18fc`）。
  - 实验中查出并修复了两处 FreeCAD 段错误：受限环境拒绝 `PartEnums` 导入导致 `Part.makeCompound` 崩溃（`9eeb2f1`）；`makeFillet` 在边数很多、边很短的形体上崩溃，现在调用前拦截，进程崩溃和超时作为结构化错误交还模型，不再结束整轮（`b19561e`）。
  - 量图：2026-12-09 接入线上，默认关闭，见 7.1。原先的三个阻碍：手工剪影（已改为自动提取）、整体高度假设 75 mm（已改为相对单位，由模型估）、没有从任意图提取剪影的办法（线稿已解决，照片没有）。**没解决的：新版量图的收益没有重新测过，失败率偏高的原因（我的推测是模型照数字建出更复杂的形体）没有验证。**旧版结果：耳机图一张、每组 5 次，基线 IoU 均值 0.392（建模 5/5，29 次运行失败 6 次）；附测量数字 0.843（5/5，30 次运行失败 15 次）；合入 `sweep` 缩小和提示词后 0.702（4/5）；再修了两处崩溃并加追问后 0.86（建模 3/5，追问 2/3）。
  - 还没处理的失败类型：全角括号等语法错误（可在 `check_source` 里转成明确的中文提示）、`Cannot normalize null vector`、几何无效（占比最大）、`Geom_TrimmedCurve` 参与 `fuse`、OCC `BRep_API: command not done`。
- T8：已完成（`6ffcd19`）。删了 4 个旧路由（15 个接口）、`app/contracts/`、`llm/agents.py`、`llm/extract.py`、13 个旧服务、`db/jobs.py`、`db/tasks.py`、`sandbox/store.py`、`prompts/estimate.md`、3 个配置项和只测旧链路的测试。保留：`prompts/` 里另外 4 个（Node 侧 `lib/analysis.js` 在读）、`sandbox/e2b.py`、`schema.sql` 里的旧表、`keys.py` 里旧的 `jobs/` 键布局。
- T8 带来的变化：跨会话并发准入随 `build_admission.py` 删除，现在只有同会话互斥（4.2.4）；旧链路上报的 CLS 事件 `kimi_call`、`kimi_raw_output` 没了，对话链路还没有接入上报，目前只剩 `service_start`。

## 9. 测试与验收

### 9.1 自动化

- 现有测试里与旧链路强绑定的（`test_contracts.py`、`test_layout.py`、`test_plan_fallbacks.py`、`test_progress.py`、`test_result.py`、`test_repair_review.py`、`test_limitations.py`、`test_export_gate.py`、`test_build_*.py`、`test_reestimate.py`、`test_chat_reestimate.py`、`test_dimensions_route.py`、`test_unknown_ratio.py` 等）T8 已随旧代码一起删除（`test_llm.py`、`test_db.py`、`test_api.py`、`test_sandbox.py` 等混合文件只删了旧用例，保留的部分见 `6ffcd19`）。
- 能保留的：`test_ssh_sandbox.py`、`test_freecad_node_guard.py`、`test_freecad_node_cleanup.py`、`test_node_deploy.py`、`test_storage.py`（需随 `keys.py` 扩展）、`test_db.py`、`test_config*.py`、`test_llm.py`、`test_sandbox.py`。
- Agent 层测试不调真实模型：用 pydantic-ai 的 `FunctionModel` 或仓库里现有的假网关（见 `tests/unit/test_llm.py`）。

### 9.2 人工验收（上线前）

用 `scratch/codegen_spike/ref/ref.png` 的耳机线稿，在本机和 CVM 各做一次：

1. 上传图，不加任何文字，agent 在一轮内建出模型；右侧出现 3D 和零件列表；四种格式都能下载并能在 FreeCAD 里打开。
2. 发"耳挂再细一点，出音嘴做得圆润一些"。右侧出现 v2，零件列表标出变化；用肉眼核对**没被点到的零件**（按键、壳体）的变化标注是否合理。
3. 把 v2 退回 v1，再发一次不同的追问，确认基于 v1 的代码修改。
4. 刷新页面，对话、版本、3D 都还在。
5. 一轮进行中点"停止"，已产出的版本保留。
6. 模拟节点不可用（停掉 `freecad-node`），页面给出中文说明，不展示堆栈。

## 10. 给执行者的注意事项

- 项目约定见 `~/.claude/CLAUDE.md` 和仓库内的 `AGENTS.md`：中文回复、中文注释、解释简洁。
- `.env` 里有真实密钥（Kimi、COS、数据库、E2B、TCR）。读取时只取变量名确认存在，不要把值写进任何文件、日志、提交或 CLS 上报。`spike_agent.py` 只读 `KIMI_*` 三行，沿用这个做法。
- 本机验证用的 `runner_local.py` 依赖 macOS 的 `sandbox-exec`，只在开发机用。**不要把它部署到节点**，节点是 Linux。
- FreeCAD 的几个已踩的坑：
  - 受限环境里 `FreeCAD.openDocument` 会在 `~/Library/Caches` 建文件而崩溃，FCStd 读回用 `zipfile`。
  - `sweep` 的 `corner_radius` 等于截面最小边的一半时，OCC 报 `Line through identical points`，信息不明；`fc_helpers.sweep` 已在调用前检查。
  - 中文文件名需要 `LANG=C.UTF-8`（`Executor` 已设置）。
  - 零件名只能用英文字母、数字、下划线；中文放在 `note` 里。
- 被 `Write` 拒绝时先重新 `Read` 文件再写，不要覆盖别人的改动。
- 每个任务完成后，按 T 编号单独提交，提交信息说明做了什么、怎么验证的。
