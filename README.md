# dsh-ai-cad

DeepSeek Harness 插件：把文字和图片转换为可编辑的参数化 FreeCAD 模型，输出 FCStd、STEP、STL，以及按部件拆开的 GLB 和预览图；户型这类扁平的建筑模型再多一份平面图 DXF。

建模由 AI CAD 专用的 Kimi 模型完成：它看图、写 FreeCAD Python 脚本、运行、按运行结果修改，直到出模型。
主模型只负责把用户的话和图片交给工具 `cad_build_model`，再转述结果。

**模型网关要自备**：插件不带任何模型和密钥，每个人在 `~/.dsh/.env` 里配置自己的 `llm_url` 和 `llm_key`；`llm_model` 可选，默认 `kimi-k3.1-pro-highspeed`（一键安装时会问）。

最快的装法是一行命令，见下文“一键安装”。

## 结构

| 部分 | 位置 | 说明 |
|---|---|---|
| Preset 与 Node 工具 | `cordis.patch.yml`、`index.js`、`lib/codegen/tools.js` | Node，无依赖。工具：`cad_build_model`（一轮建模）、`cad_job_status`、`cad_list_jobs` |
| 建模循环 | `lib/codegen/` | `loop.js` 与 Kimi 对话并调用 `run_freecad`；`prompt.js` 系统提示词；`changes.js` 与上一版比较；`store.js` 任务记录；`service.js` 一整轮的编排；`manifest.js` 结果页清单；`executor.js` 拉起 FreeCAD 执行器 |
| 右侧结果页 | `client-src/`、`client.js` | 浏览器端，见下文“右侧结果页”。`client.js` 是构建产物，已提交 |
| Kimi 配置 | `config/model.yaml`、`~/.dsh/.env` | 变量名 `llm_url`、`llm_model`、`llm_key`，只有 Node 侧读取 |
| FreeCAD 执行器 | `mcp/freecad-mcp/worker.py`、`mcp/freecad-mcp/freecad_mcp/` | Python，只用标准库。由 Node 在第一次建模时拉起，领取任务队列里的任务。目录名里的 `mcp` 是历史原因，**它不是 MCP 服务**，preset 也不挂 MCP |
| FreeCAD 执行 | `runtime/freecad/` | 在 FreeCAD 自带 Python 里运行，每个任务一个 `freecadcmd` 进程；`geometry/script_guard.py` 是脚本的静态检查 |
| MCP 服务 | `mcp/freecad-mcp/server.py` | 旧的逐步工具（`mcp__freecad__cad_*`）。preset 不再挂载它，保留给需要单独使用 FreeCAD 工具的场景 |

## 一轮建模怎么走

1. 用户提需求（可带图片），主模型调用 `cad_build_model`，传用户的原话和图片附件 ID；追问时带上一次返回的 `job_id`。只发了图片、没有文字时，主模型直接建模（`request` 填“根据图片建立三维模型”），不先反问要不要建模、有没有尺寸，也不先查已有任务；用户没给的尺寸由建模模型按常见大小估，主模型转述时说明哪些是估的，给出实际尺寸后可以让它按新尺寸修改。
2. 工具里把图片和需求交给 Kimi。Kimi 写 FreeCAD 脚本，调用 `run_freecad(code)`。
3. 脚本先过静态检查，再作为 `cad_run_script` 任务入队，由本机的 FreeCAD 执行器运行。运行结果（零件、体积、包围盒、连接检查、导出文件、预览图）返回给 Kimi。整体扁平的模型（户型、底板）多出一张俯视图 `preview_top.png`，Kimi 看俯视图加斜视图，不看正视图；这类模型还会检查零件是否互相穿插，列在返回的 `notices` 里。
4. 报错或检查不过时 Kimi 修改脚本再运行。每轮最多运行 12 次；被静态检查拒绝、一行都没运行的前 3 次不计次数。
5. 一轮里只保留最后一次成功的运行作为一个版本。每个版本相对上一版的变化（新增、删除、改名、变化的零件）由代码算出，不靠模型自述。
6. 工具返回检查结果、输出目录、导出文件和结果页清单路径。主模型只转述这些数字。

`cad_build_model` 要在里面做完一整轮，通常几分钟，**调用期间右侧结果页还打不开，也没有实时进度**，返回后页面才出现。
同一个任务建模结束前不能追问。Harness 重启时还在建模的任务会在下次加载插件时标为失败，已保存的版本不受影响。

## 安全边界

**模型写出的 FreeCAD 脚本以当前用户的权限在本机运行。** `runtime/freecad/geometry/script_guard.py` 的静态检查只拦截误用（只允许 `import math、FreeCAD、Part`，禁用 `open`、`eval`、`exec`、`getattr` 等名字，执行环境里不放 `open` 和 `__import__`），不是安全边界，不能当沙箱用：FreeCAD 和 Part 的对象本身能读写文件。
因此：只在你信任的机器上使用；不要把 `llm_url` 指向不可信的网关（网关返回什么脚本，本机就会运行什么）；FreeCAD 执行器的环境里没有 Kimi 密钥，但它能读你的用户文件。
preset 里没有 bash、写文件和编辑工具，主模型自己不能执行命令。

## 依赖

验证环境：macOS arm64。Intel Mac 未测试。

| 依赖 | 版本 | 用途 | 安装 |
|---|---|---|---|
| DeepSeek Harness | `>=0.2.2-rc.5 <0.3.0`（见 `package.json` 的 `engines.dsh`） | 宿主，提供插件和 preset 机制，也提供安装用的 `dsh` 命令。会话主模型要支持图片输入，见“会话里有两个模型” | 自行安装 |
| FreeCAD | 1.1.4（自带 Python 3.11），只在这个版本上验证过 | 建模、导出，每个任务起一个 `freecadcmd` 进程 | `brew install --cask freecad`，一键安装会代劳 |
| Python 3 | 3.9 及以上 | 运行 `worker.py`（只用标准库） | macOS 自带的 `python3` 即可 |
| 模型网关（自备） | OpenAI 兼容接口，模型需支持图片输入和工具调用 | 看图、写脚本 | 向网关提供方申请 `llm_url`、`llm_model`、`llm_key` |

Node 侧没有 npm 依赖，不需要 `npm install`。插件在 Harness 内运行，使用 Harness 自带的 Node。只有跑 `npm test` 才需要系统里的 Node，版本 20.3 及以上（`lib/kimi.js` 用了 `AbortSignal.any`）。

只有两种情况需要 `uv` 和 Python 3.12 的虚拟环境：跑 `tests/py`，或单独使用 MCP 服务（`mcp/freecad-mcp/server.py`，依赖 `mcp`、`pydantic`）。

## 一键安装

前提：已经安装并打开过一次 DeepSeek Harness，然后**完全退出它**（Cmd+Q）。`dsh plugin` 在 Harness 运行时不能改 profile。再在终端里运行：

```sh
curl -fsSL https://raw.githubusercontent.com/Sam-run/harness_CAD/main/install.sh | bash
```

脚本会在终端里询问模型网关配置，其中地址和密钥必填，模型名有默认值：

| 变量 | 说明 |
|---|---|
| `llm_url` | 模型网关地址（OpenAI 兼容），填到 `/v1` 这类前缀，代码会追加 `/chat/completions` |
| `llm_model` | 模型名，默认 `kimi-k3.1-pro-highspeed`，直接回车即可；网关上的叫法不同时填网关的名字。模型必须支持图片输入和工具调用 |
| `llm_key` | API Key，输入时不显示 |

填写的配置会写进 `~/.dsh/.env`（权限 600）。密钥不会出现在命令行参数、日志或插件目录里，也不会传给 FreeCAD 执行器。

装完后打开 DeepSeek Harness，新建会话，在 preset 里选 **AI CAD 设计师**。

### 会话里有两个模型，别混

| | 会话主模型 | 建模模型 |
|---|---|---|
| 是什么 | 聊天框里选的模型 | 你配置的 `llm_url`、`llm_model`、`llm_key` |
| 做什么 | 把你的话和图片交给 `cad_build_model`，再转述结果 | 在 `cad_build_model` 内部看图、写 FreeCAD 脚本、修改 |
| 在哪配 | Harness 的模型选择，profile 里的 `agent-default-model` | `~/.dsh/.env` |
| 要求 | **传图片时必须支持图片输入** | 支持图片输入和工具调用 |

两者互相独立：插件不能指定会话主模型（preset 没有模型字段），Harness 本体也不读 `llm_*` 这三个变量。

- **聊天框提示“当前模型不支持图片，请切换支持图片的模型”**：这是 Harness 在你发出消息时检查会话主模型的结果，请求到不了插件，所以也不会看到“缺少 Kimi 配置”。在聊天框里换一个支持图片的模型即可，和 `llm_*` 无关。Harness 出厂目录里，`deepseek-flash` 声明了图片输入，`deepseek-v4-pro` 没有；自己加的模型要在 profile 里写 `inputModalities`，没写的按纯文本处理。
- **发出建模请求后返回“缺少 Kimi 配置：…”**：说明会话主模型没问题，是 `llm_url`、`llm_key` 没配齐。补上后重启 Harness。

脚本依次做这些事，已经完成的步骤重跑不会重复破坏：

1. 检查 macOS、`python3`（3.9 及以上）和 `dsh` 命令。
2. 没有 FreeCAD 时询问是否用 `brew install --cask freecad` 安装。
3. 配置模型：询问网关地址、模型名和密钥。模型名直接回车用默认值；环境里已设置同名变量时直接采用，不再询问；`~/.dsh/.env` 里已有的值默认保留，同名变量被替换而不是追加，其他变量和注释不动。
4. 用 `dsh plugin --profile desktop add github:Sam-run/harness_CAD#main` 装进 profile。pnpm 只会取 `package.json` 的 `files` 里列出的文件（运行所需，约 1.2 MB，不含测试和源码目录）。
5. 运行 `scripts/check_env.py`，确认 FreeCAD 和执行器能起来。

传参数时用 `bash -s --`：

```sh
curl -fsSL https://raw.githubusercontent.com/Sam-run/harness_CAD/main/install.sh | bash -s -- --profile desktop --ref <完整的 40 位提交号>
```

| 选项 | 作用 |
|---|---|
| `--profile <名字>` | 装进哪个 profile，默认 `desktop` |
| `--ref <引用>` | 从 GitHub 装指定的分支、标签或提交，默认 `main`。想固定版本就用提交，不要跟着 `main` 走。提交要写完整的 40 位，pnpm 解析不了 7 位短号；仓库现在还没有发布标签 |
| `--package <文件>` | 装一个已经打好的 `.tgz` |
| `--link` | 用 `link:` 装，改源码立即生效，开发用。只能在克隆下来的仓库里运行 |
| `--yes` | 不提问：配置全部取自环境变量，缺的跳过并提示 |
| `--skip-freecad`、`--skip-config` | 不检查 FreeCAD、不写 `~/.dsh/.env` |

在克隆下来的仓库里运行 `bash install.sh` 时，装的是这个目录打成的包（放在 `~/.dsh/ai-cad/packages/`，profile 里记的是这个路径，不要删），不联网下载。

脚本的退出码：0 全部完成，1 有一步失败，2 参数错误。只在 macOS arm64 上验证过。

**安全提醒**：`curl | bash` 会直接运行下载到的脚本。想先看再装：先 `curl -fsSL <地址> -o install.sh`，读过之后再 `bash install.sh`。脚本只做上面五件事，源码就是仓库里的 `install.sh`。

**升级**：完全退出 Harness，把同一行命令再运行一遍。已有的 `~/.dsh/.env` 值默认保留，不会再问。

**卸载**：完全退出 Harness，运行 `dsh plugin --profile desktop remove dsh-ai-cad`。这只移除插件，`~/.dsh/.env`（含密钥）和 `~/.dsh/ai-cad/`（任务记录、模型文件）不动，不要了自己删。

**已知局限**：脚本在沙箱 profile 里完整验证过（交互和非交互配置、管道运行、升级、卸载、装完能在 `dsh --dump-config` 里看到 preset），还没有在真实的 `desktop` profile 上跑过。只在 macOS arm64 上验证。`desktop` profile 要先打开过一次 Harness 再完全退出才存在，否则 `dsh plugin` 会报错，脚本也会提示这一点。

“当前模型不支持图片”的成因（Harness 检查会话主模型的输入模态）是读 Harness 打包的代码确认的，没有在一台全新的机器上复现过：新机器的主模型具体落在哪个模型，取决于那台机器自己的 profile。

## 手动安装

一键安装做的事，也可以一步一步做：

1. 克隆：

   ```sh
   git clone https://github.com/Sam-run/harness_CAD.git
   ```

2. 配置 Kimi。在 `~/.dsh/.env`（没有就新建）写入：

   ```sh
   llm_url=<OpenAI 兼容网关地址，填到 /v1 这类前缀，代码会追加 /chat/completions>
   llm_model=<Kimi 模型名，可省略，默认 kimi-k3.1-pro-highspeed>
   llm_key=<API Key>
   ```

   | 变量 | 必填 | 说明 |
   |---|---|---|
   | `llm_url` | 是 | 网关地址 |
   | `llm_model` | 否 | 模型名，默认 `kimi-k3.1-pro-highspeed`；网关上的叫法不同时才需要设 |
   | `llm_key` | 是 | 密钥，只从环境变量读取，不要写进配置文件，也不会传给 FreeCAD 执行器 |
   | `ai_cad_thinking` | 否 | 设为 `enabled` 开启深度思考，默认关闭，开启后明显更慢 |
   | `AICAD_FREECADCMD` | 否 | `freecadcmd` 路径，默认 `/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd` |
   | `AICAD_PYTHON` | 否 | 运行 `worker.py` 的 Python。默认先找 `mcp/freecad-mcp/.venv`，没有就用系统的 `python3` |
   | `AICAD_DATA_DIR` | 否 | FreeCAD 任务队列和模型文件的目录，默认 `~/.dsh/ai-cad/freecad` |
   | `AICAD_JOB_TIMEOUT` | 否 | 单个 FreeCAD 任务的超时秒数，默认 600 |
   | `AICAD_SCRIPT_TIMEOUT` | 否 | 一次脚本运行的超时秒数，默认 300 |

   也可以在 `cordis.patch.yml` 里 `ai-cad` 插件的 `config` 下写 `kimiBaseUrl`、`kimiModel`、`dataDir`、`freecadDataDir`，它们优先于环境变量。`config/model.yaml` 只记录变量映射，代码不读取它。

   任务记录、结果页清单和模型文件默认都放在 `~/.dsh/ai-cad/` 下（`jobs/`、`results/`、`freecad/models/`），不在插件目录里，所以用 `link:` 还是复制安装、升级或重装插件，都不会丢已有的任务。要换位置就设 `dataDir` 和 `freecadDataDir`（绝对路径）。

3. 运行启动检查，确认 FreeCAD 和执行器能起来：

   ```sh
   python3 scripts/check_env.py
   ```

   检查三项：`freecadcmd` 能否运行；用临时数据目录真起一个 `worker.py` 并等它就绪；真实数据目录里有没有存活的执行器。前两项失败会给出原因，第三项在第一次建模前只是提示。

4. 完全退出 Harness（Cmd+Q），在终端里执行：

   ```sh
   dsh plugin --profile desktop add link:<克隆路径>
   ```

   `link:` 装的是这个目录本身，克隆目录要一直保留，改了源码重启 Harness 就生效。`desktop` profile 要先打开过一次 Harness 才存在。想装一份独立的拷贝，把 `link:<克隆路径>` 换成 `npm pack` 打出的 `.tgz` 文件路径。

5. 重启 Harness，新建会话，选 preset **AI CAD 设计师**。修改 `~/.dsh/.env` 后同样需要重启。建过一次模型后可以再检查一次：

   ```sh
   python3 scripts/check_env.py --running
   ```

   FreeCAD 没有常驻进程，每个建模任务才起一个 `freecadcmd`。执行器（`worker.py`）在第一次建模时由插件拉起，Harness 退出时一起结束；
   `--running` 通过它在数据目录里的登记判断进程是否存活。数据目录改过时，运行前设置同样的 `AICAD_DATA_DIR`。

   也可以手动常驻运行执行器：`AICAD_DATA_DIR=<目录> python3 mcp/freecad-mcp/worker.py`。插件发现数据目录里已有存活的执行器时直接复用，不重复启动。

## 验证安装

先跑启动检查，它能定位大多数环境问题：

```sh
python3 scripts/check_env.py            # 会话打开前
python3 scripts/check_env.py --running  # 建过一次模型后，要求执行器正在运行
```

再按从底层到上层的顺序排查：

```sh
# 1. FreeCAD 能运行。首次启动约 17 秒；被 macOS 拦截时先手动打开一次 FreeCAD.app
/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd runtime/freecad/spike/p0_basic.py

# 2. 执行器和 FreeCAD 链路，约 8 分钟（需要先建 .venv，见下文“开发”）
cd mcp/freecad-mcp && .venv/bin/python -m pytest ../../tests/py -q

# 3. Node 侧用例，不联网，不需要 FreeCAD
npm test
```

一键安装之后，想确认 FreeCAD 装了没有、执行器起没起来，直接运行装好的那份检查脚本：

```sh
python3 ~/.dsh/profiles/desktop/node_modules/dsh-ai-cad/scripts/check_env.py
```

| 检查项 | 回答的问题 | 没通过时 |
|---|---|---|
| FreeCAD | `freecadcmd` 存在且 `--version` 能跑出结果 | 报“失败”并给出路径和原因；不校验是不是 1.1.x，别的版本能不能用没有测过 |
| 执行器启动 | 用临时目录真的起一个 `worker.py`，等它就绪 | 报“失败”和原因，不碰真实的任务队列 |
| 执行器运行状态 | 真实数据目录里有没有存活的执行器 | 第一次建模前没有是正常的，只是“提示”；加 `--running` 才算失败 |

退出码：0 全部通过，1 有失败项，2 参数不认识。FreeCAD 没有常驻进程，所以“启动”指“能被拉起”。

还有一环没有自动化覆盖：在 Harness 桌面应用里挂载 preset，用真实的 Kimi 网关跑完整流程（`desktop` profile 只能由 Electron 应用管理，命令行无法启动）。前三步都通过但会话里工具不可用时，先查这一环。

## 开发

```sh
cd mcp/freecad-mcp && uv sync --python 3.12      # 只有跑 tests/py 或单独用 MCP 服务时需要
npm install                                       # 只有构建浏览器端要用：esbuild、three（devDependencies）
npm run build:client                              # 改了 client-src/ 之后重新生成 client.js，并提交它
npm test                                          # Node 侧用例，不联网，不需要 FreeCAD
cd mcp/freecad-mcp && .venv/bin/python -m pytest ../../tests/py -q   # Python 侧，需要已安装 FreeCAD，约 8 分钟
```

Node 侧测试里，Kimi 用脚本化的假 chat，执行器用测试里的一小段代码代替，不访问网络，也不启动 FreeCAD。

## 导出格式

每次成功运行都会导出四种格式（扁平的建筑模型再加一份 DXF）到 `<FreeCAD 数据目录>/models/<任务>-t<轮次>-<序号>/`，并各自读回核对。单个格式失败只记录，不影响其他格式和建模结果。

| 文件 | 内容 | 读回核对 |
|---|---|---|
| `model.FCStd` | FreeCAD 文档，每个零件一个 `Part::Feature`，带颜色和相机 | 查 zip 里的 `Document.xml`，每个零件都在 |
| `model.step` | 交给其他 CAD（SolidWorks、Fusion、Onshape、CATIA 等）用 | 重新读入，实体数等于各零件实体数之和，且几何有效 |
| `model.stl` | 所有零件合成一个网格，用于 3D 打印和浏览器里的整体展示 | 面片数大于 0，并用 `Mesh.isSolid()` 判断是否闭合，结果在清单的 `closed` 里 |
| `model.glb` | 每个零件一个节点，节点名就是零件名，浏览器里按零件选中、隐藏 | 部件数和名字、每个部件的面片数、网格体积与实体体积的比值在 0.5 到 1.5 之间；任何一项不符都算导出失败 |
| `model.dxf` | 平面图：每个零件在 1200 高度（楼面以上）的水平截面，压平到 z=0，一个零件一个图层，单位毫米。只在整体扁平（Z 向不超过长宽较大者的 1/4，或两个方向都不小于 3 米且高度不超过较短的一边）时导出 | 读回实体个数、图层集合和 `$INSUNITS` 都和写入时一致 |

- STL 不闭合时展示不受影响，仍算完成；要 3D 打印，不闭合的 STL 需要先修复。页面顶部会有提示。
- GLB 顶点保持 FreeCAD 的原始坐标（毫米，Z 向上）。根节点负责转成 glTF 的约定（缩放 0.001、绕 X 轴转 -90°），所以任何 glTF 查看器打开都是米制、Y 向上、正立的。
- GLB 由 `runtime/freecad/geometry/glb.py` 自己写：FreeCAD 控制台模式里没有可用的 glTF 导出。只用标准库。
- 三种网格（STL、GLB）用同一组网格参数，STEP 是精确几何。
- DXF 是二维线稿，没有高度：墙在门洞、窗洞处被切开，比 1200 矮的地板、家具取各自的中间高度画出轮廓，比 1200 高的吊柜同理。带腿的桌子这类中间镂空的零件，中间高度切出来是几条腿的截面，不是桌面轮廓。
- STEP、STL、GLB 里没有参数和特征历史，在其他 CAD 里是“不能自动重算的实体”：可以切除、拉伸、倒角、加新零件，但不能改参数后自动更新。要改参数，让建模模型在对话里修改，或打开 `.FCStd`。

## 右侧结果页

Node 侧每次进度变化都会在 `<数据目录>/results/<job_id>/<job_id>.cad.json` 写一份清单（`schema` 为 2），内容没变就不重写。
浏览器端把 `.cad.json` 注册成文档预览，在 Harness 右侧栏显示：

- 建模中：显示已用时和当前第几次运行，每 2.5 秒自己读一次清单。注意 `cad_build_model` 返回之前页面还打不开，这一状态主要出现在重新打开会话、或另一个会话查看同一任务时。
- 完成后：three.js 查看器（拖动旋转、滚轮缩放、四个标准视角、线框、轮廓线、自动旋转），下面是与上一版的变化、检查结果（实体块、总体积、包围盒、没和别的零件相接的零件）、导出文件、零件表、历史版本和本轮运行记录。
- 默认视角：沿 Z 细长的同轴模型（Z 向长度不小于外径的 1.5 倍，如发动机）转轴水平，Z 小端（进气端）在左、Z 大端在右，相机在 -Y 一侧、朝向开窗口的一面；其余模型 Z 轴向上、斜上方看。`front`、`side`、`top` 按这个约定换算，“重置视角”和双击空白处回到默认视角。约定写在 `client-src/views.js` 和 `runtime/freecad/geometry/views.py`，`tests/js/views.test.js` 核对两边数值一致。
- 有 GLB 时按部件显示：点击模型或列表选中部件（Shift 或 Cmd 加选），其余部件淡出；双击部件飞过去聚焦；Esc 取消选中；每个部件可单独隐藏；爆炸滑块把部件沿离中心的方向拉开，并按展开后的整体重新取景。
- GLB 读不出来时退回用 STL 整体展示；浏览器不支持 WebGL 时只显示预览图。STL 不闭合时顶部有提示（展示不受影响，3D 打印前需要修复）。
- 一轮失败但以前有可用版本时，页面仍显示上一个版本，顶部说明这一轮没有完成。
- 打开方式：`cad_build_model` 或 `cad_job_status` 返回的清单路径第一次出现时自动打开（只对刚产生的调用，重新加载页面不会弹出），完成后对话里留一张“在右侧查看”的卡片。

浏览器端只会从主 Loader 的条目里被发现，嵌在 preset 里的条目扫描不到，所以 `cordis.patch.yml` 另有一行全局的 `clientOnly: true` 条目；它不注册任何工具。
清单里的文件路径只允许 `<FreeCAD 数据目录>/models/<任务>-t<轮次>-<序号>/` 下的固定文件名（`model.FCStd`、`model.step`、`model.stl`、`model.glb`、`model.dxf`、`preview_*.png`），由代码按固定名拼出，不使用记录里存的名字。
浏览器端经 Harness 自带的 `workspaceFiles.readBytes` 读文件，插件自己不开 HTTP 路由。

## 边界

- 主模型没有任意代码执行能力：preset 里没有 bash、写文件工具。但建模模型写的脚本会在本机运行，见上文“安全边界”。
- 不替用户决定尺寸：图片只给视觉比例，用户给的尺寸以用户为准；没有给的，模型按这类产品的常见关系估，并在回复里说明是估的。
- 不是工程设计：模型用来验证"多模态到 CAD"的链路，不代表真实气动或强度设计。

## 许可证

MIT，见 `LICENSE`。浏览器端打包了 three.js（MIT），声明见 `THIRD_PARTY_NOTICES.md`。FreeCAD 不随插件分发，由用户自行安装，使用 LGPL-2.1-or-later。
