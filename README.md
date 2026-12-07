# dsh-ai-cad

DeepSeek Harness 插件：把文字和机械图片转换为可编辑的参数化 FreeCAD 模型，输出 FCStd、STEP、STL，以及按部件拆开的 GLB。

## 结构

| 部分 | 位置 | 说明 |
|---|---|---|
| Preset 与 Node 工具 | `cordis.patch.yml`、`index.js`、`lib/` | Node，无依赖。Kimi 侧：`cad_analyze_image`、`cad_confirm_dimensions`、`cad_create_plan`、`cad_propose_repair`、`cad_review_preview`；进度侧：`cad_job_status`、`cad_list_jobs`；用户决定：`cad_review_decision`、`cad_approve_repair` |
| 右侧结果页 | `client-src/`、`client.js`、`lib/result.js` | 浏览器端，见下文“右侧结果页”。`client.js` 是构建产物，已提交 |
| Kimi 配置 | `config/model.yaml`、`~/.dsh/.env` | 变量名 `llm_url`、`llm_model`、`llm_key`，只有 Node 侧读取 |
| 契约 | `contracts/` | MechanicalScene、CADPlan 的 JSON Schema，FreeCAD 工具参数契约 |
| Skills | `skills/` | 五个 CAD skill，按需加载 |
| FreeCAD MCP | `mcp/freecad-mcp/` | Python 3.12 venv，stdio，工具名 `mcp__freecad__cad_*` |
| FreeCAD 执行 | `runtime/freecad/` | 在 FreeCAD 自带 Python 里运行，每个任务一个 `freecadcmd` 进程 |

## 依赖

验证环境：macOS arm64。Intel Mac 未测试。

| 依赖 | 版本 | 用途 | 安装 |
|---|---|---|---|
| DeepSeek Harness | `>=0.2.2-rc.5 <0.3.0`（见 `package.json` 的 `engines.dsh`） | 宿主，提供 plugin_manager 和 preset 机制 | 自行安装 |
| FreeCAD | 1.1.4（自带 Python 3.11） | 建模、导出，每个任务起一个 `freecadcmd` 进程 | `brew install --cask freecad` |
| uv | 0.8 及以上 | 创建 MCP 的 Python 虚拟环境，并按 `uv.lock` 装依赖 | `brew install uv` |
| Python | 3.12（`>=3.12,<3.13`） | 运行 FreeCAD MCP Server | 不用单独装，`uv sync --python 3.12` 会自动下载 |
| Kimi 网关账号 | OpenAI 兼容接口，模型需支持图片输入 | 图片分析和 CAD 规划 | 向网关提供方申请 `llm_url`、`llm_model`、`llm_key` |

Python 包由 `mcp/freecad-mcp/pyproject.toml` 声明，`uv.lock` 锁定版本：`mcp>=1.2,<2`、`pydantic>=2.7,<3`。开发时另有 `pytest>=8`。

Node 侧没有 npm 依赖，不需要 `npm install`。插件在 Harness 内运行，使用 Harness 自带的 Node。只有跑 `npm test` 才需要系统里的 Node，版本 20.3 及以上（`lib/kimi.js` 用了 `AbortSignal.any`）。

## 安装

1. 克隆并建 Python 环境。`.venv` 不在仓库里，必须本地创建：

   ```sh
   git clone https://github.com/Sam-run/harness_CAD.git
   cd harness_CAD/mcp/freecad-mcp && uv sync --python 3.12
   ```

2. 改 `cordis.patch.yml` 里的绝对路径。`mcp-freecad` 插件的 `command`、`args`、`cwd` 三行都写着作者本机的 `/Users/shenzhu/one_more_thing/harness_CAD`，替换成你克隆的实际路径。

3. 配置 Kimi。在 `~/.dsh/.env`（没有就新建）写入：

   ```sh
   llm_url=<OpenAI 兼容网关地址，填到 /v1 这类前缀，代码会追加 /chat/completions>
   llm_model=<Kimi 模型名>
   llm_key=<API Key>
   ```

   | 变量 | 必填 | 说明 |
   |---|---|---|
   | `llm_url` | 是 | 网关地址 |
   | `llm_model` | 是 | 模型名 |
   | `llm_key` | 是 | 密钥，只从环境变量读取，不要写进配置文件 |
   | `ai_cad_thinking` | 否 | 设为 `enabled` 开启深度思考，默认关闭，开启后明显更慢 |
   | `AICAD_FREECADCMD` | 否 | `freecadcmd` 路径，默认 `/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd` |
   | `AICAD_DATA_DIR` | 否 | FreeCAD 任务和模型文件的目录，默认 `data/freecad` |
   | `AICAD_JOB_TIMEOUT` | 否 | 单个 FreeCAD 任务的超时秒数，默认 600 |

   也可以在 `cordis.patch.yml` 里 `ai-cad` 插件的 `config` 下写 `kimiBaseUrl`、`kimiModel`，它们优先于环境变量。`config/model.yaml` 只记录变量映射，代码不读取它。

4. 运行启动检查，确认 FreeCAD 和 MCP 能起来：

   ```sh
   python3 scripts/check_env.py
   ```

   检查四项：`freecadcmd` 能否运行；用 venv 的 Python 真起一个 MCP 并走 stdio 握手，工具列表与 `contracts/cad-tools.json` 对账；`cordis.patch.yml` 里的三个路径是否存在；MCP 当前是否在运行。前两项失败会给出修复命令。第四项在会话打开前只是提示。

5. 在 Harness 里执行：“用 plugin_manager 的 install_bundle 装 `<克隆路径>`”（路径形式为 `link:<克隆路径>`）。

6. 重启 Harness，新建会话，选 preset **AI CAD 设计师**。修改 `~/.dsh/.env` 后同样需要重启。会话打开后再检查一次，要求 MCP 正在运行：

   ```sh
   python3 scripts/check_env.py --running
   ```

   FreeCAD 没有常驻进程，每个建模任务才起一个 `freecadcmd`，所以“FreeCAD 已启动”指它能被拉起，由第一项检查覆盖。MCP 由 Harness 在会话里拉起，`--running` 通过它在数据目录里的登记判断进程是否存活。数据目录改过时，运行前设置同样的 `AICAD_DATA_DIR`。

### 部署到腾讯云（公网访问）

部署用的 Kimi 配置写在项目 `.env` 里，变量名与 `~/.dsh/.env` 的 `llm_*` 不同，两边互不影响。`llm_url`、`llm_model`、`llm_key` 仍供 DeepSeek Harness 使用，不要改成 Kimi 的值。

```sh
KIMI_BASE_URL=https://api.moonshot.cn/v1
KIMI_MODEL=kimi-k3.1-pro
KIMI_API_KEY=<Moonshot API Key>
```

| 变量 | 必填 | 说明 |
|---|---|---|
| `KIMI_BASE_URL` | 是 | Moonshot OpenAI 兼容地址，代码会追加 `/chat/completions` |
| `KIMI_MODEL` | 是 | 模型名，当前用 `kimi-k3.1-pro` |
| `KIMI_API_KEY` | 是 | 密钥。部署时用腾讯云凭据管理服务注入环境变量，不要写进配置文件或仓库 |

项目根目录的 `.env` 已加入 `.gitignore`，不会被提交。

## 验证安装

先跑启动检查（不到 1 秒），它能定位大多数环境问题：

```sh
python3 scripts/check_env.py            # 会话打开前
python3 scripts/check_env.py --running  # 会话打开后，要求 MCP 正在运行
```

再按从底层到上层的顺序排查：

```sh
# 1. FreeCAD 能运行。首次启动约 17 秒；被 macOS 拦截时先手动打开一次 FreeCAD.app
/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd runtime/freecad/spike/p0_basic.py

# 2. MCP 和建模链路，约 2 分钟
cd mcp/freecad-mcp && .venv/bin/python -m pytest ../../tests/py -q

# 3. Node 侧用例，不联网
npm test
```

还有一环没有自动化覆盖：在 Harness 桌面应用里挂载 preset 并跑完整流程（`desktop` profile 只能由 Electron 应用管理，命令行无法启动）。前三步都通过但会话里工具不可用时，先查这一环。

## 日志查询（腾讯云 CLS）

服务通过 `app/observability/cls.py` 把事件上报到腾讯云 CLS，事件名包括 `service_start`、`kimi_call`（含失败的 `ok=False`）和 `kimi_raw_output`。查询用 `tccli`。

| 项 | 值 |
|---|---|
| 地域 | `ap-beijing` |
| 日志主题 | `cad-app`，TopicId `20918012-827c-46c9-85ca-1f3f08e91158` |
| 所需 CAM 策略 | `QcloudCLSReadOnlyAccess` |

密钥放在 `~/.tccli/default.credential`（JSON，字段 `secretId`、`secretKey`），文件权限设为 `600`。不要把密钥写进仓库。`tccli` 不读取 `default.configure` 里的 credential 段。

```sh
# 列出主题
tccli cls DescribeTopics --region ap-beijing --Limit 100

# 搜索最近 30 分钟内含某个关键字的日志（毫秒时间戳）
FROM=$(( $(date -j -v-30M +%s) * 1000 )); TO=$(( $(date +%s) * 1000 ))
tccli cls SearchLog --region ap-beijing --TopicId 20918012-827c-46c9-85ca-1f3f08e91158 \
  --From $FROM --To $TO --Query "kimi_call" --Limit 100
```

`--Query` 支持 `OR`，例如 `"kimi_call OR kimi_raw_output"`。时间参数是毫秒，按北京时间换算时要带 `+0800`。

### 规划失败时的排查

规划服务部署在 CVM `aicad-app-cvm`（43.143.216.99，北京1）上，服务的 CLS 配置写在 `/etc/harness_cad/app.env`。服务启动时会上报 `service_start`，之后每次 Kimi 调用上报 `kimi_call`，解析失败时上报 `kimi_raw_output`。规划任务的 ID 以 `plan-` 开头，按它搜索可以找到对应的请求。

```sh
FROM=$(( $(date -j -v-1H +%s) * 1000 )); TO=$(( $(date +%s) * 1000 ))
tccli cls SearchLog --region ap-beijing --TopicId 20918012-827c-46c9-85ca-1f3f08e91158 \
  --From $FROM --To $TO --Query "plan- OR kimi_call" --Limit 100
```

如果一段时间内没有任何 `service_start` 或 `kimi_call`，先检查服务器上 `/etc/harness_cad/app.env` 里是否有四个 `CLS_*` 变量。`CLS_*` 缺任何一个时，上报会静默关闭，不会报错。

## 开发

```sh
cd mcp/freecad-mcp && uv sync --python 3.12     # 建 MCP 环境
npm install                                       # 只有构建浏览器端要用：esbuild、three（devDependencies）
npm run build:client                              # 改了 client-src/ 之后重新生成 client.js，并提交它
npm test                                          # Node 侧用例，不联网。含固定计划回归（tests/js/regression.test.js），需要本机有 FreeCAD，约 70 秒，没有就跳过
cd mcp/freecad-mcp && .venv/bin/python -m pytest ../../tests/py -q   # Python 侧，需要已安装 FreeCAD，约 3 分钟（187 个用例）
```

## 执行进度与恢复

Node 侧不依赖模型上报进度：`cad_job_status` 直接只读 FreeCAD MCP 的任务目录（`<数据目录>/jobs/{queue,running,results,logs}`），
按“同一工具且计划参数是任务入参的子集”把每个 FreeCAD 任务对应到 CADPlan 的步骤（修复可以自行调整的参数 `TUNABLE_ARGUMENTS`，如 `root_chord`、`sections`，不参与比较：重做用了新值仍是这一步），推导出每步状态，并推进任务状态
`MODELING → VALIDATING → REVIEWING → EXPORTING → COMPLETED`（`REVIEWING` 见下文“预览自评闸门”）。后台每 5 秒同步一次（`syncIntervalMs`，0 关闭），工具调用时也会同步。

- 模型做完之后又改了模型（追加修改），旧的校验和导出标记为 `STALE`，任务回到 `VALIDATING`，不会误报完成。
- 模型把校验期望改松再提交，入参不覆盖计划，不算完成计划里的校验步骤。
- Kimi 请求（分析、规划、修复、预览自评）遇到连接失败、429、502、503、504 时自动重试一次，等 `Retry-After`，没有就等 2 秒，最长 15 秒，等待中用户取消会立即结束。超时、500 和其他 4xx 不重试：超时已经等满了时限，4xx 多半是密钥或参数有误。
- 分析或规划阶段失败时任务是 `FAILED` 且还没有计划，`cad_job_status` 的提示按失败位置指向该重做的一步（重新分析、先确认尺寸、或直接重新规划），不会让模型去调只能修建模步骤的 `cad_propose_repair`。
- 重新规划（`cad_create_plan` 带 `replan: true`，或失败后重新规划）会清零当前计划的 `repairs`、`repair_log` 和 `progress`。清零之前，被替换的计划存进任务记录的 `plan_history`（最近 10 份：计划 ID、当时的失败步骤和错误、修复次数和方案、装配部件、校验期望），并和新计划比较，把装配部件的增减、实体数、外径、总长、容差和包含检查的变化写进返回文本（`changes`）。`cad_job_status` 和结果页清单里，`repairs` 只算当前计划，`replans` 是重新规划次数，`repairs_total` 是整个任务累计的修复次数，`earlier_plans` 是被替换计划的失败。
- 修改参数（`cad_modify_component`）区分“值已写入”和“几何已更新”：改 `Params` 时返回 `bindings`（每个全局参数驱动了哪些组件属性）、`unbound`（只写进表格、没有组件引用的参数）和 `geometry_changed`（修改前后最终组件的实际对比）；改组件属性时返回 `readback`。属性名写错时错误里列出该组件可写的数值属性（只读、隐藏的不列），并指出常见的对应关系，例如创建工具的 `tip_radius` 对应属性 `TipRadius`。
- 失败后 `cad_propose_repair` 让 Kimi 给出参数补丁，最多 3 次；改用户给定尺寸、改全局参数、覆盖文件、放宽校验期望、改装配方式（`mode`，它决定最终实体数）由代码判定为需要用户确认。
- 修复方案的重做参数要写回计划，计划才和实际建模对得上：不需要确认的方案在开始修复时写回；需要确认的方案在用户同意、模型调用 `cad_approve_repair` 时写回，并在修复记录里留下同意的时间和原话。同意之前任务停在 `REPAIRING`，`cad_job_status` 的提示要求先问用户。装配方式变了，校验的期望实体数按新计划重新推算（compound 是各部件实体数之和）；改成 fuse 时实体数取决于几何，推算不出来，期望保持原值并写明，不悄悄放宽也不删除。Kimi 判断没有可行的自动修复时，任务保持 `FAILED`，不消耗修复次数，也不进入 `REPAIRING`（那个状态是在等一个要执行的方案），工具返回的文字要求停止并向用户报告。
- `cad_create_plan` 在 `MODELING`、`VALIDATING`、`REVIEWING`、`EXPORTING`、`COMPLETED` 下沿用已有计划，不请求 Kimi；`FAILED`、`REPAIRING` 下会重新规划并清空进度，失败要走 `cad_propose_repair`。
- 会话中断后 `cad_list_jobs` 找回任务，`cad_job_status` 给出真实进度和下一步。
- Node 与 MCP 必须指向同一个数据目录，现在由代码核对，不再靠人记得：MCP 启动时在 `<数据目录>/instances/<pid>.json` 登记自己实际使用的目录（设备号和 inode），
  Node 读进度前先比对。两边默认都是 `<bundle>/data/freecad`；改了 MCP 的 `AICAD_DATA_DIR` 时，在 `ai-cad` 的 config 里设 `freecadDataDir`。
  核对不通过时 `cad_job_status` 返回 `monitoring: false` 和 `monitor_problem`（写明 Node 读的路径和 MCP 实际写的路径），任务状态不会被错误数据改写，修复和预览自评也会拒绝执行。
  按 inode 比较，所以符号链接、大小写不同的写法都算同一个目录；MCP 进程已退出时，残留的登记按 pid 判断为无效。
- `cad_render_preview` 用 matplotlib 在 FreeCAD 自带 Python 里出图（正交投影，PNG 640×640），`cad_review_preview` 把图交给 Kimi 判断结构是否符合需求。结论是导出前的闸门，见下文。

## 固定计划回归

`tests/js/regression.test.js` 用固定的小样例计划（`tests/fixtures/mini_engine_plan.json`，R4 涡扇的缩小版：3 段开窗机匣、风扇叶片阵列、compound 装配）在真实 FreeCAD 里从头执行，核对结果是否可重复：

- 链路是真的：`tests/py/plan_runner.py` 按 MCP 的参数模型整批提交、逐步领取执行，写出真实的任务记录；Node 侧再用 `syncJob`、预览自评闸门和结果清单去读。
- 正常路径：原计划的校验首次通过（14 个实体、包围盒 400 × 373.205 × 660 mm、开窗那一向比外径小），预览自评放行，STEP、STL、GLB、FCStd 读回，任务到 `COMPLETED`。两个独立目录各跑一遍，清单里的数字一致。
- 负例：实体数写成组件个数、叶尖越出机匣、外径期望写错，校验必须拦住，导出被取消，任务是 `FAILED`。
- 本机有 R4 的计划（`data/plans/` 不随 Git 分发）时，还会跑完整 R4：296 个实体、包围盒 700 × 660 × 1500 mm、9 个 GLB 部件，约 45 秒。

R3 的历史状态（原计划把部件数当实体数，并要求开窗机匣 X、Y 两向都等于外径）不再整份保留：样例的期望值就是按正确规则写的，规范化会把写成组件个数的实体数校正成按阵列展开后的数量。

## 预览自评闸门

校验通过后，导出和“完成”要等预览自评放行，不再是“完成之后才发现不符合”：

- 计划里的预览步骤放在校验之前（代码调整，不依赖 Kimi 的排序）。校验通过后调用 `cad_review_preview`。
- 自评通过：放行，进入导出。自评发现 `major` 问题，或预览还没评：任务停在 `REVIEWING`，不会变成 `COMPLETED`，即使主模型绕过提示照样导出。
- 用户决定：`cad_review_decision` 的 `accepted`（看过问题，接受现状）或 `skipped`（渲染或自评一直失败，跳过）。只有用户明确说了才能调用。决定只对那一次预览有效，重新渲染或模型改过后作废。
- 导出发生在放行之前时，`cad_job_status` 的 `warnings` 会写明。
- 只对新生成的计划生效（任务记录里的 `review_gate`）。旧任务的状态推导不变。

## 计划校验与布局修复

计划里的校验由代码按 Scene 补齐，不靠 Kimi 记得写（`lib/contracts.js` 的 `normalizePlan`）：

- `expect_length_mm`：Scene 的 `assembly.overall_length`，核对轴向总长。
- `expect_bbox_diameter_mm`（非风扇机型）：取 Scene 里已确认的 `assembly` 外径（`overall_diameter`、`max_outer_diameter`、`maximum_outer_diameter`、`max_casing_diameter`、`outer_diameter`，来源不是 `estimated` 和 `unknown`）。规划模型自己写的值会被覆盖，Scene 里没有已确认的外径就删掉这项，不做外径校验。风扇转子仍用规划里的风扇外径。这条只在 Python 后端（`app/contracts/checks.py`）生效。
- `expect_within`：Scene 里 `contains` 关系的容器（机匣）和被包含的部件，核对部件在容器里面。部件放到机匣外面时，外径和实体数都看不出来，只有它能发现，失败信息会写出每个越界部件的实际范围和容器范围。容器是管体（有同轴内壁，开窗的也算）时按装配适配核对：轴向落在容器的轴向范围内（容差是 `bbox_tolerance_ratio` 乘容器轴向长度），径向不超过内壁半径（不放宽），阶梯形机匣按各段内孔分别核对。开窗会切小容器的包围盒，但不改变内壁，所以不用包围盒判断径向，窗口一侧的同轴部件不会被误报。容器没有内壁（实心体、方盒）时仍按包围盒核对。
- `expect_solids`：`compound` 装配时按计划的步骤重新推算（`expectedSolids`）：图元和叶片各 1 个，阵列是 `count` × 源组件的实体数，装配取各组件之和。Kimi 常把它写成组件个数，而一个阵列组件展开后有很多实体，照写会让正确的模型校验失败。`fuse` 融合后的实体数取决于几何是否相交，推算不了，保留 Kimi 写的值。
- `expect_part_solids`：校验目标是装配体时，按计划推算的每个部件应有的实体数（部件名 -> 个数），由代码补齐，Kimi 不用写；fuse 装配的总数推算不出来，但融合前各部件的数仍然确定，所以也有。它不参与通过与否，只在实体数不符时让错误写出是哪个部件多了或少了，例如 `实体数量 10，期望 9。各部件实体数：BLin 3 个（计划 2 个），其余 2 个与计划一致`；部件都与计划一致时写“都与计划一致”，说明差别在期望值上，不在建模；推算不出来的部件标“计划推算不出来”。单个组件、没有部件明细时错误只有总数。
- 预览调整到校验之前，导出总是追加 GLB。

外径（`expect_bbox_diameter_mm`）的对账：X、Y 两个方向都不能超过期望外径（偏心或错位的部件会撑大包围盒），且较大的那个方向要等于它。管体开了窗口时，窗口一侧被切掉，那个方向小于外径是正常的，不算失败。

规划完成后、建模前，Python 后端按计划里的基础件参数估算包围盒，核对 `expect_within` 里的部件能否放进容器（`app/contracts/layout.py` 的 `layout_conflicts`）。结果在规划任务的 `layout_warnings` 里，页面在“规划已就绪”面板列出，按钮改为“仍然建模”。它只提示，不拦截建模，也不改计划，规划时算一次，随任务记录保存。这是估算，宁可漏报不误报：开窗管体按整圆估算，叶片只比径向，被 `cad_modify_component` 改过的部件和多段内孔不同的机匣（只比轴向）不做径向比较。同样只在 Python 后端生效。

建模失败时，`GET /api/sessions/{id}/build/{task_id}` 在 `failure` 字段里给出失败摘要（`app/services/build_failure.py` 的 `describe_failure`）：失败的步骤序号、计划里的 `step_id`、工具名、已完成和被取消的步数、日志末尾，以及把节点上那条“几何检查未通过：A；B；C”按“；”拆开的逐项原文。同一部件有多个方向越界时，节点用“，”把几个方向连在同一项里；旧版节点用“；”连接，拆分时会把没有部件名的后半段合回前一项。拆不开时整段原文作为一项，不丢内容。页面完整显示这些逐项原文，不再截断；失败面板有“复制错误信息”按钮，复制内容带会话 ID 和建模任务 ID。这里只列出失败的检查项，通过的检查项节点没有返回，页面不显示。同样只在 Python 后端生效。

页面顶栏的“ID”按钮列出当前会话已经产生的会话 ID 和分析、规划、建模任务 ID，每项可单独复制，也可以全部复制；会话下拉里每个历史会话带 ID 的末 4 位，用来区分标题相同的会话。还没产生的任务不列出。任务 ID 只存在页面状态里，刷新页面或重新打开历史会话后不恢复，只剩会话 ID。失败摘要的 `job_id` 是节点上失败步骤的任务 ID（`fc-` 开头），排查节点日志用它，页面只在失败面板的“复制错误信息”里给出，不在 ID 列表里列。

规划完成后，页面的“规划已就绪”面板有“查看全部 N 步”折叠列表，逐步显示工具、参数摘要和模型写的 `note`（例如“估算值，非图纸尺寸”），建模前可以审阅。序号从 1 开始，与建模失败面板里的“第 N 步”一致。建模失败后，失败面板里有同一份列表，已完成的步骤打勾，失败的步骤标红，被取消的置灰。参数摘要只给审阅用，数值原样显示，不显示 `depends_on`。展开状态记在页面里，开始新的规划时重置。纯前端，不改后端。

发现布局问题后可以局部修复：`cad_move_component` 把一个或一组已建好的组件整体平移（相对位移）。修复方案里挪动不超过 2000 mm、且不离开轴线时可以自动执行，否则需要用户确认。同时移动一个组件和它依赖的组件（阵列和它的源）会被拒绝，避免位移两次。

需求里当前工具做不到的部分（透明显示、剖切、孔阵列、自由曲面、基本体的倒角圆角等）写进 Scene 的 `limitations`，主模型必须先让用户选方案再往下走。管体支持 `open_angle_deg`（0 到 300）开一个朝 -Y 的扇形窗口来露出内部。

朝向和弯曲外形有两个工具：

- 旋转：`cad_create_primitive` 的 `rotation`（度，绕固定的世界 X、Y、Z 轴，先 X 再 Y 后 Z，中心是 `position`）让圆柱、圆锥、管、长方体建成倾斜的；`cad_rotate_component` 把已建好的组件整体转一个角度，`pivot` 是旋转中心。圆柱默认指向 +Z：`{x: 90}` 指向 -Y，`{y: 90}` 指向 +X。镜像（x → -x）时 `rotation` 写成 `{x, y: -y, z: -z}`。
- 沿路径扫掠：`cad_create_sweep` 让椭圆或圆角矩形截面沿光滑样条推进，宽和厚从起点到终点线性渐变，用来做耳挂、拱形把手、弯管。路径画在 XZ 平面时 `thickness_direction` 取默认的 Y。路径自相交、弯得比截面还急、或与 `thickness_direction` 平行时会失败，错误里写明位置。

旋转之后的部件，布局预检不再比较它的范围（宁可漏报，不误报）。扫掠件的范围是路径点的包围盒外扩截面半宽，只用来判断“有没有接上”，不拿去比容器和尺寸。

## 批量执行

`cad_run_steps` 一次提交最多 60 个步骤，按顺序执行，每一步仍是独立的 FreeCAD 任务，进度仍由 `cad_job_status` 推导。提交前整批逐项校验，有一项不合格就整批不提交。某一步失败时，同一批里还在排队的步骤变成 `CANCELLED`（没有执行，步骤保持待做）。`cad_create_linear_pattern` 沿 Z 轴等间距重复一个组件，多段相同的机匣、多个相同的轮盘用它，一步完成。

## 按部件导出（GLB）

`cad_export` 的 `formats` 可以带 `GLB`：装配体的每个直接子组件是 GLB 里的一个节点，节点名就是组件名，节点的 `extras` 带实体数和体积。
装配体用 `compound` 时取它的子组件，用 `fuse` 时取参与融合的组件，阵列算一个部件，单个组件就是只有一个节点的 GLB。只展开一层。

- 几何和 STL 用同一组网格参数（线性偏差 0.5、角度偏差 0.3）。STL 是整体一个网格，首尾相接的部件（比如三段机匣）在接合面处各剖分出一组重合、方向相反的三角形，这些面片在实体内部，写 STL 前成对删掉（数量记在 `internal_facets_removed`），否则接合处的边被 4 个面共用，网格不是流形。所以 STL 的面片数等于 GLB 各部件面片数之和减去 `internal_facets_removed`。
- STL 读回后用 `Mesh.isSolid()` 判断是否闭合。不闭合时结果里带 `reimport_nonmanifold_edges`（被 3 个以上面共用的边数）、`reimport_open_edges`（只有一个面的边数）和 `reimport_bad_parts`（这些边所在的部件，能确定时才有）。右侧页在任务摘要和 STL 文件行显示这些数字。展示用的任务仍然算完成；要 3D 打印，不闭合的 STL 需要先修复。
- 顶点保持 FreeCAD 的原始坐标（毫米，Z 向上）。根节点负责转成 glTF 的约定（缩放 0.001、绕 X 轴转 -90°），所以任何 glTF 查看器打开都是米制、Y 向上、正立的。
- GLB 由 `runtime/freecad/geometry/glb.py` 自己写：FreeCAD 控制台模式里没有可用的 glTF 导出（`Mesh.export` 不认 `.glb`，`ImportGui` 需要界面）。只用标准库。
- 导出后读回核对：部件数和名字、每个部件的面片数、网格体积与实体体积的比值在 0.5 到 1.5 之间（粗网格实测 0.98 到 1.0；面片朝向写反会得到负数）。任何一项不符都算导出失败。
- 用 Khronos 的 gltf-validator 校验过真实的涡喷发动机导出（14 个部件，25,062 个面片，0 个错误、0 个警告）。

## STEP 导出与在其他 CAD 里继续画

STEP 是交给其他 CAD 软件（SolidWorks、Fusion、Onshape、CATIA 等）用的格式，导出时保留装配结构：

- compound 装配：根产品是文档名，每个直接子组件是一个以组件名命名的产品，产品之间有装配关系（`NEXT_ASSEMBLY_USAGE_OCCURRENCE`）。其他 CAD 里打开就是装配树，可以单独选、隐藏、替换某个部件。阵列算一个部件，和 GLB 的部件一致。
- fuse 装配和单个组件：只有一个产品。fuse 的目的是得到融合后的实体，拆开会得到未融合的零件。
- 几何不变：用真实涡扇（296 个实体）对照，拆成装配树前后实体数、体积、包围盒完全一致，文件大小 25.2 MB 对 25.1 MB。
- 导出后读回核对：产品名和装配关系数与导出时一致，不一致算导出失败。核对的是文件里的产品名，不是 FreeCAD 重新导入后的对象标签，因为 FreeCAD 导入时会给多实体的产品标签追加实体数（`CasingSegments` 变成 `CasingSegments003`）。

STEP 里没有参数、特征历史和颜色，其他 CAD 里是“不能自动重算的实体”：可以切除、拉伸、倒角、加新零件，但不能把“叶片数 24”改成 30 后自动更新。要改参数，在 FreeCAD 里改 `.FCStd`，再重新导出。

## 右侧结果页

Node 侧每次同步进度都会在 `<数据目录>/results/<job_id>/<job_id>.cad.json` 写一份清单（旧任务沿用 `<文档名>.cad.json`）（步骤进度、校验数字、导出文件、预览图、预览自评、组件），
内容没变就不重写。浏览器端把 `.cad.json` 注册成文档预览，在 Harness 右侧栏显示：

- 规划之前：分析一结束页面就出现（对话里调用一次 `cad_job_status` 即打开），不用等规划完。
  分析中和规划中显示等待和已用时（规划通常两三分钟）；分析完显示“确认尺寸”面板：组件关系图、按组件分组的尺寸清单（来源、置信度、状态）、模型的假设和未知项，需要做不到的要求时单独列出。
  面板里可以采用候选值、改数、批量采用（全部或只采用置信度不低于 0.8 的），校验规则和提交时的 `cad_confirm_dimensions` 一致（`tests/js/early-stage.test.js` 逐条对照）。
  **页面本身不改动任务**：宿主没有给插件开放“写文件”或“发消息”的接口，所以点“复制确认内容”，把生成的文字粘贴到对话里发送，助手再调用 `cad_confirm_dimensions` 写回。草稿只在页面里，关掉就没了。尺寸不多时仍可直接在对话里确认。
- 建模中：圆环进度和步骤列表，每 2.5 秒自己读一次清单，不用刷新。
- 导出之后：three.js 查看器（拖动旋转、滚轮缩放、四个标准视角、线框、轮廓线、自动旋转），下面是部件列表、校验、预览自评、导出文件（含重新导入结果）和步骤。
- 默认视角：沿 Z 细长的同轴模型（Z 向长度不小于外径的 1.5 倍，如发动机）转轴水平，Z 小端（进气端）在左、Z 大端在右，相机在 -Y 一侧、朝向开窗口的一面；风扇转子这类扁平模型仍是 Z 轴向上、斜上方看。`front`、`side`、`top` 按这个约定换算，“重置视角”和双击空白处回到默认视角。静态预览的 `iso`、`front`、`side`、`top` 用同一套约定，`cad_render_preview` 的结果里 `axial` 表示是否按同轴模型出图。约定写在 `client-src/views.js` 和 `runtime/freecad/geometry/views.py`，`tests/js/views.test.js` 核对两边数值一致。
- 有 GLB 时按部件显示：点击模型或列表选中部件（Shift 或 Cmd 加选），其余部件淡出；双击部件飞过去聚焦；Esc 取消选中；每个部件可单独隐藏；爆炸滑块把部件沿离中心的方向拉开，并按展开后的整体重新取景。
  对应同一个场景组件的部件归成一组（例如 5 个涡轮盘），组可以整组选中、隐藏，部件名用场景里的中文名。
- 没有 GLB（旧任务，或用户没要这个格式）、GLB 读不出来时，退回用 STL 整体展示，部件列表换成场景里的“组成部分”标签。
- 模型在导出之后又改过：校验、文件、预览标为“已过时”，旧的预览自评不再显示。浏览器不支持 WebGL 时只显示预览图。
- 打开方式：`cad_job_status` 第一次返回清单路径时自动打开（只对刚产生的调用，重新加载页面不会弹出），完成后对话里留一张“在右侧查看”的卡片。

浏览器端只会从主 Loader 的条目里被发现，嵌在 preset 里的条目扫描不到，所以 `cordis.patch.yml` 另有一行全局的 `clientOnly: true` 条目；它不注册任何工具。
清单的文件名在任务创建时就定下来（等于任务 ID），分析、确认、规划各阶段写同一个文件，右侧页不会因为换了文件而断开。
清单里的文件路径只允许 `<FreeCAD 数据目录>/models/` 下的 FCStd、STEP、STL、GLB、PNG。浏览器端经 Harness 自带的 `workspaceFiles.readBytes` 读文件，读 STL 和清单都走它，插件自己不开 HTTP 路由。

## 边界

- 没有任意代码执行：preset 里没有 bash、写文件工具，MCP 只有登记的结构化工具，CADPlan 里的工具名由 Schema 限定。
- 不是工程设计：模型用来验证"多模态到 CAD"的链路，不代表真实气动或强度设计。
