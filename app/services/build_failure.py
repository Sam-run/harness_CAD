"""建模失败的摘要：哪一步失败、失败原因逐项是什么、前后各有多少步。

输入是 FreeCAD 节点返回的每一步结果（steps）和计划。纯函数，不访问节点。
节点上的失败信息是一条字符串：几何检查把所有失败项用“；”连成一句，前面加“几何检查未通过：”。
这里只负责把它拆开显示，拆不开时保留原文，不丢任何内容。
"""

from __future__ import annotations

from typing import Any

# 前缀和失败项之间的分隔，只在前缀不长时才当作前缀，避免把正文里的冒号误当分隔。
_PREFIX_SEPARATORS = ("：", ":")
_MAX_PREFIX_CHARS = 20
_ITEM_SEPARATOR = "；"
# 包含检查的失败项形如“部件 在 容器 之外：详情（单位 mm）”。旧版节点把同一部件几个方向的详情也用“；”连接，
# 按“；”切开后，开头带“之外：”却没有以“（单位 mm）”结尾的一段，要和后面的段合回同一项。
_WITHIN_MARK = "之外："
_WITHIN_END = "（单位 mm）"


def _merge_open_items(pieces: list[str]) -> list[str]:
    """把被“；”切断的包含检查失败项合回去。没有这种项时原样返回。"""
    items: list[str] = []
    open_item = False
    for piece in pieces:
        if open_item:
            items[-1] = f"{items[-1]}{_ITEM_SEPARATOR}{piece}"
        else:
            items.append(piece)
        open_item = _WITHIN_MARK in items[-1] and not items[-1].endswith(_WITHIN_END)
    return items


def split_error(error: Any) -> tuple[str, list[str]]:
    """把失败信息拆成 (概括, 逐项)。

    “几何检查未通过：A；B；C” 拆成 ("几何检查未通过", ["A", "B", "C"])。
    没有“；”时只有一项。没有短前缀时概括为空串，整段作为一项。空或不是字符串时返回 ("", [])。
    """
    if not isinstance(error, str):
        return "", []
    text = error.strip()
    if not text:
        return "", []
    headline, body = "", text
    positions = [text.find(separator) for separator in _PREFIX_SEPARATORS if separator in text]
    cut = min(positions) if positions else -1
    if 0 < cut <= _MAX_PREFIX_CHARS:
        headline, body = text[:cut].strip(), text[cut + 1 :].strip()
    items = _merge_open_items([item.strip() for item in body.split(_ITEM_SEPARATOR) if item.strip()])
    if not items:
        return "", [text]
    return headline, items


def describe_failure(steps: list[dict[str, Any]], plan: dict[str, Any] | None) -> dict[str, Any] | None:
    """第一个失败步骤的摘要。没有失败步骤时返回 None。

    建模在失败处停止，同批后面还在排队的步骤会被取消。step_index 是该步在提交顺序里的下标，
    与 plan["steps"] 的下标一一对应；对不上时 step_id 为 None，不影响其余字段。
    """
    failed = next((step for step in steps if step.get("state") == "FAILED"), None)
    if failed is None:
        return None
    index = failed.get("index")
    plan_steps = plan.get("steps") if isinstance(plan, dict) else None
    step_id = None
    if isinstance(index, int) and isinstance(plan_steps, list) and 0 <= index < len(plan_steps):
        step_id = plan_steps[index].get("step_id") if isinstance(plan_steps[index], dict) else None
    headline, items = split_error(failed.get("error"))
    return {
        "step_index": index,
        "step_id": step_id,
        "tool": failed.get("tool"),
        "job_id": failed.get("job_id"),
        "headline": headline,
        "items": items,
        "completed": sum(1 for step in steps if step.get("state") == "COMPLETED"),
        "cancelled": sum(1 for step in steps if step.get("state") == "CANCELLED"),
        "total": len(steps),
        "log": failed.get("log") or "",
    }
