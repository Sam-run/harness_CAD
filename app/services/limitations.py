"""规划前的“做不到的部分”闸门（复盘 P1）。

看图分析时模型会把当前工具做不到、或只能近似的要求写进 Scene 的 limitations。用户必须先看到并接受，
才能进入规划，否则会在不知情的情况下拿到一个和原图差很远的模型。

判断口径：
- limitations 非空时，逐条列出；
- limitations 为空，但有 geometry_type 为 other 的组件时，按组件各列一条（兜底，防止模型漏写）。
  loft 是沿路径扫掠的弯曲件（cad_create_sweep），现在能直接建成连续曲面，不算近似，不在兜底之内。

接受记录有两处：分析任务记录上的 limitations_accepted，和会话里一条内容为 accepted_message(条目) 的系统消息。
任一处有记录即算接受。任务记录在内存里只保留一小时（RETENTION_S），过期后靠系统消息，
旧会话不会因此再也进不了规划；页面也按同一条系统消息判断是否已接受。
"""

from __future__ import annotations

from typing import Any

# 外形只能用基本体近似的几何类型。loft 不在其中：弯曲的细长件有 cad_create_sweep。
APPROXIMATE_GEOMETRY = frozenset({"other"})
ACCEPTED_PREFIX = "用户已接受当前工具做不到的部分，按近似方案继续："
LIMITATIONS_NOT_ACCEPTED_MESSAGE = "需求里有当前工具做不到或只能近似的部分，请先查看并选择是否接受近似，再生成规划"
# 单条展示和写入消息时的长度上限，limitations 是模型原文，不能无限长。
MAX_ITEM_CHARS = 300
MAX_ITEMS = 12


def limitation_items(scene: dict[str, Any] | None) -> list[str]:
    """需要用户接受的条目。没有时返回空列表。"""
    if not isinstance(scene, dict):
        return []
    written = [
        item.strip()[:MAX_ITEM_CHARS]
        for item in scene.get("limitations") or []
        if isinstance(item, str) and item.strip()
    ]
    if written:
        return written[:MAX_ITEMS]
    fallback = []
    for component in scene.get("components") or []:
        if not isinstance(component, dict) or component.get("geometry_type") not in APPROXIMATE_GEOMETRY:
            continue
        name = component.get("name") or component.get("id")
        fallback.append(f"{name} 的外形不是基本体（{component.get('geometry_type')}），当前工具只能用圆柱、长方体等基本体近似")
    return fallback[:MAX_ITEMS]


def accepted_in_messages(messages: list[dict[str, Any]], items: list[str]) -> bool:
    """会话里有没有针对这一组条目的接受记录（系统消息）。

    按内容逐字比对：重新分析得到不同的限制时，旧的接受记录不算数。重新估算不改 limitations，接受仍然有效。
    """
    expected = accepted_message(items)
    return any(m.get("role") == "system" and m.get("content") == expected for m in messages)


def pending_limitations(scene: dict[str, Any] | None, record: Any, messages: list[dict[str, Any]]) -> list[str]:
    """还没有被接受的条目。为空表示可以规划。

    record 是本会话最近一次完成的分析任务，可以为 None（已过期或不存在）。
    任务记录上已标记接受，或会话里有针对同一组条目的接受记录，都算已接受。
    """
    items = limitation_items(scene)
    if not items:
        return []
    # 任务记录上的标记只在它的 Scene 与要规划的 Scene 有同一组条目时才算数，防止旧标记放行新的限制。
    flagged = getattr(record, "limitations_accepted", False) and limitation_items(getattr(record, "result", None)) == items
    if flagged or accepted_in_messages(messages, items):
        return []
    return items


def accepted_message(items: list[str]) -> str:
    """写进会话的接受记录。"""
    return ACCEPTED_PREFIX + "；".join(items)
