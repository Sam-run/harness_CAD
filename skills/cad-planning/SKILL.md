---
name: cad-planning
description: 在所有尺寸都已确认后，调用 cad_create_plan 把 Scene 转为 CADPlan，并按计划依次调用 FreeCAD 工具。Scene 的待确认尺寸清零后加载。
---

规划由 Kimi 在 `cad_create_plan` 内部完成。你不写计划，只负责：确认可以规划、调用工具、按计划执行。

## 规划

1. 确认 `cad_confirm_dimensions` 返回的 `pending` 为空。有待确认尺寸时 `cad_create_plan` 会拒绝，并列出缺哪些，回到 `mechanical-vision` 的"确认尺寸"。
2. 调用 `cad_create_plan`，参数只有 `job_id`。
3. 工具返回的文本里逐行列出了每一步的 `step_id`、`tool` 和 `arguments`，这就是要执行的步骤。向用户简要说明：几个步骤、建哪些组件、导出哪些格式。
4. 用户原话没有指定导出格式时，计划默认导出 FCStd、STEP、STL 三种。说明时告诉用户这是默认值，用户要改就重新调用 `cad_create_plan`。
5. 如果返回里没有步骤列表（只有步数），不要凭印象建模，如实告诉用户并重新调用 `cad_create_plan`。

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
- 导出时如果返回文件已存在，要用 `ask_user` 征得用户同意，用户同意后才能带 `overwrite: true` 重新调用。

## 单位和坐标系

所有长度单位是 mm，角度是度，旋转轴是 Z 轴，叶片绕 Z 轴阵列。
