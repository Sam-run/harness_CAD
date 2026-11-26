# Phase 0 验证结论（2026-11-26，本机 macOS arm64）

脚本：`runtime/freecad/spike/p0_basic.py`、`runtime/freecad/spike/p0_blade.py`
运行：`/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd <脚本>`

## 环境
- FreeCAD 1.1.4（brew cask `freecad`），自带 Python 3.11.14，`freecadcmd` 在 `Contents/Resources/bin/`。
- 可导入：Part、Mesh、MeshPart、Spreadsheet、PartDesign、Sketcher、Import、Draft。
- 首次启动约 17 秒，之后约 1.4 秒。

## 参数化叶片风扇（验证通过）
- 叶片：`Part::FeaturePython`，用 `Part.makeLoft` 沿径向放 5 个翼型截面，扭转 25°，叶根向轮毂内延伸 5 mm。
- 阵列：`Draft.make_polar_array(base, number, angle, use_link=False)`，`NumberPolar` 用表达式绑定 `Params.blade_count`。
  `make_polar_array` 没有 `label` 参数，默认 `use_link=True`，融合前要关掉。
- 融合：`Part::MultiFuse([Hub, Shaft, Array])` -> 1 个有效实体，包围盒 X=Y=1800.0，约 11 秒。
- 改参数：Spreadsheet 的 `blade_count` 24 -> 20，重算后仍是 1 个有效实体，`NumberPolar=20`，约 8.5 秒。
- FCStd 重开后表达式保留，重算仍有效。STEP 重新导入 1 个有效实体、体积一致。STL 重新导入 6836 面片且封闭。

## 对设计的影响
- 叶片放样不需要 PartDesign：FeaturePython + Spreadsheet 表达式已经满足"改参数后可重算"。
- 工具必须异步：融合 24 片需要 8 到 11 秒。
- 每个 job 单独起 `freecadcmd` 是可行的，状态靠 FCStd 文件保存。
- 阵列用 Draft 对象，不是 PartDesign::PolarPattern。设计文档 10.3 里的 PolarPattern 留到后续。

## Kimi 实测（真实网关，配置来自 ~/.dsh/.env）
- 纯文本：风扇需求 -> Scene，19 秒，1 次通过。
- 图文：生成的带标注示意图（Ø1500、Ø420、12 片）-> Scene，18 秒，1 次通过。图片以 data URI 进入请求，
  Kimi 把图上标注的尺寸标为 `image_label`，没标注的（轮毂高度、弦长、扭转角）标为 `unknown`，没有编造数值。
- 请求不带 temperature 时网关正常响应；带不带 0.2 尚未测，所以默认不发送。

## 附件读取
`attachments.imageHostPath({ attachmentId })` 只依赖 ID 推出 `~/.dsh/attachments/v1/objects/<前两位>/<sha256>`，
`lib/images.js` 读出字节后自己核对 sha256 并从文件头识别格式。模型只需要传对话里 `Image ... (sha256:...)` 的 ID。

## 未验证
- 在 Harness 桌面应用里实际挂载 preset、让模型走完整流程（`desktop` profile 只能由 Electron 应用管理，命令行无法启动）。
- 切换会话模型对 Kimi 调用的影响：代码上不读取会话模型配置，但没有在 Harness 里实测。
