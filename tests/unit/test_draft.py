"""英文思考草稿被写进正文时的拦截（app/agent/draft.py 以及它在 runner、history、process 里的接入）。

样本开头取自线上 turn_events 里的两轮（12-18 一轮三段共 4.5 万字符，12-09 一轮整段英文分析）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from app.agent.draft import HEAD_CHARS, MIN_LETTERS, TextGate, looks_like_draft
from app.agent.history import strip_for_storage
from app.agent.process import fold_turns
from app.agent.runner import history_from_json, history_to_json, run_turn
from app.agent.tools import ModelCodeFailed

DRAFT = "I need respond in Chinese likely. Should build FreeCAD model based on image. Should follow instructions: first modeling structure & proportions table concise before tool call."
DRAFT_CONT = " Let me think about the posts: blue plate posts at both ends, three horizontal tubes and many vertical bars."
REPLY = "结构与比例表：\n- 产品：桥梁护栏，原图为照片。\n"


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- 识别规则


def test_线上样本的英文草稿被认出():
    assert looks_like_draft(DRAFT)
    assert looks_like_draft("I'll analyze this image. It shows a **hollow fiber membrane module** (MBR/UF curtain-style) with two headers")


def test_中文回复和中英混合不是草稿():
    assert not looks_like_draft(REPLY)
    assert not looks_like_draft("我会按图建一段不锈钢桥梁护栏。")
    assert not looks_like_draft("FreeCAD 模型已经建好，立柱 3 根。")
    assert not looks_like_draft("")


def test_开头很短或不是英文字母时不算草稿():
    assert not looks_like_draft("OK")
    assert not looks_like_draft("1200 x 80 x 20 mm, 1200 x 80 x 20 mm, 1200 x 80 x 20 mm, 1200 x 80 x 20 mm")


def test_只看开头一小段_后面才出现中文也算草稿():
    # 线上那段英文草稿在第 4947 个字符才出现中文
    assert looks_like_draft(DRAFT + "x" * 5000 + "我会建模")


# ---------------------------------------------------------------- TextGate


def feed_all(gate: TextGate, index: int, pieces: list[str]) -> str:
    return "".join(gate.feed(index, p) for p in pieces)


def test_中文正文第一个字就放行():
    gate = TextGate()
    gate.reset(0)
    assert gate.feed(0, "结") == "结"
    assert gate.feed(0, "构与比例表") == "构与比例表"
    assert gate.end(0, has_next=True) == ""


def test_英文开头先扣住_攒够长度确认是草稿后一直扣住_后面有内容就丢掉():
    gate = TextGate()
    gate.reset(0)
    pieces = [DRAFT[i : i + 7] for i in range(0, len(DRAFT), 7)] + [DRAFT_CONT]
    assert feed_all(gate, 0, pieces) == ""
    assert gate.end(0, has_next=True) == ""


def test_最后一段是英文草稿样子时整段发出_不能吞掉给用户的回复():
    gate = TextGate()
    gate.reset(0)
    assert feed_all(gate, 0, [DRAFT, DRAFT_CONT]) == ""
    assert gate.end(0, has_next=False) == DRAFT + DRAFT_CONT


def test_英文开头但很快出现中文_攒下的文字一次发出():
    gate = TextGate()
    gate.reset(0)
    assert gate.feed(0, "FreeCAD ") == ""
    assert gate.feed(0, "模型建好了") == "FreeCAD 模型建好了"
    assert gate.feed(0, "。") == "。"


def test_攒不够长度就结束的短英文原样发出():
    gate = TextGate()
    gate.reset(0)
    assert gate.feed(0, "OK") == ""
    assert gate.end(0, has_next=True) == "OK"


def test_同一个下标在下一次请求里重新开始():
    gate = TextGate()
    gate.reset(0)
    feed_all(gate, 0, [DRAFT])
    gate.end(0, has_next=True)
    gate.reset(0)
    assert gate.feed(0, "好") == "好"


# ---------------------------------------------------------------- run_turn：页面事件


def model_with(script: list[list[Any]]) -> FunctionModel:
    """script 每项是一次模型请求要依次产出的内容：字符串是文字片段，("tool", code) 是调用 run_freecad。"""
    state = {"i": 0}

    async def stream(messages, info):
        items = script[min(state["i"], len(script) - 1)]
        state["i"] += 1
        for k, item in enumerate(items):
            if isinstance(item, tuple):
                yield {k: DeltaToolCall(name="run_freecad", json_args=json.dumps({"code": item[1]}), tool_call_id=f"c{state['i']}")}
            else:
                yield item

    return FunctionModel(stream_function=stream)


class FailBackend:
    async def run(self, code, run_index):
        raise ModelCodeFailed("测试：不运行代码")

    async def save_version(self, *a, **k):
        raise AssertionError("不应该走到这里")


def turn(model: FunctionModel) -> tuple[Any, list[dict[str, Any]]]:
    emitted: list[dict[str, Any]] = []
    result = run(run_turn(model=model, backend=FailBackend(), emit=emitted.append, text="", images=[(b"IMG", "image/png")], model_settings=None))
    return result, emitted


def streamed_text(emitted: list[dict[str, Any]]) -> str:
    return "".join(e["delta"] for e in emitted if e["type"] == "text")


def test_工具调用前的英文草稿不发给页面_中文说明照常发():
    pieces = [DRAFT[i : i + 9] for i in range(0, len(DRAFT), 9)]
    _result, emitted = turn(model_with([[*pieces, ("tool", "part('A', box(1,1,1))")]]))
    assert streamed_text(emitted) == ""
    assert any(e["type"] == "tool_start" for e in emitted)

    _result, emitted = turn(model_with([["结构与比例表：", "\n- 产品：桥梁护栏。", ("tool", "part('A', box(1,1,1))")]]))
    assert streamed_text(emitted) == "结构与比例表：\n- 产品：桥梁护栏。"


def test_中文说明逐字流出_不被拖到段落结束才发():
    async def stream(messages, info):
        yield "结构"
        yield "与比例表"
        yield "，先建立柱。"

    result, emitted = turn(FunctionModel(stream_function=stream))
    assert streamed_text(emitted) == "结构与比例表，先建立柱。"
    assert [e["delta"] for e in emitted if e["type"] == "text"] == ["结构", "与比例表", "，先建立柱。"]
    assert result.text == "结构与比例表，先建立柱。"


def test_最终回复是英文时仍然发给页面():
    async def stream(messages, info):
        yield "The railing model is done: "
        yield "three posts, four rails and thirty-two vertical bars, all connected."

    _result, emitted = turn(FunctionModel(stream_function=stream))
    assert streamed_text(emitted).startswith("The railing model is done")


# ---------------------------------------------------------------- 落库的历史


def response(*parts: Any) -> ModelResponse:
    return ModelResponse(parts=list(parts))


def texts_of(messages: list[Any]) -> list[str]:
    return [p.content for m in messages if isinstance(m, ModelResponse) for p in m.parts if isinstance(p, TextPart)]


def test_落库前去掉后面还有工具调用的英文草稿_保留中文回复():
    user = ModelRequest(parts=[UserPromptPart(content=["图"])])
    first = response(TextPart(DRAFT), ToolCallPart("run_freecad", {"code": "x"}, tool_call_id="a"))
    second = response(TextPart(DRAFT_CONT.strip() + " " + DRAFT), ToolCallPart("run_freecad", {"code": "y"}, tool_call_id="b"))
    final = response(TextPart("已完成两跨护栏模型。"))
    out = strip_for_storage([user, first, second, final])
    assert texts_of(out) == ["已完成两跨护栏模型。"]
    assert len([m for m in out if isinstance(m, ModelResponse)]) == 1


def test_落库时最后一段英文回复不删():
    final = response(TextPart("The railing model is done: three posts, four rails and thirty-two vertical bars."))
    out = strip_for_storage([ModelRequest(parts=[UserPromptPart(content=["图"])]), final])
    assert len(texts_of(out)) == 1


def test_落库两次结果不变():
    user = ModelRequest(parts=[UserPromptPart(content=["图"])])
    msgs = [user, response(TextPart(DRAFT), ToolCallPart("run_freecad", {"code": "x"}, tool_call_id="a")), response(TextPart("完成。"))]
    once = history_to_json(msgs)
    assert history_to_json(history_from_json(once)) == once
    assert DRAFT not in once


def test_中文说明和工具调用不受影响():
    user = ModelRequest(parts=[UserPromptPart(content=["图"])])
    msgs = [user, response(TextPart("先建立柱。"), ToolCallPart("run_freecad", {"code": "x"}, tool_call_id="a")), response(TextPart("完成。"))]
    assert texts_of(strip_for_storage(msgs)) == ["先建立柱。", "完成。"]


# ---------------------------------------------------------------- 过程区


def test_过程区不显示已经存下来的英文草稿():
    events = [
        {"type": "text", "delta": DRAFT},
        {"type": "tool_start", "call_id": "a", "name": "run_freecad", "code": "x", "n": 1},
        {"type": "tool_result", "call_id": "a", "ok": True, "summary": {}, "error": None, "elapsed_s": 1.0},
        {"type": "text", "delta": "立柱已建好，接着补横管。"},
        {"type": "tool_start", "call_id": "b", "name": "run_freecad", "code": "y", "n": 2},
        {"type": "tool_result", "call_id": "b", "ok": True, "summary": {}, "error": None, "elapsed_s": 1.0},
        {"type": "text", "delta": "完成。"},
        {"type": "done", "message_id": 7},
    ]
    items = fold_turns([("t1", e) for e in events])[0]["items"]
    shown = [i["text"] for i in items if i["kind"] == "text"]
    assert shown == ["立柱已建好，接着补横管。"]


def test_阈值和线上样本的关系():
    """样本开头 HEAD_CHARS 个字符里的英文字母数要明显高于 MIN_LETTERS，否则规则太贴边，换个说法就漏。"""
    letters = sum(1 for c in DRAFT[:HEAD_CHARS] if c.isalpha())
    assert letters >= MIN_LETTERS + 10
