---
name: mechanical-analysis
description: 检查 MechanicalScene 的零件拆解、轴线、连接、包含和装配关系是否合理，在规划之前和用户核对组件清单。Scene 生成之后、调用 cad_create_plan 之前加载。
---

Scene 生成后，先用这个 skill 检查结构是否说得通，再进入规划。你只检查和转述，不修改 Scene；要改尺寸走 `cad_confirm_dimensions`，要改结构就让用户补充需求后重新调用 `cad_analyze_image`。

## 检查清单

1. 组件是否覆盖需求：用户提到的每个零件在 `components` 里都有，没有凭空多出需求里没有的零件。
2. 关系是否完整：
   - 旋转机械的各零件应有 `coaxial`（同轴）关系，说明共用旋转轴。
   - 阵列零件（叶片、辐条等重复多份的零件）应有 `pattern_of`，说明它绕哪个零件阵列。
   - 装在别的零件里的，应有 `contains` 或 `connected`。`contains` 的 `from` 必须是容器（外壳、机匣等），`to` 是被包住的部件：校验靠它核对部件是否在容器里面，写反了会查错对象。
3. 尺寸是否自洽：
   - 外径大于内径；被包住的零件不能比容纳它的外壳大，轴向长度也不能超过外壳。
   - 有叶片时，叶片长度（外半径减轮毂或盘的半径）应是正数。
   - 数量是整数且合理。
   - 整机尺寸的命名：沿 Z 轴的总长应叫 `assembly.overall_length`，绕 Z 轴的整机最大外径应叫 `assembly.overall_diameter`，校验按名字找（外径还认 `max_outer_diameter`、`maximum_outer_diameter`、`max_casing_diameter`、`outer_diameter`，且来源不能是估算或未知）。名字对不上时这项校验不会生效，要让用户知道。
4. 假设和未知项：把 `assumptions` 和 `unknowns` 如实告诉用户。未知项会影响建模时，要先问用户。
5. 限制：`limitations` 有内容时，必须在规划之前让用户选方案（见 `mechanical-vision`）。

## 轴流风扇转子的结构

只在 `machine_type` 为 `axial_fan_rotor` 时适用。其他机型的组件由需求决定，没有固定结构，按上面的检查清单判断，不要要求它们也有轮毂、主轴、叶片。

- `Hub`（轮毂）：圆柱，沿 Z 轴。
- `Shaft`（主轴）：圆柱，与轮毂同轴，通常比轮毂长。
- `Blade`（叶片）：沿径向从轮毂外圆延伸到风扇外径，有扭转，按叶片数量绕 Z 轴均布。
- 最终装配成单一实体：轮毂、主轴、所有叶片融合，实体数应为 1。
- 确认尺寸时工具会检查：轮毂直径小于风扇直径，叶片扭转角不超过 ±90°。不满足时工具会拒绝，要让用户改。

## 输出

用两三句话告诉用户你检查的结论：结构是否完整，有哪些假设，还差什么。结构没问题就进入 `cad-planning`。不要罗列所有字段。
