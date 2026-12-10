"""已结束各轮的过程折叠（app/agent/process.py）。"""

from __future__ import annotations

from typing import Any

from app.agent.process import fold_turns


def text(delta: str) -> dict[str, Any]:
    return {"type": "text", "delta": delta}


def start(call_id: str, n: int, code: str) -> dict[str, Any]:
    return {"type": "tool_start", "call_id": call_id, "name": "run_freecad", "code": code, "n": n}


def result(call_id: str, ok: bool, **kw: Any) -> dict[str, Any]:
    return {"type": "tool_result", "call_id": call_id, "ok": ok, "summary": kw.get("summary", {}), "error": kw.get("error"), "elapsed_s": kw.get("elapsed_s")}


DONE = {"type": "done", "message_id": 7}


def rows(turn_id: str, events: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    return [(turn_id, e) for e in events]


def test_失败重试后成功_每次运行都保留_最终回复不重复():
    events = [
        text("先"), text("建主体"),
        start("c1", 1, "code-1"), result("c1", False, error={"type": "TimedOut", "message": "代码运行超过 120 秒被终止"}, elapsed_s=120.0),
        text("超时了，精简一下"),
        start("c2", 2, "code-2"), result("c2", True, summary={"parts": 3}, elapsed_s=8.5),
        text("建好了，共 3 个零件"),  # 最终回复，已在助手消息里
        DONE,
    ]
    [turn] = fold_turns(rows("turn-a", events))
    assert turn["message_id"] == 7
    assert [i["kind"] for i in turn["items"]] == ["text", "tool", "text", "tool"]
    assert turn["items"][0]["text"] == "先建主体"
    first, second = turn["items"][1], turn["items"][3]
    assert first["state"] == "fail" and first["error"]["type"] == "TimedOut" and first["code"] == "code-1" and first["elapsed_s"] == 120.0
    assert second["state"] == "ok" and second["summary"] == {"parts": 3}
    assert "建好了" not in str(turn["items"])


def test_被停止或出错的轮次不收():
    stopped = rows("turn-a", [start("c1", 1, "x"), result("c1", True), {"type": "error", "message": "已停止", "cancelled": True}])
    failed = rows("turn-b", [start("c1", 1, "x"), {"type": "error", "message": "出错"}])
    assert fold_turns(stopped + failed) == []


def test_没运行过建模的轮次不收():
    assert fold_turns(rows("turn-a", [text("你好"), DONE])) == []


def test_多轮按出现顺序_各自带自己的消息ID():
    a = rows("turn-a", [start("c1", 1, "a"), result("c1", True), text("好"), {"type": "done", "message_id": 2}])
    b = rows("turn-b", [start("c1", 1, "b"), result("c1", False, error={"type": "ValueError", "message": "x"}), start("c2", 2, "c"), result("c2", True), {"type": "done", "message_id": 4}])
    turns = fold_turns(a + b)
    assert [(t["turn_id"], t["message_id"]) for t in turns] == [("turn-a", 2), ("turn-b", 4)]
    assert [i["code"] for i in turns[1]["items"]] == ["b", "c"]


def test_两轮的_call_id_相同时不串():
    events = rows("turn-a", [start("c1", 1, "a"), result("c1", True), {"type": "done", "message_id": 2}]) + rows(
        "turn-b", [start("c1", 1, "b"), result("c1", False, error={"type": "X", "message": "m"}), {"type": "done", "message_id": 4}])
    turns = fold_turns(events)
    assert turns[0]["items"][0]["state"] == "ok" and turns[1]["items"][0]["state"] == "fail"


def test_同一轮_call_id_重复时按顺序对应():
    events = rows("turn-a", [
        start("c0", 1, "a"), result("c0", False, error={"type": "X", "message": "m"}),
        start("c0", 2, "b"), result("c0", True),
        {"type": "done", "message_id": 2},
    ])
    [turn] = fold_turns(events)
    assert [i["state"] for i in turn["items"]] == ["fail", "ok"]


def test_轮次正常结束却缺结果的运行_不显示为运行中():
    [turn] = fold_turns(rows("turn-a", [start("c1", 1, "a"), {"type": "done", "message_id": 2}]))
    assert turn["items"][0]["state"] == "fail"


def test_不计次的静态拒绝_折叠后仍带标记_页面据此不显示编号():
    events = [
        start("c1", 1, "import Draft"), result("c1", False, summary={"not_counted": True}, error={"type": "ScriptRejected", "message": "不允许 import Draft"}, elapsed_s=0.2),
        start("c2", 1, "code-2"), result("c2", True, summary={"parts": 3}, elapsed_s=8.5),
        text("建好了"), DONE,
    ]
    [turn] = fold_turns(rows("turn-a", events))
    first, second = [i for i in turn["items"] if i["kind"] == "tool"]
    assert first["summary"] == {"not_counted": True} and first["state"] == "fail"
    assert second["summary"] == {"parts": 3} and second["n"] == 1
