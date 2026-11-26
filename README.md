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

4. 在 Harness 里执行：“用 plugin_manager 的 install_bundle 装 `<克隆路径>`”（路径形式为 `link:<克隆路径>`）。

5. 重启 Harness，新建会话，选 preset **AI CAD 设计师**。修改 `~/.dsh/.env` 后同样需要重启。

## 验证安装

按从底层到上层的顺序排查：

```sh
# 1. FreeCAD 能运行。首次启动约 17 秒；被 macOS 拦截时先手动打开一次 FreeCAD.app
/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd runtime/freecad/spike/p0_basic.py

# 2. MCP 和建模链路，约 2 分钟
cd mcp/freecad-mcp && .venv/bin/python -m pytest ../../tests/py -q

# 3. Node 侧用例，不联网
npm test
```

`docs/phase0.md` 记录了尚未验证的一环：在 Harness 桌面应用里挂载 preset 并跑完整流程。前三步都通过但会话里工具不可用时，先查这一环。

## 开发

```sh
cd mcp/freecad-mcp && uv sync --python 3.12     # 建 MCP 环境
npm test                                          # Node 侧用例，不联网
cd mcp/freecad-mcp && .venv/bin/python -m pytest ../../tests/py -q   # Python 侧，需要已安装 FreeCAD，约 2 分钟
```

## 边界

- 没有任意代码执行：preset 里没有 bash、写文件工具，MCP 只有登记的结构化工具，CADPlan 里的工具名由 Schema 限定。
- 不是工程设计：模型用来验证"多模态到 CAD"的链路，不代表真实气动或强度设计。
