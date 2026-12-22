"""run_freecad 工具。

工具本身只做编排：执行代码、落版本、算变化清单、整理给模型的返回。具体的执行和存储通过 Backend 注入，
所以 agent 层测试不需要节点、数据库和 COS。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic_ai import RunContext
from pydantic_ai.messages import BinaryContent, ToolReturn

from app.agent import events
from app.agent.changes import compute_changes, describe
from app.agent.history import PREVIEW_MARK
from app.agent.prompt import MAX_RUNS_PER_TURN

# 被静态检查拒绝（代码一行都没运行）的调用，本轮前几次不占运行次数。超过这个数之后照常计数，模型反复写同样的违规代码时不会无限免费重试
MAX_FREE_REJECTIONS = 3
REJECTED_NOTE = "这次代码被静态检查拒绝，一行都没有运行，不计入运行次数。按 error 里列出的问题和可用名字改好后再提交。"
REJECTED_COUNTED_NOTE = f"这次代码被静态检查拒绝，没有运行。本轮已有 {MAX_FREE_REJECTIONS} 次这样的拒绝不计次数，这次起照常计入运行次数，请对照 error 里的可用名字一次改对。"

# 返回给模型的预览视角顺序
VIEW_ORDER = ("front", "iso")
VIEW_LABELS = {"front": "正视图（front）", "iso": "斜视图（iso）", "top": "俯视图（top）"}
# 扁平模型（户型、底板）：节点多出一张俯视图 top。这时正视图只是一条细带，换成 top 加 iso
FLAT_VIEW_ORDER = ("top", "iso")


def views_for_model(previews: dict[str, Any]) -> tuple[str, ...]:
    """给模型看哪几张预览。节点判断模型扁平时才会产出 top，所以有 top 就按扁平模型处理，没有就保持原来的正视加斜视。"""
    return FLAT_VIEW_ORDER if "top" in previews else VIEW_ORDER


class ModelCodeFailed(Exception):
    """节点任务本身失败（不是模型代码的错）。message 可以直接展示给用户，会结束这一轮。"""


@dataclass
class RunOutcome:
    """Backend.run 的结果。"""

    result: dict[str, Any]  # script_runner 的结果字典，ok 为 False 时含 error
    previews: dict[str, bytes] = field(default_factory=dict)


@dataclass
class SavedVersion:
    version: int
    files: dict[str, str]
    previews: dict[str, str]


class Backend(Protocol):
    async def run(self, code: str, run_index: int) -> RunOutcome:
        """在节点上执行代码并读回预览图。节点任务失败抛 ModelCodeFailed。"""

    async def save_version(self, code: str, outcome: RunOutcome, changes: dict[str, Any], replace: int | None = None) -> SavedVersion:
        """把成功的运行落成一个版本（入库、上传产物）。replace 不为空时覆盖这个版本号，不新建。"""


@dataclass
class TurnDeps:
    """一轮对话里工具能用到的东西。"""

    backend: Backend
    emit: Any  # 同步回调 (event dict) -> None
    previous_parts: dict[str, Any] | None = None  # 当前版本的零件，用来算第一次运行的变化清单
    max_runs: int = MAX_RUNS_PER_TURN
    runs: int = 0  # 计入次数的运行。静态拒绝在上限内不计入
    attempts: int = 0  # 调用后端的总次数，含不计入的静态拒绝。节点目录名用它，免得不计次的几次和后面的运行写进同一个目录
    free_rejections: int = 0
    versions: list[int] = field(default_factory=list)
    last_parts: dict[str, Any] | None = None


def _summ_part(p: dict[str, Any]) -> dict[str, Any]:
    out = {"size": p["size"], "min": p["min"], "max": p["max"], "volume_mm3": p["volume_mm3"]}
    if p.get("solids", 1) > 1:
        out["solids"] = p["solids"]
        if p.get("solid_gaps"):
            out["solid_gaps"] = p["solid_gaps"]  # 各小块到最大一块的距离和位置，节点算的
    aligned, oriented = sorted(p["size"], reverse=True), p.get("oriented_size")
    if oriented and any(abs(a - o) / o > 0.02 for a, o in zip(aligned, oriented, strict=False) if o > 0):
        out["oriented_size"] = oriented
    return out


def _error_payload(error: dict[str, Any] | None, stdout: str) -> dict[str, Any]:
    return {"ok": False, "error": error, "stdout": stdout}


def with_runs_left(payload: dict[str, Any], deps: TurnDeps) -> dict[str, Any]:
    """在返回给模型的结果里写上本轮还剩几次运行。快用完时附一句提醒，免得模型在最后一次做大改、改坏了又没机会修。"""
    left = max(deps.max_runs - deps.runs, 0)
    payload["runs_left"] = left
    if left == 0:
        payload["runs_hint"] = "本轮运行次数已用完，不能再运行。请直接结束，说明做到了哪些、还有哪些没改到。"
    elif left == 1:
        payload["runs_hint"] = "本轮只剩最后 1 次运行。只做有把握的小改动；已有版本可用时也可以直接结束。"
    return payload


def _refusal(deps: TurnDeps) -> str:
    """次数用完后再调用时的回复。写明本轮有没有保存版本，免得模型误说“无法生成可下载的模型”。"""
    if deps.versions:
        saved = f"本轮最后一次成功运行的结果已保存为 v{deps.versions[-1]}，用户可以直接下载。"
    else:
        saved = "本轮没有成功的运行，没有生成新版本。"
    return f"这一轮已经运行了 {deps.max_runs} 次，不能再运行。{saved}请直接结束，说明做到了哪些、还有哪些没改到。"


GAP_TOUCH_MM = 0.5  # 和 script_runner.CONTACT_MM 一致：距离不超过它，几乎是贴着的


def _gap_text(gaps: list[dict[str, Any]] | None) -> str:
    """把节点算出的块间距离写成一句话：哪一块、占多大、离最大一块多远。没有就返回空串，notice 保持原样。"""
    if not gaps:
        return ""
    pieces = []
    for g in gaps:
        x, y, z = (round(v) for v in g["center"])
        where = f"中心在 ({x}, {y}, {z})，体积占 {g['volume_pct']:g}%"
        if g["gap_mm"] <= GAP_TOUCH_MM:
            pieces.append(f"{where}，和最大一块几乎贴着（距离 {g['gap_mm']:g} mm，多半只是点接触或共面，没有真正熔合）")
        else:
            pieces.append(f"{where}，离最大一块 {g['gap_mm']:g} mm（中间有缝）")
    return "其中" + "；".join(pieces) + "。"


def solid_count_notices(old_parts: dict[str, Any] | None, new_parts: dict[str, Any]) -> list[str]:
    """零件的实体块数和上一次比变了的提示。

    只报变化，不报现状：一排杆、一对按键本来就是多块，每次都提示会变成噪音，模型学会忽略。
    块数变多通常是轮廓留了缝或布尔运算的几块没有重叠，工具的连通性检查看不出来：断开的几块只要各自碰到别的零件，
    整个零件就仍算“连上”。没有上一版（第一次运行）时没有可比的，不提示。
    """
    if not old_parts:
        return []
    notices = []
    for name in sorted(set(old_parts) & set(new_parts)):
        before, after = old_parts[name].get("solids", 1), new_parts[name].get("solids", 1)
        if after > before:
            notices.append(
                f"零件 {name} 的实体块数从 {before} 变成 {after}，现在由 {after} 块分开的实体组成。"
                + _gap_text(new_parts[name].get("solid_gaps"))
                + "如果它本该是一整块（一块板、一个环），检查轮廓有没有留缝、布尔运算的几块有没有重叠；如果是有意拆成几块，可以忽略。"
            )
        elif after < before:
            notices.append(f"零件 {name} 的实体块数从 {before} 变成 {after}，核对数量是否符合预期（成排的根数、左右两侧）。")
    return notices


def tool_payload(result: dict[str, Any], changes: dict[str, Any], version: int, previous_parts: dict[str, Any] | None = None) -> dict[str, Any]:
    """成功运行返回给模型的事实。不含剪影重合度（只供评估）。previous_parts 是用来比实体块数的上一次运行（或当前版本）的零件。"""
    conn = result["connectivity"]
    payload: dict[str, Any] = {
        "ok": True,
        "version": version,
        "parts": {n: _summ_part(p) for n, p in result["parts"].items()},
        "connected_groups": conn["groups"],
        "isolated_parts": conn["isolated"],
        "exports": {k: v.get("ok") for k, v in (result.get("exports") or {}).items()},
        "changes": describe(changes),
        "stdout": result.get("stdout", ""),
    }
    if conn.get("unchecked"):
        # 连通性检查超出时间预算时，这些零件和别的零件是否相接没有算完。不说明的话，模型会把它们当成悬空去改代码
        payload["unchecked_parts"] = conn["unchecked"]
        payload["unchecked_note"] = "零件太多或太复杂，这些零件的连接没有检查完，不代表悬空，不需要为此改代码。"
    # 运行时自动调整过的地方（比如扫掠截面被缩小），模型要知道，才不会误以为尺寸原样生效；再加上实体块数的变化
    notices = list(result.get("notices") or []) + solid_count_notices(previous_parts, result["parts"])
    if notices:
        payload["notices"] = notices
    if result.get("preview_error"):
        payload["preview_error"] = result["preview_error"]
    if result.get("deviation"):
        payload["compare_with_original"] = result["deviation"]  # 模型这次的正视轮廓和原图逐高度的对照，只在第一轮、开关打开时有
    return payload


async def run_freecad(ctx: RunContext[TurnDeps], code: str) -> ToolReturn:
    """运行一份完整的 FreeCAD 建模代码。返回每个零件的实测尺寸、零件连接情况、导出结果和与上一版的变化清单，成功时附预览图。"""
    deps = ctx.deps
    call_id = ctx.tool_call_id or f"call-{deps.attempts + 1}"
    if deps.runs >= deps.max_runs:
        # 不计入运行次数，也不发页面事件：没有真的运行
        return ToolReturn(return_value=json.dumps({"ok": False, "error": _refusal(deps), "runs_left": 0}, ensure_ascii=False))
    deps.runs += 1
    deps.attempts += 1
    deps.emit(events.tool_start(call_id, code, deps.runs))  # 先按计入处理；若是不计次的静态拒绝，结果事件里会标出，页面不显示这个编号
    started = time.monotonic()
    try:
        outcome = await deps.backend.run(code, deps.attempts)
    except ModelCodeFailed as exc:
        deps.emit(events.tool_result(call_id, ok=False, error={"type": "NodeError", "message": str(exc)}, elapsed_s=round(time.monotonic() - started, 1)))
        raise
    result = outcome.result
    if not result.get("ok"):
        err = result.get("error") or {}
        note = None
        not_counted = False
        if err.get("type") == "ScriptRejected":
            if deps.free_rejections < MAX_FREE_REJECTIONS:
                deps.free_rejections += 1
                deps.runs -= 1  # 代码没有运行，把上面预先加的一次还回去
                not_counted = True
                note = REJECTED_NOTE
            else:
                note = REJECTED_COUNTED_NOTE
        summary = {"not_counted": True} if not_counted else None
        deps.emit(events.tool_result(call_id, ok=False, summary=summary, error=err, elapsed_s=round(time.monotonic() - started, 1)))
        payload = _error_payload(err, result.get("stdout", ""))
        if note:
            payload["note"] = note
        return ToolReturn(return_value=json.dumps(with_runs_left(payload, deps), ensure_ascii=False))

    # 给模型看的是相对上一次运行的变化，便于判断刚才这次改动的效果；落库和给页面的是相对本轮开始时当前版本的变化，
    # 因为一轮只留最后一次成功的结果作为一个版本，用户关心的是这一版相对他之前看到的那一版改了什么。
    baseline = deps.last_parts if deps.last_parts is not None else deps.previous_parts
    changes = compute_changes(baseline, result["parts"])
    stored = compute_changes(deps.previous_parts, result["parts"])
    saved = await deps.backend.save_version(code, outcome, stored, replace=deps.versions[-1] if deps.versions else None)
    if saved.version not in deps.versions:
        deps.versions.append(saved.version)
    deps.last_parts = result["parts"]
    elapsed = round(time.monotonic() - started, 1)
    deps.emit(events.tool_result(
        call_id, ok=True, elapsed_s=elapsed,
        summary={"parts": len(result["parts"]), "isolated": result["connectivity"]["isolated"], "version": saved.version,
                 "changed": len(changes["modified"]) + len(changes["added"]) + len(changes["removed"]) + len(changes["renamed"])},
    ))
    deps.emit(events.version(saved.version, parts=result["parts"], changes=stored, files=saved.files, previews=saved.previews))

    payload = with_runs_left(tool_payload(result, changes, saved.version, baseline), deps)
    shown = [v for v in views_for_model(outcome.previews) if v in outcome.previews]
    content: list[Any] = []
    if shown:
        content.append(PREVIEW_MARK + "，依次为：" + "、".join(VIEW_LABELS[v] for v in shown) + "。")
        content += [BinaryContent(data=outcome.previews[v], media_type="image/png") for v in shown]
    return ToolReturn(return_value=json.dumps(payload, ensure_ascii=False), content=content or None)
