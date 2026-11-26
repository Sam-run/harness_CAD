# AI CAD Designer

## 基于 DeepSeek Harness Preset 的多模态 AI CAD Agent 开发设计文档

**版本：** V1.0\
**项目名称：** DSH AI CAD Designer\
**目标平台：** macOS Apple Silicon\
**核心技术：** DeepSeek Harness、Preset、Skills、Kimi
API、Python、MCP、FreeCAD\
**文档类型：** 技术架构与工程实施设计文档

------------------------------------------------------------------------

## 文档信息

  -----------------------------------------------------------------------
  项目                                说明
  ----------------------------------- -----------------------------------
  项目名称                            DSH AI CAD Designer

  文档版本                            V1.0

  文档类型                            技术架构与工程实施设计文档

  目标运行环境                        macOS Apple Silicon（M 系列）

  核心交付                            Harness Bundle / Preset、CAD Model
                                      Service、FreeCAD MCP、FreeCAD
                                      Runtime

  模型配置原则                        Kimi CAD 专用模型独立配置，不使用
                                      Harness 当前会话模型
  -----------------------------------------------------------------------

## 目录

1.  [项目概述](#1-项目概述)
2.  [总体技术架构](#2-总体技术架构)
3.  [双模型配置设计](#3-双模型配置设计)
4.  [AI CAD Preset 设计](#4-ai-cad-preset-设计)
5.  [Skills 设计](#5-skills-设计)
6.  [多模态输入设计](#6-多模态输入设计)
7.  [CAD 中间表达层](#7-cad-中间表达层)
8.  [CAD Model Service](#8-cad-model-service)
9.  [FreeCAD MCP Server](#9-freecad-mcp-server)
10. [FreeCAD Runtime](#10-freecad-runtime)
11. [任务执行与错误修复](#11-任务执行与错误修复)
12. [项目目录结构](#12-项目目录结构)
13. [安全与权限](#13-安全与权限)
14. [开发实施计划](#14-开发实施计划)
15. [第一版 MVP 验收标准](#15-第一版-mvp-验收标准)
16. [后续扩展方向](#16-后续扩展方向)
17. [最终技术选型汇总](#17-最终技术选型汇总)
18. [附录：关键架构约束](#附录-关键架构约束)

------------------------------------------------------------------------

# 1. 项目概述

## 1.1 项目背景

本项目基于 DeepSeek Harness 的 Preset
机制，构建具备多模态理解能力和自主机械建模能力的 AI CAD Agent。

用户可以通过自然语言、机械工程图、专利附图、实物照片等方式输入需求。Agent
使用专用多模态模型理解输入，识别机械组件、几何特征、尺寸信息及组件空间关系，将结果转换为结构化建模方案，再调用本地
FreeCAD 执行三维建模。

## 1.2 项目目标

-   支持自然语言与图片联合输入，包括机械工程图、专利附图、剖面图、爆炸图和实物照片。
-   使用独立配置的 Kimi API 完成图片理解、机械结构识别、CAD
    规划、代码生成和错误修复。
-   自动生成 MechanicalScene 和 CADPlan 等结构化中间数据。
-   通过 CAD MCP Tools 调用本地 FreeCAD，构建可编辑的参数化模型。
-   支持组件装配、参数修改、局部重建、几何质量检查和错误修复。
-   输出 FCStd、STEP、STL，并提供模型预览和执行报告。
-   后续扩展至专利机械结构三维重建。

## 1.3 核心设计原则

1.  Preset 负责 Agent 能力组合，不承载全部业务代码。
2.  Skills 负责专业知识、操作规范和工作流程。
3.  Kimi 是 AI CAD 专属业务模型，与 Harness Session Model 完全解耦。
4.  MCP 负责暴露标准化 CAD 操作能力。
5.  Python 负责确定性的参数化几何构造，FreeCAD 负责 CAD 文档和几何执行。
6.  关键操作均使用结构化输入、明确状态和可追踪结果。

------------------------------------------------------------------------

# 2. 总体技术架构

## 2.1 五层架构

  ----------------------------------------------------------------------------------------------------
  层次                    核心组件                职责
  ----------------------- ----------------------- ----------------------------------------------------
  Agent 运行层            DeepSeek Harness Preset 用户交互、角色指令、Skills 装载、工具调度、结果反馈

  模型服务层              CAD Model Service +     图片理解、机械分析、CAD 规划、Python 代码生成与修复
                          Kimi API                

  专业知识层              五个 CAD Skills         视觉理解、机械分析、建模规划、参数化建模、质量验证

  工具接口层              FreeCAD MCP Server      创建文档、几何操作、装配、验证、截图和导出

  本地执行层              Mac FreeCAD Runtime     FreeCAD Python API、OpenCascade、CAD
                                                  Bridge、文件输出
  ----------------------------------------------------------------------------------------------------

## 2.2 完整调用链路

1.  用户在 Harness 中输入自然语言并上传机械图片。
2.  AI CAD Preset 判断任务类型并按需加载 Skills。
3.  Harness 调用 CAD Model Service。
4.  CAD Model Service 使用独立配置的 Kimi API 分析文本和图片。
5.  Kimi 输出 MechanicalScene，再由规划环节生成 CADPlan。
6.  Harness 根据计划调用 FreeCAD MCP Tools。
7.  MCP Server 将任务传递给本地 CAD Bridge。
8.  FreeCAD 执行几何建模、特征计算和组件装配。
9.  执行几何检查并生成模型预览。
10. 必要时调用 Kimi 分析错误并生成修复方案。
11. 导出 FCStd、STEP、STL，并将结果返回 Harness。

## 2.3 架构关系图

``` text
用户：自然语言 + 图片
          |
          v
DeepSeek Harness / AI CAD Preset
          |
          +---- Skills（按需加载）
          |
          +---- CAD Model Service ---- 独立 Kimi API
          |          |                    |
          |          +-- Vision            +-- 图片理解
          |          +-- Analysis          +-- CAD 规划
          |          +-- Code Generation   +-- 代码生成/修复
          |
          +---- FreeCAD MCP Server
                       |
                       v
                 Local CAD Bridge
                       |
                       v
                 FreeCAD Runtime
                       |
                       v
             FCStd / STEP / STL / Preview
```

------------------------------------------------------------------------

# 3. 双模型配置设计

> **关键架构约束：AI CAD 必须使用独立 Kimi API Base URL、API Key 和
> Model ID，不得依赖 Harness 当前 Session Model。**

## 3.1 Harness Session Model

使用 Harness 当前 Session 选定的模型，负责：

-   与用户对话。
-   理解任务意图。
-   调用 Skills。
-   调度 CAD Model Service。
-   调用 FreeCAD MCP Tools。
-   汇总建模结果。

它不负责 AI CAD 专属代码生成服务的模型配置。

## 3.2 AI CAD Dedicated Model

使用独立配置的 Kimi 多模态模型，负责：

-   图片理解。
-   机械结构分析。
-   CAD 参数生成。
-   FreeCAD Python 代码生成。
-   建模错误分析和修复。

独立配置以下参数：

  配置项            说明
  ----------------- -----------------------------------------------
  Provider          Moonshot / Kimi
  Base URL          Kimi API 平台提供的实际地址
  API Key           独立 API 密钥，通过环境变量或系统安全凭据读取
  Model ID          Kimi API 平台实际提供的模型标识
  Protocol          OpenAI-compatible 或该模型官方支持的协议
  Timeout / Retry   请求超时与重试策略
  Generation        temperature、最大输出长度等生成参数

## 3.3 环境变量示例

``` dotenv
KIMI_BASE_URL=你的Kimi_API地址
KIMI_API_KEY=你的API_KEY
KIMI_MODEL_ID=实际可用的模型ID
KIMI_TIMEOUT=180
KIMI_MAX_RETRIES=3
```

模型配置文件：`config/model.yaml`

``` yaml
provider:
  name: moonshot
  protocol: openai-compatible
  base_url_env: KIMI_BASE_URL
  api_key_env: KIMI_API_KEY

model:
  id_env: KIMI_MODEL_ID

  capabilities:
    text: true
    image: true
    code_generation: true

  tasks:
    vision_analysis: true
    mechanical_analysis: true
    cad_planning: true
    python_generation: true
    code_repair: true

generation:
  timeout: 180
  max_retries: 3
  temperature: 0.2
```

API Key 必须通过环境变量或系统安全凭据读取，不得写入
Preset、Skill、System Prompt 或会话内容。

## 3.4 模型解耦验收

-   Harness 使用 DeepSeek，CAD Model Service 仍调用独立 Kimi。
-   Harness 使用 Claude，CAD Model Service 仍调用独立 Kimi。
-   修改 Kimi Model ID 不需要修改 Preset 工作流。
-   修改 Kimi API Key 不需要修改 MCP Server。
-   切换 Harness 会话模型不影响 CAD 业务模型配置。

------------------------------------------------------------------------

# 4. AI CAD Preset 设计

## 4.1 Preset 定义

  属性          定义
  ------------- ------------------------------------------------------------
  Preset 名称   AI CAD Designer
  描述          将自然语言、工程图和专利附图转换为可编辑参数化 3D CAD 模型
  Bundle        dsh-ai-cad
  Preset ID     ai-cad（示例，最终按 Harness Schema 确认）

## 4.2 Preset 职责

-   定义 CAD 专业角色和系统指令。
-   装载机械领域 Skills。
-   配置 CAD Model Service 调用入口。
-   配置 FreeCAD MCP 工具连接。
-   定义工具调用规范、审批和错误处理规则。

Preset 不直接负责 Kimi API 客户端实现、FreeCAD Python API
实现、几何算法和本地 CAD 文件管理。

## 4.3 System Prompt 建议

``` text
You are an AI CAD Designer.

Convert natural language, mechanical drawings,
patent illustrations and reference images into
editable 3D CAD models.

1. Understand both text and image inputs.
2. Identify components and spatial relationships.
3. Distinguish explicit dimensions from estimates.
4. Never treat visual proportions as engineering dimensions.
5. Prefer existing parametric CAD tools.
6. Build components independently before assembly.
7. Validate geometry after major operations.
8. Preserve editable FreeCAD document structures.
9. Export FCStd, STEP and STL when requested.
10. Report uncertain assumptions and limitations.

Use the dedicated CAD Model Service for image analysis,
CAD planning, Python generation and code repair.
Do not assume the Harness Session Model is the CAD model.
```

**实现注意：** Preset 的实际 Cordis YAML、插件
ID、配置字段和路径解析方式，必须以目标 Harness 版本的 Bundle 模板和
Config Schema 为准。

------------------------------------------------------------------------

# 5. Skills 设计

建议建立五个专业 Skill。

  -----------------------------------------------------------------------------------------------------------------
  Skill                   职责                                             主要输出
  ----------------------- ------------------------------------------------ ----------------------------------------
  mechanical-vision       理解工程图、专利附图、剖面图、爆炸图和实物照片   组件候选、标注尺寸、可见结构、不确定项

  mechanical-analysis     分析零件拆解、轴线、连接、包含和装配关系         组件关系图、依赖关系

  cad-planning            将机械结构转换为 CAD 操作步骤                    CADPlan、建模顺序、特征选择

  parametric-modeling     提供 FreeCAD API 和参数化特征建模知识            特征树方案、参数依赖

  cad-validation          检查几何有效性、尺寸、装配和导出结果             验证报告、修复建议
  -----------------------------------------------------------------------------------------------------------------

Skills 应采用按需加载：先暴露名称和描述，任务进入对应阶段时再加载完整
SKILL.md 和参考资料，避免每轮都注入全部机械知识。

------------------------------------------------------------------------

# 6. 多模态输入设计

## 6.1 支持的输入类型

  -----------------------------------------------------------------------------------------
  输入                    用途                               可靠性边界
  ----------------------- ---------------------------------- ------------------------------
  自然语言                建模意图、尺寸要求、约束           依赖用户描述完整性

  带尺寸工程图            提取标注尺寸和轮廓                 未标注结构仍需推断

  专利附图                识别技术特征、附图标记和组件关系   通常不能直接获得真实尺寸

  剖面图 / 爆炸图         理解内部结构和装配关系             需要多视图交叉验证

  实物照片                识别可见外观和结构                 无法仅凭单张照片确定内部尺寸
  -----------------------------------------------------------------------------------------

## 6.2 图片传递链路

1.  Harness 接收用户图片附件。
2.  通过 Harness 支持的附件传递机制，将图片二进制或受控附件引用传给 CAD
    Model Service。
3.  CAD Model Service 按 Kimi API 要求组织图文多模态请求。
4.  Kimi 返回结构化识别结果。
5.  服务记录图片来源、文件摘要和分析结果，供后续任务追踪。

> 不能假设 MCP Server 能直接访问 Harness 会话图片附件。必须先验证
> Harness 附件传递机制、图片格式、大小限制和多图输入行为。

## 6.3 尺寸来源标记

  标记          含义
  ------------- ------------------------------
  image_label   图片或工程图明确标注
  user_input    用户直接提供
  estimated     模型根据视觉比例或上下文估算
  unknown       当前无法确定

估算尺寸不得伪装成真实图纸尺寸。涉及工程精度的参数应要求用户确认或提供可靠来源。

------------------------------------------------------------------------

# 7. CAD 中间表达层

在视觉理解和 CAD 建模之间建立 MechanicalScene 与 CADPlan
两层结构，避免模型直接从图片跳到大量几何代码。

## 7.1 MechanicalScene

包括：

-   `machine_type`：机械设备类型。
-   `components`：组件清单、ID、名称、几何类型。
-   `dimensions`：尺寸值、单位、来源和置信度。
-   `relations`：同轴、连接、包含、相邻、旋转等关系。
-   `assumptions`：模型作出的假设。
-   `unknowns`：尚未确定的信息。

## 7.2 CADPlan

包括：

-   建模组件及其依赖关系。
-   建模顺序和选用的几何工具。
-   各工具的结构化参数。
-   特征树和参数依赖。
-   装配约束。
-   验证要求和导出格式。

两种数据结构均应使用 Pydantic Schema
校验，并保存为任务中间文件，支持会话中断后的恢复。

------------------------------------------------------------------------

# 8. CAD Model Service

独立 Python 服务负责调用 Kimi API，不承担 Harness Agent Loop，也不依赖
Harness Session Model。

## 8.1 模块划分

  模块          职责
  ------------- ------------------------------------------
  provider.py   读取独立 Kimi 配置，建立 API 客户端
  vision.py     图片与文本联合理解
  analysis.py   机械组件和空间关系分析
  planner.py    生成 CADPlan
  codegen.py    生成受控的 FreeCAD Python 代码或操作计划
  repair.py     根据错误日志和验证结果生成修复建议
  schemas.py    统一输入输出 Schema

## 8.2 内部 API

  接口                         用途
  ---------------------------- ---------------------------------
  POST /api/v1/analyze-image   分析图片和文字
  POST /api/v1/analyze-scene   生成 MechanicalScene
  POST /api/v1/create-plan     生成 CADPlan
  POST /api/v1/generate-code   生成 FreeCAD 建模代码或操作计划
  POST /api/v1/repair-code     分析错误并生成修复方案
  GET /api/v1/health           服务健康检查

API
输入输出必须结构化；模型生成代码不得未经检查直接执行。优先输出可调用的
CAD 操作计划，只有现有工具无法表达时才生成受限代码。

------------------------------------------------------------------------

# 9. FreeCAD MCP Server

MCP Server 使用独立 Python 环境。它负责将 Harness 的工具请求转换为
FreeCAD 可以执行的任务。

## 9.1 第一版工具清单

  Tool                   功能               优先级
  ---------------------- ------------------ --------
  cad_create_document    创建 CAD 文档      P0
  cad_create_primitive   创建基础几何体     P0
  cad_create_blade       创建叶片           P0
  cad_create_pattern     创建圆周阵列       P0
  cad_validate           几何质量检查       P0
  cad_export             导出模型           P0
  cad_get_job            获取异步任务状态   P0
  cad_create_loft        创建放样           P1
  cad_assemble           组件装配           P1
  cad_render_preview     生成模型截图       P1
  cad_modify_component   修改组件参数       P1

## 9.2 Tool 输入示例

``` json
{
  "component_name": "FanHub",
  "primitive_type": "cylinder",
  "parameters": {
    "radius": 250,
    "height": 120
  },
  "unit": "mm"
}
```

## 9.3 工具执行规则

-   所有工具使用明确的结构化输入 Schema。
-   尺寸单位统一为 mm，必要时明确坐标系。
-   工具返回 Job ID 和当前状态；异步任务必须可查询。
-   工具不得暴露任意 Python 执行接口。
-   任务执行必须保留日志和结果。
-   文件覆盖、删除等操作需要审批。
-   失败时返回明确错误，不得将任务提交成功误报为建模成功。

------------------------------------------------------------------------

# 10. FreeCAD Runtime

## 10.1 Mac 环境隔离

  运行环境              职责
  --------------------- -----------------------
  Node.js / Cordis      DeepSeek Harness
  Python venv A         CAD Model Service
  Python venv B         FreeCAD MCP Server
  FreeCAD 自带 Python   CAD Bridge 和几何执行

建议使用 macOS Apple Silicon 原生 FreeCAD，不在第一版使用 Docker 承载
GUI。FreeCAD Python API 与 Agent Python 环境保持隔离。

## 10.2 CAD Bridge

1.  MCP Server 创建 JSON 任务。
2.  任务通过原子写入放入本地队列。
3.  FreeCAD Macro 使用 Qt 定时器检查任务。
4.  涉及文档和 GUI 的操作在 FreeCAD 主线程执行。
5.  任务完成后写入结构化结果。
6.  MCP Server 查询结果并返回 Harness。

## 10.3 参数化建模要求

-   优先使用 Sketcher、PartDesign
    Body、Pad、Revolution、AdditiveLoft、PolarPattern 等特征。
-   保留参数和特征依赖，支持修改后重新计算。
-   复杂叶片可使用独立参数化几何生成器，再纳入装配。
-   Part.Shape
    直接赋值可用于早期几何验证，但不能等同于完整参数化特征树。
-   输出 FCStd 时检查特征树、对象引用和文档可重算性。

------------------------------------------------------------------------

# 11. 任务执行与错误修复

## 11.1 任务状态

``` text
CREATED
  -> ANALYZING
  -> PLANNING
  -> MODELING
  -> VALIDATING
  -> EXPORTING
  -> COMPLETED

失败路径：
VALIDATING / MODELING
  -> FAILED
  -> REPAIRING
  -> MODELING
```

## 11.2 任务记录

-   Job ID、Harness Session ID。
-   用户输入和图片引用。
-   MechanicalScene、CADPlan。
-   当前执行步骤和任务状态。
-   工具调用参数及执行日志。
-   模型文件路径、验证结果和错误信息。
-   重试次数、修复方案及最终结果。

## 11.3 修复策略

1.  优先调整参数。
2.  其次调整建模顺序。
3.  再调整几何算法。
4.  必要时调用 Kimi 生成局部修复方案或代码。
5.  重新执行几何和拓扑检查。
6.  失败达到上限后停止自动重试并向用户报告。

不要每次失败都重新生成整个模型，应支持组件级重建和任务恢复。

------------------------------------------------------------------------

# 12. 项目目录结构

``` text
dsh-ai-cad/
├── package.json
├── pnpm-lock.yaml
├── cordis.patch.yml
├── preset/
│   └── ai-cad.patch.yml
├── config/
│   ├── model.yaml
│   └── model.example.yaml
├── skills/
│   ├── mechanical-vision/
│   ├── mechanical-analysis/
│   ├── cad-planning/
│   ├── parametric-modeling/
│   └── cad-validation/
├── services/
│   └── cad-model-service/
│       ├── provider.py
│       ├── config.py
│       ├── vision.py
│       ├── analysis.py
│       ├── planner.py
│       ├── codegen.py
│       ├── repair.py
│       └── schemas.py
├── mcp/
│   └── freecad-mcp/
│       ├── pyproject.toml
│       ├── server.py
│       ├── schemas.py
│       └── tools/
├── runtime/
│   └── freecad/
│       ├── CADBridge.FCMacro
│       ├── geometry/
│       └── templates/
├── data/
│   ├── jobs/
│   ├── scenes/
│   └── plans/
├── artifacts/
│   ├── models/
│   ├── previews/
│   └── logs/
└── tests/
    ├── test_model_provider.py
    ├── test_vision.py
    ├── test_schemas.py
    ├── test_geometry.py
    ├── test_mcp.py
    └── test_workflow.py
```

------------------------------------------------------------------------

# 13. 安全与权限

1.  Kimi API Key 使用独立安全凭据，不写入 Skill、Preset Prompt
    或会话消息。
2.  不允许模型生成的任意 Python 代码未经审核执行。
3.  优先使用受限 CAD Tools 和结构化参数。
4.  文件操作限制在指定项目目录。
5.  文件覆盖和删除操作需要用户确认。
6.  本地 MCP 仅允许受控本地连接，不暴露到公网。
7.  限制任务执行时间、文件大小和资源使用。
8.  记录模型调用、工具调用和文件导出操作。
9.  导出后检查文件存在性、可读性和必要的重新导入结果。

------------------------------------------------------------------------

# 14. 开发实施计划

  -------------------------------------------------------------------------------------------------------------------
  阶段                    主要任务                                             验收目标
  ----------------------- ---------------------------------------------------- --------------------------------------
  Phase 1：Preset         Bundle、Preset、Kimi 独立 Provider、图片输入、五个   切换 Harness 会话模型不影响
  与模型配置              Skills                                               Kimi；图片可生成 MechanicalScene

  Phase 2：FreeCAD MCP    MCP Server、CAD Bridge、基础几何工具、任务状态和导出 Harness 能驱动本地 FreeCAD
                                                                               创建和导出模型

  Phase 3：参数化建模     特征树、叶片、阵列、放样、装配和局部修改             修改参数后可重算，模型保持可编辑

  Phase 4：自主建模       截图反馈、几何检查、Kimi 修复、任务恢复              完成建模、验证、修复和导出的闭环

  Phase 5：专利三维重建   文本与附图融合、附图标记识别、多视图融合和结构推断   生成结构可解释、可编辑的专利机械模型
  -------------------------------------------------------------------------------------------------------------------

------------------------------------------------------------------------

# 15. 第一版 MVP 验收标准

采用轴流风扇转子作为验证对象，不直接以完整涡扇发动机作为第一版验收目标。

## 15.1 示例输入

``` text
根据图片创建一个轴流风扇转子：
- 风扇直径：1800 mm
- 轮毂直径：500 mm
- 叶片数量：24
- 叶片扭转角：25°
- 输出 FCStd、STEP、STL
- 保留可编辑的参数化结构
```

## 15.2 验收指标

  ----------------------------------------------------------------------------
  项目                                验收要求
  ----------------------------------- ----------------------------------------
  模型隔离                            Kimi 与 Harness Session Model 独立；切换
                                      Session Model 不影响 Kimi 调用

  图片输入                            图片内容实际传递给
                                      Kimi，而非仅传递本地路径字符串

  结构识别                            能生成结构化组件清单和关系

  参数校验                            非法尺寸和不合理参数被拒绝或要求确认

  几何建模                            生成轮毂、主轴和 24 个叶片

  参数化                              修改叶片数量后可重新计算模型

  几何检查                            检查 Shape
                                      有效性、实体数量、体积和边界框

  FCStd                               文件可打开，特征和对象结构符合设计要求

  STEP                                可导出并重新导入

  STL                                 可导出并读取网格

  错误恢复                            失败时返回明确错误、任务状态和日志
  ----------------------------------------------------------------------------

MVP 用于验证多模态到 CAD
的技术链路，不代表真实航空发动机的工程设计或气动性能验证。

------------------------------------------------------------------------

# 16. 后续扩展方向

-   涡扇发动机：风扇、压气机、燃烧室、涡轮、机匣和轴系。
-   齿轮传动：齿轮、齿条、轴、轴承和传动装配。
-   机械臂：连杆、关节、运动关系和装配约束。
-   工业设备：泵、阀门、壳体和内部组件。
-   专利重建：文本、附图、附图标记和技术特征联合分析。
-   多 CAD 内核：保持 MCP 接口稳定，后续接入其他 CAD Provider。

------------------------------------------------------------------------

# 17. 最终技术选型汇总

  技术                     职责                          定位
  ------------------------ ----------------------------- --------------
  DeepSeek Harness         Agent 运行环境                核心
  AI CAD Designer Preset   专业 Agent 能力组合           核心
  Kimi K3.1 Pro API        独立多模态业务模型            核心
  Python / Pydantic        模型服务、Schema 和参数校验   核心
  Skills                   机械领域知识和工作流程        核心
  MCP                      CAD 工具调用协议              核心
  FreeCAD                  三维建模执行引擎              核心
  OpenCascade              几何内核                      核心依赖
  macOS ARM64              本地运行环境                  目标平台
  Pydantic AI              独立 Agent 编排框架           第一版不需要

------------------------------------------------------------------------

# 附录：关键架构约束

1.  Kimi API 必须独立配置 Base URL、API Key 和 Model ID；不得复用
    Harness Session Model。
2.  Harness 负责 Agent 运行和工具调度，不再额外引入一套 Pydantic AI
    Agent Loop。
3.  图片必须通过受支持的附件传递机制进入 Kimi 多模态请求。
4.  MechanicalScene 是视觉理解与 CAD 规划之间的标准中间层。
5.  CADPlan 是 CAD 规划与 MCP 工具执行之间的标准中间层。
6.  FreeCAD 的 GUI 和文档操作必须遵循线程安全要求。
7.  优先参数化特征树，不将直接赋值 Shape 误认为完整参数化建模。
8.  模型生成的代码必须经过校验和受控执行。
9.  MCP 异步任务必须提供 Job ID、状态查询和最终结果。
10. 所有输出文件必须经过存在性、可读性和必要的重新导入验证。

## 参考资料与实施前核验

以下为实施时应核对的官方入口。实际插件 ID、Bundle Schema、Preset
配置字段、MCP SDK 版本、Kimi 模型 ID 和 API
协议，应以项目锁定版本及对应官方文档为准。

-   DeepSeek Harness：<https://github.com/deepseek-ai/deepseek-harness>
-   FreeCAD 下载：<https://www.freecad.org/downloads.php>
-   FreeCAD Python
    Scripting：<https://wiki.freecad.org/Python_scripting_tutorial>
-   Pydantic：<https://docs.pydantic.dev/>
-   Model Context Protocol：<https://modelcontextprotocol.io/>
-   Kimi API 文档：<https://www.kimi.ai/help/kimi-api/api-overview>
