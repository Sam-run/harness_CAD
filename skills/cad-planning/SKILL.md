---
name: cad-planning
description: 在所有尺寸都已确认后，调用 cad_create_plan 把 Scene 转为 CADPlan，并按计划依次调用 FreeCAD 工具。Scene 的待确认尺寸清零后加载。
---

规划由 Kimi 在 `cad_create_plan` 内部完成。你不写计划，只负责：确认可以规划、调用工具、按计划执行。

## 规划

1. 确认 `cad_confirm_dimensions` 返回的 `pending` 为空。有待确认尺寸时 `cad_create_plan` 会拒绝，并列出缺哪些，回到 `mechanical-vision` 的"确认尺寸"。
2. 调用 `cad_create_plan`，参数是 `job_id`。规划要调用 Kimi，通常需要两三分钟，等它返回，不要中途重复调用。
3. 工具返回的文本里逐行列出了每一步的 `step_id`、`tool` 和 `arguments`，这就是要执行的步骤。向用户简要说明：几个步骤、建哪些组件、导出哪些格式。
4. 用户原话没有指定导出格式时，计划默认导出 FCStd、STEP、STL、GLB 四种。GLB 是按部件拆开的网格，右侧结果页用它按部件显示模型。说明时告诉用户这是默认值，用户要改就带 `replan: true` 重新调用 `cad_create_plan`。
5. 任务已有有效计划时，`cad_create_plan` 直接返回它，不再调用 Kimi，所以再调一次是安全的、很快的。如果返回里没有步骤列表（只有步数），不要凭印象建模，也不要带 `replan: true`：直接再调用一次 `cad_create_plan`（不带 `replan`），它会返回已保存的完整计划；仍然没有步骤列表就如实告诉用户。`replan: true` 只在用户要求换一种做法时使用。

## 执行

按 `plan.steps` 的顺序，把每一步的 `arguments` 原样传给对应的 FreeCAD MCP 工具，工具名加 `mcp__freecad__` 前缀：

| 计划里的 tool | 实际调用 |
|---|---|
| `cad_create_document` | `mcp__freecad__cad_create_document` |
| `cad_create_primitive` | `mcp__freecad__cad_create_primitive` |
| `cad_create_blade` | `mcp__freecad__cad_create_blade` |
| `cad_create_pattern` | `mcp__freecad__cad_create_pattern` |
| `cad_assemble` | `mcp__freecad__cad_assemble` |
| `cad_modify_component` | `mcp__freecad__cad_modify_component` |
| `cad_validate` | `mcp__freecad__cad_validate` |
| `cad_export` | `mcp__freecad__cad_export` |
| `cad_render_preview` | `mcp__freecad__cad_render_preview` |

规则：

- 每个工具返回 `job_id` 和状态。用 `mcp__freecad__cad_get_job` 查询，直到状态是 `COMPLETED` 或 `FAILED`，再做下一步。"已提交"不是"已完成"。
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

## 预览

计划里如果有 `cad_render_preview`，它是可选步骤，失败不影响任务。渲染完成后可以调用 `cad_review_preview`，让 Kimi 看图判断结构是否符合需求。它的结论只是视觉判断，把问题如实告诉用户，由用户决定是否修改。
- 导出时如果返回文件已存在，要用 `ask_user` 征得用户同意，用户同意后才能带 `overwrite: true` 重新调用。

## 单位和坐标系

所有长度单位是 mm，角度是度，旋转轴是 Z 轴，叶片绕 Z 轴阵列。
