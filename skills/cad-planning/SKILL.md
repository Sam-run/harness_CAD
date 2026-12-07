---
name: cad-planning
description: 在所有尺寸都已确认后，调用 cad_create_plan 把 Scene 转为 CADPlan，并按计划依次调用 FreeCAD 工具。Scene 的待确认尺寸清零后加载。
---

规划由 Kimi 在 `cad_create_plan` 内部完成。你不写计划，只负责：确认可以规划、调用工具、按计划执行。

## 规划

1. 确认 `cad_confirm_dimensions` 返回的 `pending` 为空。有待确认尺寸时 `cad_create_plan` 会拒绝，并列出缺哪些，回到 `mechanical-vision` 的"确认尺寸"。
2. 调用 `cad_create_plan`，参数是 `job_id`。规划要调用 Kimi，通常需要两三分钟，等它返回，不要中途重复调用。这段时间右侧页显示“规划中”和已用时，告诉用户可以看那里。返回里的“代码已补充”是代码按 Scene 自动加的校验（总长、整机外径、部件必须在容器内）、预览步骤和 GLB，照常执行。
3. 工具返回的文本里逐行列出了每一步的 `step_id`、`tool` 和 `arguments`，这就是要执行的步骤。向用户简要说明：几个步骤、建哪些组件、导出哪些格式。重新规划时文本里还有“与上一份计划相比的变化”（装配部件的增减、实体数、外径、总长、包含检查的变化）：逐条告诉用户，由用户判断新计划是否仍满足需求，不要说“保留了原来的校验条件”，除非这一项没有出现在变化里。
4. 用户原话没有指定导出格式时，计划默认导出 FCStd、STEP、STL、GLB 四种；用户点名了格式，也会额外带上 GLB。GLB 是按部件拆开的网格，只给右侧结果页按部件显示模型用，不是交付物。用户要改格式就带 `replan: true` 重新调用 `cad_create_plan`。
5. 任务状态是 `MODELING`、`VALIDATING`、`REVIEWING`、`EXPORTING`、`COMPLETED`（已有有效计划）时，`cad_create_plan` 直接返回它，不再调用 Kimi，所以再调一次是安全的、很快的。状态是 `FAILED` 或 `REPAIRING` 时不是：再调会重新规划并清掉进度，失败要走 `cad_propose_repair`，不要用它。如果返回里没有步骤列表（只有步数），不要凭印象建模，也不要带 `replan: true`：直接再调用一次 `cad_create_plan`（不带 `replan`），它会返回已保存的完整计划；仍然没有步骤列表就如实告诉用户。`replan: true` 只在用户要求换一种做法时使用。

## 执行

按 `plan.steps` 的顺序，把每一步的 `arguments` 原样传给对应的 FreeCAD MCP 工具，工具名加 `mcp__freecad__` 前缀：

| 计划里的 tool | 实际调用 |
|---|---|
| `cad_create_document` | `mcp__freecad__cad_create_document` |
| `cad_create_primitive` | `mcp__freecad__cad_create_primitive` |
| `cad_create_sweep` | `mcp__freecad__cad_create_sweep` |
| `cad_create_blade` | `mcp__freecad__cad_create_blade` |
| `cad_create_pattern` | `mcp__freecad__cad_create_pattern` |
| `cad_create_linear_pattern` | `mcp__freecad__cad_create_linear_pattern` |
| `cad_assemble` | `mcp__freecad__cad_assemble` |
| `cad_modify_component` | `mcp__freecad__cad_modify_component` |
| `cad_move_component` | `mcp__freecad__cad_move_component` |
| `cad_rotate_component` | `mcp__freecad__cad_rotate_component` |
| `cad_validate` | `mcp__freecad__cad_validate` |
| `cad_export` | `mcp__freecad__cad_export`（要等预览自评放行，见下） |
| `cad_render_preview` | `mcp__freecad__cad_render_preview` |

### 批量提交

步骤多时不要一个一个提交再轮询，用 `mcp__freecad__cad_run_steps` 一次提交一批：参数是 `steps`，每项是 `{ "tool": 计划里的 tool, "arguments": 计划里的 arguments }`，一批最多 60 步，按顺序执行。

- **分批要在“建好之后、依赖结果之前”的位置**：先提交建模步骤（文档、各组件、装配、预览），用 `cad_job_status` 等到全部完成，再提交校验。校验通过、预览自评放行之后，再提交导出。不要把校验和导出放进同一批，否则校验没通过也会接着导出。
- 同一批里某一步失败时，后面还没开始的步骤会变成 `CANCELLED`，没有执行。`cad_job_status` 里这些步骤仍是 `PENDING`，修好失败的步骤后，重新提交失败的那一步和后面没做的。
- `cad_run_steps` 返回的 `job_id` 不用逐个查询，用 `cad_job_status` 看整体进度和下一步。
- 提交前整批会逐项校验，有一项参数不合格就整批都不提交，错误里会写是第几步。

规则：

- 单个提交的工具返回 `job_id` 和状态。用 `mcp__freecad__cad_get_job` 查询，直到状态是 `COMPLETED` 或 `FAILED`，再做下一步。"已提交"不是"已完成"。
- 不要改计划里的参数，不要加计划里没有的步骤，不要跳步。
- 某一步 `FAILED` 时停止执行，读 `error` 和日志，如实转告用户，再加载 `cad-validation` 处理。

## 以 cad_job_status 为准

任务的真实进度由 `cad_job_status` 给出：它直接读取 FreeCAD 的任务记录，把每个任务对应到计划步骤，不依赖你的记忆，你也不需要上报任何进度。

- 提交完一步、遇到失败、不确定做到哪里时，调用 `cad_job_status`，按它的 `next_step` 继续。`next_step.arguments` 就是下一步要传的参数。
- 步骤状态：`COMPLETED` 完成；`RUNNING`、`QUEUED` 还在执行，等它结束，不要重复提交；`FAILED` 失败；`STALE` 做完之后模型又被改动，结果作废，需要重做；`PENDING` 还没做。
- 你用了和计划不一致的参数（例如去掉校验期望），该任务不会算作计划步骤完成，会列在 `extra_jobs` 里。
- `warnings` 里的内容要如实告诉用户。
- `monitoring` 为 false 表示 Node 侧看不到 FreeCAD 的执行过程，其他字段里的进度不可信（可能显示“一步没做”，实际已经做完）。把 `monitor_problem` 如实告诉用户，不要据此重复提交步骤，期间用 `cad_get_job` 逐个核对。原因可能是 MCP 还没启动（调用任意 `mcp__freecad__` 工具后再查一次），也可能是 `freecadDataDir` 与 MCP 的数据目录不一致，后者需要用户修改配置。

## 恢复中断的任务

会话中断或上下文被压缩后：

1. 用户给了任务 ID 就直接用；没有就调用 `cad_list_jobs`，和用户确认是哪一个。
2. 调用 `cad_job_status`，按 `state`、`next_step` 和 `hint` 继续。不要重新分析图片，不要重新规划，除非状态是 `PLANNING` 之前。
3. 状态是 `REPAIRING` 时，先读 `last_repair`，按修复方案继续（见 `cad-validation`）。
4. 状态是 `REVIEWING` 时，按 `hint` 走预览自评闸门，不要导出。

## 预览自评闸门：导出之前先过它

校验通过后，任务不会直接导出，要先过预览自评：

1. 计划里的 `cad_render_preview` 在校验之前已经渲染好。校验通过后调用 `cad_review_preview`，让 Kimi 看图判断结构是否符合需求。
2. 结论是“符合”：任务放行，继续提交导出。
3. 结论是“不符合”或有 `major` 问题：任务停在 `REVIEWING`，**不能导出**。如实告诉用户问题，用 `ask_user` 让用户选：
   - 修改模型：按用户的要求改（不要自行改用户给定的尺寸），改完重新渲染、校验、检查。
   - 接受现状继续导出：用户明确同意后，调用 `cad_review_decision`，`decision` 为 `accepted`，`note` 写用户的原话。
4. 渲染或自评一直失败（不是模型的问题）：如实告诉用户，由用户决定是否跳过，同意后 `cad_review_decision`，`decision` 为 `skipped`。
5. 用户的决定只对当前这一次预览有效，模型改过或重新渲染后作废，要重新评。
6. 汇报时：用户接受了问题，要写明这些问题；跳过了预览检查，要写明没有做过视觉检查。

自评只是视觉判断，不替代几何校验的数字。
- 导出时如果返回文件已存在，要用 `ask_user` 征得用户同意，用户同意后才能带 `overwrite: true` 重新调用。

## 单位和坐标系

所有长度单位是 mm，角度是度，旋转轴是 Z 轴，圆周阵列（例如叶片）绕 Z 轴。
