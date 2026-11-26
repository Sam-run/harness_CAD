# dsh-ai-cad

DeepSeek Harness 插件：把文字和机械图片转换为可编辑的参数化 FreeCAD 模型，输出 FCStd、STEP、STL。
设计文档见 `AI_CAD_Designer_开发设计文档_V1.0.md`，阶段验证结论见 `docs/phase0.md`。

## 结构

| 部分 | 位置 | 说明 |
|---|---|---|
| Preset 与 Kimi 工具 | `cordis.patch.yml`、`index.js`、`lib/` | Node，无依赖。`cad_analyze_image`、`cad_confirm_dimensions`、`cad_create_plan` |
| Kimi 配置 | `config/model.yaml`、`~/.dsh/.env` | 变量名 `llm_url`、`llm_model`、`llm_key`，只有 Node 侧读取 |
| 契约 | `contracts/` | MechanicalScene、CADPlan 的 JSON Schema，FreeCAD 工具参数契约 |
| Skills | `skills/` | 五个 CAD skill，按需加载 |
| FreeCAD MCP | `mcp/freecad-mcp/` | Python 3.12 venv，stdio，工具名 `mcp__freecad__cad_*` |
| FreeCAD 执行 | `runtime/freecad/` | 在 FreeCAD 自带 Python 里运行，每个任务一个 `freecadcmd` 进程 |

## 开发

```sh
cd mcp/freecad-mcp && uv sync --python 3.12     # 建 MCP 环境
npm test                                          # Node 侧 51 个用例，不联网
cd mcp/freecad-mcp && .venv/bin/python -m pytest ../../tests/py -q   # Python 侧，需要已安装 FreeCAD，约 2 分钟
```

FreeCAD 默认路径 `/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd`，可用环境变量 `AICAD_FREECADCMD` 覆盖。

## 安装到 Harness

`cordis.patch.yml` 里 MCP 的 `command` 和 `args` 写的是本机绝对路径，换位置时要改。
在 Harness 的 plugin_manager 里用 `install_bundle` 装本目录（`link:`），然后新建会话选 preset **AI CAD 设计师**。
修改 `~/.dsh/.env` 后需要重启 Harness。

## 边界

- 没有任意代码执行：preset 里没有 bash、写文件工具，MCP 只有登记的结构化工具，CADPlan 里的工具名由 Schema 限定。
- 不是工程设计：模型用来验证"多模态到 CAD"的链路，不代表真实气动或强度设计。
