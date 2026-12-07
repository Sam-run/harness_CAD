---
name: parametric-modeling
description: FreeCAD 参数化建模约定：全局参数表、组件独立建模再装配、改参数后重算。用户要求修改已建模型的参数（如部件的尺寸、阵列的数量），或需要了解模型的可编辑结构时加载。
---

## 模型的可编辑结构

每个 FCStd 文档里：

- `Params`（Spreadsheet）：全局参数，建文档时由 CADPlan 的 `parameters` 写入。参数名由计划决定，随机型而不同，例如风扇转子的 `fan_diameter`、`blade_count`，或发动机的 `casing_outer_diameter`。
- 各组件是独立的对象（名字取自计划，例如 `Hub`、`Casing`），先独立建模，再由 `cad_assemble` 装配为最终组件。
- 对象之间保留依赖，改参数后可以重新计算。

直接给对象赋 `Part.Shape` 只是几何结果，没有特征树，不算完整的参数化模型。本项目的工具会尽量保留参数和依赖，做不到时会在返回里写明。

## 修改参数

用户要改参数（例如"把某个阵列改成 20 份""把外径改成 400"）：

1. 确认要改的是哪个参数、新值多少。新值必须是用户明确给出的数，不要自己选。
2. 调用 `mcp__freecad__cad_modify_component`：`component_name` 为 `Params` 时改全局参数，否则改对应组件，`parameters` 的键是组件上的属性名，和创建时的参数名不一定相同（例如叶片的叶尖半径是 `TipRadius`，不是创建时的 `tip_radius`）。
3. 轮询 `cad_get_job` 到完成，读返回值区分“值已写入”和“几何已更新”：改 `Params` 时，`bindings` 列出每个参数驱动了哪些组件属性，`unbound` 非空说明该参数的值只写进了表格，没有组件引用它，几何没变（`geometry_changed` 为 false），`writable_properties` 列出该改哪个组件的哪个属性；改组件时 `readback` 是回读的实际值。属性名写错时错误里会列出可写的属性。不要把“修改成功”当成“模型已更新”。
4. 重新调用 `mcp__freecad__cad_validate`，用新的期望值核对（阵列的数量变了，期望的实体数和体积也会变）。
5. 需要新文件时再调用 `mcp__freecad__cad_export`。覆盖已有文件前要问用户。

## 注意

- 不要为了改一个参数而重建整个模型，优先用 `cad_modify_component`。
- 修改失败时保留原模型，告诉用户失败原因，不要假装改成功。
- 用户要求的修改超出现有工具能力时（例如换翼型、加倒角），如实说明，不要想办法执行任意代码。
