"""建模失败的修复方案与预览自评的编排。

输入是已经完成的建模任务（plan 与每一步的结果）和已读出的预览图，输出是通过 check_* 校验的结论。
节点读取由调用方完成，这里不直接访问 SSH，便于单元测试。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.contracts import check_review
from app.llm.agents import AgentResult, ImageInput, propose_repair, review_preview
from app.services.node_review import MAX_REPAIRS, repair_entry, scene_summary

NO_FAILED_STEP = "建模结果里没有失败的步骤，无法生成修复方案"
REPAIR_LIMIT_MESSAGE = (
    f"已达到自动修复上限（{MAX_REPAIRS} 次）。请停止重试，把失败的步骤、错误信息和已尝试的修复如实告诉用户，由用户决定下一步"
)


class RepairRejected(Exception):
    """没有可修复的失败步骤。消息是固定文案，不带模型原文。"""


class RepairLimit(Exception):
    """修复次数已用完。消息是给用户看的固定文案。"""


class ReviewRejected(Exception):
    """预览自评没有通过 check_review。消息是固定文案，不带模型原文。"""


def consumes_repair(repair: dict[str, Any]) -> bool:
    """这次方案是否占用一次自动修复次数。

    与 lib/tools.js 一致：没有可行的自动修复（can_auto_repair 为 false）时不占用次数，
    方案仍写进修复记录，下次提修复时模型能看到这条路走不通。
    """
    return repair.get("can_auto_repair") is True


def stale_render(steps: list[dict[str, Any]], render_index: int) -> bool:
    """预览之后模型是否又被修改过。与 lib/tools.js 的 changedAfter 对齐。

    只看渲染之后、且会改变几何的已完成步骤；cad_validate、cad_export 和 cad_render_preview 不改几何。
    """
    unchanged = {"cad_validate", "cad_export", "cad_render_preview"}
    return any(
        s.get("state") == "COMPLETED" and s.get("tool") not in unchanged
        for s in steps
        if int(s.get("index", -1)) > render_index
    )


def find_failed_step(steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    """第一个 FAILED 的步骤。建模在失败处停止，后面的步骤是 CANCELLED。"""
    for step in steps:
        if step.get("state") == "FAILED":
            return step
    return None


def _failed_step_for_model(plan: dict[str, Any], failed: dict[str, Any]) -> dict[str, Any]:
    """规划里对应的失败步骤，格式与 lib/tools.js 的 currentStep 一致。

    建模结果的每一步按提交顺序编号（index），与 plan["steps"] 的下标一一对应。
    """
    plan_step = plan["steps"][int(failed["index"])]
    return {"step_id": plan_step["step_id"], "tool": plan_step["tool"], "arguments": plan_step["arguments"]}


async def propose(
    *,
    plan: dict[str, Any],
    steps: list[dict[str, Any]],
    request: str,
    repairs: int,
    repair_log: list[dict[str, Any]],
    log: str,
    settings: Any,
) -> dict[str, Any]:
    """生成并校验一次修复方案。通过校验才返回。

    修复次数到上限时抛 RepairLimit；没有失败步骤时抛 RepairRejected。
    方案不过 check_repair 时，由 propose_repair 内部重试，重试用尽后抛 LLMError。
    调用方负责在返回后把 entry 记入任务的修复记录。
    """
    if repairs >= MAX_REPAIRS:
        raise RepairLimit(REPAIR_LIMIT_MESSAGE)
    failed = find_failed_step(steps)
    if failed is None:
        raise RepairRejected(NO_FAILED_STEP)
    failed_step = _failed_step_for_model(plan, failed)
    document = plan["steps"][0]["arguments"]["document"]
    previous = [{"diagnosis": e["diagnosis"], "strategy": e["strategy"]} for e in repair_log if e.get("diagnosis")]
    result: AgentResult = await propose_repair(
        request=request,
        failed_step=failed_step,
        document=document,
        error=str(failed.get("error") or ""),
        log=log,
        previous_attempts=previous,
        settings=settings,
    )
    # propose_repair 的输出校验器已经跑过 check_repair，result.value 是规范化后的方案
    # （多了 needs_user、reasons，不在 cad-repair.schema.json 里）。不能再校验一次，否则必然被拒。
    repair = result.value
    now = datetime.now(UTC).isoformat()
    return {
        "repair": repair,
        "step_id": failed_step["step_id"],
        "entry": repair_entry(repair, failed_step["step_id"], now),
        "attempts": result.attempts,
    }


async def review(
    *,
    request: str,
    scene: dict[str, Any],
    images: list[ImageInput],
    settings: Any,
    references: list[ImageInput] | None = None,
) -> dict[str, Any]:
    """对已渲染的预览做视觉自评，并经 check_review 校验。

    references 是用户的原图，作为第一批图传给模型，用来对照轮廓和部件布局。返回的 views 只含预览视角。
    """
    result: AgentResult = await review_preview(
        request=request,
        scene_summary=scene_summary(scene),
        images=images,
        references=references or [],
        settings=settings,
    )
    checked = check_review(result.value)
    if checked["errors"]:
        raise ReviewRejected("预览自评没有通过校验，请重新检查")
    return {"review": checked["review"], "views": [i.view for i in images], "attempts": result.attempts}
