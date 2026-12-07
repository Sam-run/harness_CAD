# 设计说明：pydantic-ai 的 Agent 是统一的模型调用框架。结构化输出是 JSON 对象，
# 由 app/contracts 的 check_* 在 output_validator 里校验，校验失败抛出 ModelRetry 让模型修正。
# 因此这里不使用 Pydantic 输出模型，契约文件仍是唯一的规则来源。
"""四类结构化子 Agent：看图分析、规划、修复、预览自评。对应 lib/analysis.js。

每类请求一个 Agent，输出是一个 JSON 对象：
* 回答先经 extract_json 取出 JSON（兼容代码块和前后多余文字，与 lib/analysis.js 一致）；
* 再由 app/contracts 的 check_* 做 JSON Schema 校验和语义校验，放在 @agent.output_validator 里；
* 校验失败时抛 ModelRetry，把具体错误回传给模型；最多 MAX_ATTEMPTS 次（首次 + 1 次修正）。

输出没有生成 Pydantic 模型：契约里有自定义关键字和语义规则，直接生成的模型无法完整表达；
lib/kimi.js 也不发送 response_format，这里保持一致。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic_ai import (
    Agent,
    AgentRetries,
    BinaryContent,
    ModelRetry,
    RunContext,
    TextOutput,
)

from app.config import Settings
from app.contracts import (
    CAD_TOOLS,
    ENVELOPE_AXES,
    check_estimates,
    check_plan,
    check_repair,
    check_review,
    check_scene,
)
from app.contracts.jsfmt import js_json
from app.llm.client import (
    MAX_ATTEMPTS,
    PLAN_MAX_TOKENS,
    PLAN_TIMEOUT_S,
    REVIEW_MAX_TOKENS,
    REVIEW_TIMEOUT_S,
    VISION_MAX_TOKENS,
    VISION_TIMEOUT_S,
    CallResult,
    call_agent,
)
from app.llm.errors import LLMError, OutputRejected
from app.llm.extract import extract_json
from app.observability import cls as cls_log

# 提示词仍在仓库根目录的 prompts/ 下，与 lib/analysis.js 相同
PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"

# 工具清单给规划模型看时不含这两个：一个只查询，一个是主模型提交步骤的方式（与 lib/analysis.js 一致）
_PLAN_EXCLUDED_TOOLS = frozenset({"cad_get_job", "cad_run_steps"})
# 修正说明最多列出的错误条数，超出的只写数量（与 lib/analysis.js 的 correction 一致）
_CORRECTION_LIST_LIMIT = 12
# 展示给用户的校验错误：最多几条、每条最多多少字符。页面空间有限，比给模型的修正说明短
_DETAIL_LIST_LIMIT = 5
_DETAIL_ITEM_LIMIT = 200
# 日志和错误信息进入提示词前的长度上限（字符数）
_ERROR_CLIP = 1000
_LOG_CLIP = 1500

# 模型输入允许的图片类型
_IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})


@dataclass(frozen=True)
class ImageInput:
    """一张附图。view 是预览图的视角名（iso、front、side、top），看图分析时可以为空。"""

    media_type: str
    data: bytes
    view: str = ""


@dataclass
class RunState:
    """一次调用内共享的依赖对象。校验器把提示（例如尺寸被降级）写在这里，调用结束后取出。"""

    warnings: list[str] = field(default_factory=list)
    # 进度回调：校验开始时传 "validating"，校验未通过、模型要重新生成时传 "retry"。
    # 回调不能抛异常，也不能阻塞，只用来更新页面上的阶段提示。
    progress: Callable[[str], None] | None = None
    # 当前是不是最后一次尝试（没有重试机会了）。校验器每轮开始时更新。
    # 只有“值得让模型再试一次”的软性要求（例如 unknown 太多）才看它：最后一次必须放行，不能让整个调用失败。
    last_attempt: bool = False
    # 最后一次尝试没有通过的校验错误。只在最后一次尝试时记录：如果最后一轮连 JSON 都没解析出来，
    # 校验器不会运行，这里保持为空，不会把上一轮已经过期的错误当成最终原因。
    final_errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class AgentResult:
    """结构化调用的结果。value 通过了全部校验；warnings 只来自最后一次通过的尝试。"""

    value: dict[str, Any]
    warnings: tuple[str, ...]
    attempts: int
    input_tokens: int
    output_tokens: int


def _load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")


def _js(value: Any) -> str:
    """JSON.stringify 的结果。值为 undefined 时返回 'undefined'。"""
    return js_json(value) or "undefined"


def _clip(text: Any, limit: int) -> str:
    """超过 limit 个字符时只保留末尾，前面加 …（对应 lib/analysis.js 的 clip）。"""
    s = "" if text is None else str(text)
    return s if len(s) <= limit else "…" + s[-limit:]


def _correction(errors: Sequence[str]) -> str:
    """把校验错误整理成给模型的修正说明（对应 lib/analysis.js 的 correction）。"""
    shown = "\n".join(f"- {e}" for e in errors[:_CORRECTION_LIST_LIMIT])
    hidden = len(errors) - _CORRECTION_LIST_LIMIT
    more = f"\n（另有 {hidden} 条未列出）" if hidden > 0 else ""
    return f"你上一次的输出没有通过校验：\n{shown}{more}\n请修正这些问题，重新只输出完整的 JSON 对象。"


def _error_lines(errors: Sequence[str]) -> str:
    """校验错误的展示文字：最多列 _DETAIL_LIST_LIMIT 条，每条最多 _DETAIL_ITEM_LIMIT 个字符。"""
    shown = [e if len(e) <= _DETAIL_ITEM_LIMIT else e[:_DETAIL_ITEM_LIMIT] + "…" for e in errors[:_DETAIL_LIST_LIMIT]]
    hidden = len(errors) - _DETAIL_LIST_LIMIT
    lines = [f"- {e}" for e in shown]
    if hidden > 0:
        lines.append(f"（另有 {hidden} 条未列出）")
    return "\n".join(lines)


def _tools_text() -> str:
    """规划提示词里的工具清单：名称、用途和参数 Schema。"""
    return "\n\n".join(
        f"### {name}\n{tool['description']}\n参数 Schema：{_js(tool['arguments'])}"
        for name, tool in CAD_TOOLS.items()
        if name not in _PLAN_EXCLUDED_TOOLS
    )


def _image_parts(images: Sequence[ImageInput]) -> list[BinaryContent]:
    """把附图转成模型的图片内容块。不支持的图片类型直接报错，不发给网关。"""
    parts = []
    for image in images:
        if image.media_type not in _IMAGE_MEDIA_TYPES:
            raise LLMError("图片类型只支持 PNG、JPEG、WebP")
        parts.append(BinaryContent(data=image.data, media_type=image.media_type))
    return parts


def _parse_output(text: str) -> dict[str, Any]:
    """TextOutput 的解析函数：取出 JSON 对象。取不出来就让模型重试。

    每一轮的原始输出在这里记录到 CLS，成功和失败都记。校验失败时，原始文本是定位问题的主要依据。
    """
    cls_log.emit("kimi_raw_output", stage="parse", raw=text)
    try:
        return extract_json(text)
    except ValueError as exc:
        raise ModelRetry(_correction([str(exc)])) from None


def _build_agent(
    check: Callable[[dict[str, Any], RunState], dict[str, Any]],
) -> Agent[RunState, dict[str, Any]]:
    """建一个只输出 JSON 对象的 Agent。check 在输出校验器里运行，返回的值成为最终输出。

    AgentRetries(output=MAX_ATTEMPTS - 1)：输出校验的修正次数，即首次 + 1 次修正，共 MAX_ATTEMPTS 次模型调用。
    tools=0：这些 Agent 没有工具。
    """
    agent: Agent[RunState, dict[str, Any]] = Agent(
        deps_type=RunState,
        output_type=TextOutput(_parse_output),
        retries=AgentRetries(tools=0, output=MAX_ATTEMPTS - 1),
    )

    @agent.output_validator
    def _validate(ctx: RunContext[RunState], value: dict[str, Any]) -> dict[str, Any]:
        state = ctx.deps
        state.last_attempt = ctx.retry >= ctx.max_retries
        if state.progress is not None:
            state.progress("validating")
        try:
            return check(value, state)
        except ModelRetry:
            if state.progress is not None:
                state.progress("retry")
            raise

    return agent


def _contract_check(
    check: Callable[..., dict[str, Any]],
    key: str,
    *,
    with_warnings: bool = False,
    soft_flag: str | None = None,
    **check_args: Any,
) -> Callable[[dict[str, Any], RunState], dict[str, Any]]:
    """把 app/contracts 的检查函数包成输出校验器。

    检查返回 errors 非空时抛 ModelRetry；否则返回检查给出的规范化值 result[key]。
    with_warnings 为 True 时，把检查给出的 warnings 写进 RunState。
    soft_flag 是检查函数里一个“软性要求”的开关参数名（True 表示放行）。前几次尝试传 False，要求模型改；
    最后一次尝试传 True 放行，这样软性要求不会让整个调用失败。
    """

    def run(value: dict[str, Any], state: RunState) -> dict[str, Any]:
        args = dict(check_args)
        if soft_flag is not None:
            args[soft_flag] = state.last_attempt
        result = check(value, **args)
        if result["errors"]:
            if state.last_attempt:
                state.final_errors = list(result["errors"])
            raise ModelRetry(_correction(result["errors"]))
        if with_warnings:
            state.warnings = list(result.get("warnings", []))
        return result[key]

    return run


async def _call(
    agent: Agent[RunState, dict[str, Any]],
    *,
    user: list[Any],
    instructions: str,
    max_tokens: int,
    timeout_s: float,
    settings: Settings | None,
    progress: Callable[[str], None] | None = None,
    show_errors: bool = False,
) -> AgentResult:
    """运行 Agent，并把结果整理成 AgentResult。progress 见 RunState.progress。

    show_errors 为 True 时，重试用尽的报错里附上最后一次的具体校验错误，方便用户和排查的人看到原因。
    默认不附：这些错误是给模型看的修正说明，不是所有调用方都适合直接展示。
    """
    state = RunState(progress=progress)
    try:
        result: CallResult = await call_agent(
            agent,
            user=user,
            instructions=instructions,
            deps=state,
            max_tokens=max_tokens,
            timeout_s=timeout_s,
            settings=settings,
        )
    except OutputRejected as exc:
        if show_errors and state.final_errors:
            raise OutputRejected(f"{exc}：\n{_error_lines(state.final_errors)}") from None
        raise
    return AgentResult(
        value=result.value,
        warnings=tuple(state.warnings),
        attempts=result.requests,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )


async def analyze_scene(
    *,
    request: str,
    images: Sequence[ImageInput] = (),
    settings: Settings | None = None,
    progress: Callable[[str], None] | None = None,
) -> AgentResult:
    """看图和文字需求，生成 MechanicalScene。对应 lib/analysis.js 的 analyzeScene。

    progress 可选，用于把校验和重试的进度告诉调用方（页面显示阶段用）。
    """
    summary = f"附带 {len(images)} 张图片。" if images else "没有图片，只依据文字。"
    user: list[Any] = [f"用户需求原文：\n{request}\n\n{summary}", *_image_parts(images)]
    agent = _build_agent(
        _contract_check(
            check_scene, "scene", with_warnings=True, soft_flag="allow_many_unknown", request=request
        )
    )
    return await _call(
        agent,
        user=user,
        instructions=_load_prompt("scene"),
        max_tokens=VISION_MAX_TOKENS,
        timeout_s=VISION_TIMEOUT_S,
        settings=settings,
        progress=progress,
    )


def _estimate_check(
    targets: list[dict[str, Any]],
    envelope: dict[str, float] | None,
) -> Callable[[dict[str, Any], RunState], dict[str, Any]]:
    """重估输出的校验器。覆盖率和包络约束是软性要求：最后一次尝试放行，缺的项保持原样。"""

    def run(value: dict[str, Any], state: RunState) -> dict[str, Any]:
        result = check_estimates(value, targets, envelope, lenient=state.last_attempt)
        if result["errors"]:
            raise ModelRetry(_correction(result["errors"]))
        return result["result"]

    return run


def _target_lines(targets: list[dict[str, Any]], scene: dict[str, Any]) -> str:
    """待估算尺寸的文字清单，附上原来的候选值和置信度，让模型知道哪些是它之前猜的。"""
    names = {c["id"]: c["name"] for c in scene.get("components", [])}
    lines = []
    for t in targets:
        dim = next(
            (d for d in scene["dimensions"] if d["component_id"] == t["component_id"] and d["name"] == t["name"]), {}
        )
        before = "之前没有给出" if dim.get("source") == "unknown" else f"之前的估算 {dim.get('value')}（置信度 {dim.get('confidence')}）"
        label = "整机" if t["component_id"] == "assembly" else names.get(t["component_id"], t["component_id"])
        lines.append(f"- {t['component_id']}.{t['name']}（{label}，单位 {t['unit']}）：{before}")
    return "\n".join(lines)


def _anchor_lines(scene: dict[str, Any], targets: list[dict[str, Any]]) -> str:
    """已确定的尺寸（用户给的或图上标注的），估算必须与它们一致。"""
    skip = {(t["component_id"], t["name"]) for t in targets}
    fixed = [
        f"- {d['component_id']}.{d['name']} = {d['value']} {d['unit']}（{d['source']}）"
        for d in scene["dimensions"]
        if d["source"] not in ("estimated", "unknown") and (d["component_id"], d["name"]) not in skip
    ]
    return "\n".join(fixed) if fixed else "（没有）"


async def reestimate_scene(
    *,
    scene: dict[str, Any],
    request: str,
    targets: list[dict[str, Any]],
    envelope: dict[str, float] | None = None,
    images: Sequence[ImageInput] = (),
    settings: Settings | None = None,
) -> AgentResult:
    """只对 targets 里的尺寸重新估算，其余尺寸原样保留。

    targets：[{component_id, name, unit}]，通常是 Scene 里仍待确认的尺寸，或用户点“推荐一个值”的单项。
    envelope：用户给的整体包络 {length, width, height}（mm，可只给其中几项）。给了就作为硬约束：
    部件放得进它，已确认的尺寸也不能被推翻。输出 {"estimates": [...], "notes": [...]}，由调用方合并回 Scene。
    """
    if not targets:
        raise LLMError("没有需要估算的尺寸")
    bounds = "\n".join(
        f"- {ENVELOPE_AXES[axis][0]}（沿 {ENVELOPE_AXES[axis][1]} 轴）：{value} mm" for axis, value in (envelope or {}).items()
    )
    text = "\n\n".join(
        [
            f"用户需求原文：\n{request}",
            f"设备类型：{scene.get('machine_type')}\n组件：\n"
            + "\n".join(f"- {c['id']}（{c['name']}，{c['geometry_type']}）" for c in scene.get("components", [])),
            f"用户给定的整体包络（硬约束，部件必须放得进去）：\n{bounds}" if bounds else "用户没有给整体包络，按图和常识估算。",
            f"已确定的尺寸（不要改，估算要与它们一致）：\n{_anchor_lines(scene, targets)}",
            f"需要你估算的尺寸（共 {len(targets)} 项）：\n{_target_lines(targets, scene)}",
            "每一项都要给出估算值。" + (f"附带 {len(images)} 张图片。" if images else "没有图片。"),
        ]
    )
    agent = _build_agent(_estimate_check(targets, envelope))
    return await _call(
        agent,
        user=[text, *_image_parts(images)],
        instructions=_load_prompt("estimate"),
        max_tokens=REVIEW_MAX_TOKENS,
        timeout_s=REVIEW_TIMEOUT_S,
        settings=settings,
    )


async def create_plan(
    *,
    scene: dict[str, Any],
    request: str,
    images: Sequence[ImageInput] = (),
    settings: Settings | None = None,
) -> AgentResult:
    """把已确认的 Scene 转成 CADPlan。对应 lib/analysis.js 的 createPlan。

    images 可选，是用户的原图（复盘 P3b）。只用来判断部件的相对位置和连接关系，不用来读尺寸。
    """
    system = _load_prompt("plan").replace("{{TOOLS}}", _tools_text())
    user = f"用户需求原文：\n{request}\n\nScene：\n{_js(scene)}"
    if images:
        user += (
            f"\n\n附带 {len(images)} 张用户的原图。图只用来判断部件的相对位置、朝向和连接关系，"
            "不要从图里读尺寸，尺寸以 Scene 为准。"
        )
    agent = _build_agent(_contract_check(check_plan, "plan"))
    return await _call(
        agent,
        user=[user, *_image_parts(images)],
        instructions=system,
        max_tokens=PLAN_MAX_TOKENS,
        timeout_s=PLAN_TIMEOUT_S,
        settings=settings,
    )


async def propose_repair(
    *,
    request: str,
    failed_step: dict[str, Any],
    document: str,
    error: str,
    log: str = "",
    previous_attempts: Sequence[dict[str, str]] = (),
    settings: Settings | None = None,
) -> AgentResult:
    """针对一次失败生成参数修复方案，只输出参数补丁，不生成代码。对应 lib/analysis.js 的 proposeRepair。

    failed_step：{step_id, tool, arguments}。previous_attempts：[{diagnosis, strategy}]，避免重复同一方案。
    """
    tool = failed_step.get("tool")
    previous = (
        "\n".join(f"{i + 1}. {a['diagnosis']}（{a['strategy']}）" for i, a in enumerate(previous_attempts))
        if previous_attempts
        else "（无）"
    )
    user = "\n\n".join(
        [
            f"用户需求原文：\n{request}",
            f"模型文档名：{document}",
            "失败的步骤：\n"
            + _js({"step_id": failed_step.get("step_id"), "tool": tool, "arguments": failed_step.get("arguments")}),
            f"该工具的参数 Schema：{_js(CAD_TOOLS.get(tool, {}).get('arguments', {}))}",
            f"错误信息：\n{_clip(error, _ERROR_CLIP)}",
            f"执行日志末尾：\n{_clip(log, _LOG_CLIP) or '（无）'}",
            f"之前的修复尝试：\n{previous}",
            f"cad_modify_component 的参数 Schema：{_js(CAD_TOOLS['cad_modify_component']['arguments'])}",
            f"cad_move_component 的参数 Schema：{_js(CAD_TOOLS['cad_move_component']['arguments'])}",
        ]
    )
    agent = _build_agent(_contract_check(check_repair, "repair", failed_step=failed_step, document=document))
    return await _call(
        agent,
        user=[user],
        instructions=_load_prompt("repair"),
        max_tokens=REVIEW_MAX_TOKENS,
        timeout_s=REVIEW_TIMEOUT_S,
        settings=settings,
        show_errors=True,
    )


async def review_preview(
    *,
    request: str,
    scene_summary: str,
    images: Sequence[ImageInput],
    references: Sequence[ImageInput] = (),
    settings: Settings | None = None,
) -> AgentResult:
    """看渲染出的预览图，判断模型是否符合需求。对应 lib/analysis.js 的 reviewPreview。

    references 是用户提供的原图（复盘 P5），排在预览图前面。有它时，除了看渲染图本身，
    还要对照原图的轮廓和部件布局；没有时只看渲染图。
    """
    if not images:
        raise LLMError("没有可供检查的预览图")
    labels = "、".join(image.view for image in images)
    text = (
        f"用户需求原文：\n{request}\n\nScene 摘要：\n{scene_summary}\n\n"
        f"下面依次是 {len(images)} 张预览图，视角：{labels}。"
    )
    if references:
        text = (
            f"用户需求原文：\n{request}\n\nScene 摘要：\n{scene_summary}\n\n"
            f"图片共 {len(references) + len(images)} 张。前 {len(references)} 张是用户提供的原图，"
            f"后 {len(images)} 张是模型的渲染预览，视角依次是：{labels}。"
        )
    agent = _build_agent(_contract_check(check_review, "review"))
    return await _call(
        agent,
        user=[text, *_image_parts(references), *_image_parts(images)],
        instructions=_load_prompt("review"),
        max_tokens=REVIEW_MAX_TOKENS,
        timeout_s=REVIEW_TIMEOUT_S,
        settings=settings,
    )


__all__ = [
    "AgentResult",
    "ImageInput",
    "analyze_scene",
    "create_plan",
    "propose_repair",
    "reestimate_scene",
    "review_preview",
]
