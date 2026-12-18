"""把已结束各轮的事件折成"过程条目"，页面在最终回复之前展开显示。

一轮里模型会先说几句、运行建模代码、看到报错再改，最后给出回复。助手消息表里只存最后的回复，
中间的说明文字和每次运行的代码、报错、耗时只在事件流（表 turn_events）里。这里按事件顺序把它们折起来。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from app.agent.draft import looks_like_draft


def _items(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """一轮的过程条目：{kind: text} 和 {kind: tool}。最后一次建模之后的文字是最终回复，已在助手消息里，不重复。"""
    items: list[dict[str, Any]] = []
    for event in events:
        kind = event.get("type")
        if kind == "text":
            if items and items[-1]["kind"] == "text":
                items[-1]["text"] += event.get("delta", "")
            else:
                items.append({"kind": "text", "text": event.get("delta", "")})
        elif kind == "tool_start":
            items.append({"kind": "tool", "call_id": event.get("call_id"), "n": event.get("n"), "code": event.get("code", ""), "state": "running",
                          "summary": {}, "error": None, "elapsed_s": None})
        elif kind == "tool_result":
            # 同一个 call_id 可能在一轮里重复出现（有的模型服务每次都从 0 编号），取最近一个还没有结果的
            tool = next((i for i in reversed(items) if i["kind"] == "tool" and i["call_id"] == event.get("call_id") and i["state"] == "running"), None)
            if tool is not None:
                tool.update(state="ok" if event.get("ok") else "fail", summary=event.get("summary") or {}, error=event.get("error"), elapsed_s=event.get("elapsed_s"))
    last_tool = max((index for index, item in enumerate(items) if item["kind"] == "tool"), default=-1)
    items = items[: last_tool + 1]
    for item in items:
        if item["kind"] == "tool" and item["state"] == "running":
            item["state"] = "fail"  # 轮次已经正常结束却没有结果，不让页面一直转圈
    # 英文思考草稿（见 app/agent/draft.py）：现在服务端不再发出，这里处理已经存下来的旧轮次。此时每段文字后面都还有工具，不会误伤最终回复
    return [item for item in items if item["kind"] == "tool" or (item["text"].strip() and not looks_like_draft(item["text"]))]


def fold_turns(rows: Iterable[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """rows 是按写入顺序的 (turn_id, 事件)。返回 [{turn_id, message_id, items}]，按轮次出现的先后排列。

    只收正常结束（有 done 事件且带回复消息 ID）并且这一轮运行过建模的轮次：被停止、出错的轮次没有最终回复可挂，
    没运行过建模的轮次没有过程可看。
    """
    order: list[str] = []
    by_turn: dict[str, list[dict[str, Any]]] = {}
    for turn_id, event in rows:
        if turn_id not in by_turn:
            by_turn[turn_id] = []
            order.append(turn_id)
        by_turn[turn_id].append(event)
    turns: list[dict[str, Any]] = []
    for turn_id in order:
        events = by_turn[turn_id]
        done = next((e for e in events if e.get("type") == "done"), None)
        if done is None or done.get("message_id") is None:
            continue
        items = _items(events)
        if items:
            turns.append({"turn_id": turn_id, "message_id": done["message_id"], "items": items})
    return turns
