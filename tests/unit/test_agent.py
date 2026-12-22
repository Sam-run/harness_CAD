"""对话式建模 agent 层：变化清单、历史图片裁剪、run_freecad 工具、一轮对话的事件流。

不调真实模型，也不连节点、数据库和 COS：模型用 pydantic-ai 的 FunctionModel，Backend 用假对象。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pydantic_ai.messages import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from app.agent import events
from app.agent.changes import compute_changes, describe
from app.agent.history import (
    PLACEHOLDER,
    PREVIEW_MARK,
    keep_latest_preview,
    strip_for_storage,
)
from app.agent.prompt import MAX_RUNS_PER_TURN, system_prompt
from app.agent.runner import history_from_json, history_to_json, run_turn
from app.agent.tools import ModelCodeFailed, RunOutcome, SavedVersion

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 8


def run(coro):
    return asyncio.run(coro)


def part(lo, hi, volume):
    return {"min": list(lo), "max": list(hi), "volume_mm3": volume, "size": [hi[i] - lo[i] for i in range(3)], "solids": 1}


# ---------------------------------------------------------------- 变化清单


BASE = {
    "Body": part((0, 0, 0), (20, 10, 10), 2000.0),
    "Hook": part((0, 0, 10), (5, 3, 40), 300.0),
    "Button": part((8, 0, 10), (12, 2, 12), 40.0),
}


def test_第一版没有变化可言():
    changes = compute_changes(None, BASE)
    assert changes["first"] is True and changes["added"] == [] and changes["modified"] == {}
    assert "第一个版本" in describe(changes)
    assert compute_changes({}, BASE)["first"] is True


def test_没有变化():
    changes = compute_changes(BASE, dict(BASE))
    assert not changes["first"]
    assert changes["unchanged"] == ["Body", "Button", "Hook"]
    assert changes["added"] == changes["removed"] == changes["renamed"] == [] and changes["modified"] == {}
    assert "都没有变化" in describe(changes)


def test_新增和删除():
    new = {k: v for k, v in BASE.items() if k != "Button"}
    new["Strap"] = part((100, 0, 0), (140, 5, 5), 500.0)
    changes = compute_changes(BASE, new)
    assert changes["added"] == ["Strap"] and changes["removed"] == ["Button"]
    text = describe(changes)
    assert "新增零件 Strap" in text and "删除零件 Button" in text


def test_体积变化超过阈值才算():
    new = dict(BASE)
    new["Hook"] = part((0, 0, 10), (5, 3, 40), 300.0 * 1.015)  # 1.5%，不算
    new["Body"] = part((0, 0, 0), (20, 10, 10), 2000.0 * 1.53)  # +53%
    changes = compute_changes(BASE, new)
    assert set(changes["modified"]) == {"Body"}
    assert changes["modified"]["Body"]["volume_pct"] == 53.0
    assert "Body：体积 +53%" in describe(changes)


def test_位移超过_1mm_才算():
    new = dict(BASE)
    new["Button"] = part((8.5, 0, 10), (12.5, 2, 12), 40.0)  # 位移 0.5 mm，不算
    new["Hook"] = part((3.2, 0, 10), (8.2, 3, 40), 300.0)  # 位移 3.2 mm
    changes = compute_changes(BASE, new)
    assert set(changes["modified"]) == {"Hook"}
    assert changes["modified"]["Hook"]["shift_mm"] == 3.2
    assert "位移 3.2 mm" in describe(changes)


def test_重命名按位置和体积配对而不是算删除加新增():
    new = {k: v for k, v in BASE.items() if k != "Hook"}
    new["EarHook"] = part((0.3, 0, 10), (5.3, 3, 40), 305.0)
    changes = compute_changes(BASE, new)
    assert changes["added"] == [] and changes["removed"] == []
    assert changes["renamed"] == [{"from": "Hook", "to": "EarHook"}]
    assert "Hook 改名为 EarHook" in describe(changes)


def test_重命名同时变了形状也要报告():
    new = {k: v for k, v in BASE.items() if k != "Hook"}
    new["EarHook"] = part((0, 0, 10), (5, 3, 40), 200.0)  # 体积 -33%
    changes = compute_changes(BASE, new)
    assert changes["renamed"] == [{"from": "Hook", "to": "EarHook", "volume_pct": -33.3}]


def test_位置或体积差太多时不当作重命名():
    new = {k: v for k, v in BASE.items() if k != "Hook"}
    new["Far"] = part((200, 0, 10), (205, 3, 40), 300.0)  # 距离太远
    new["Huge"] = part((0, 0, 10), (5, 3, 40), 3000.0)  # 体积差 10 倍
    changes = compute_changes(BASE, new)
    assert changes["renamed"] == [] and changes["removed"] == ["Hook"] and changes["added"] == ["Far", "Huge"]


def test_同名优先于重命名配对():
    # Body 同名且没变；新增的 Body2 和已有零件重叠，也不能把 Body 当成被改名
    new = dict(BASE)
    new["Body2"] = part((0, 0, 0), (20, 10, 10), 2000.0)
    changes = compute_changes(BASE, new)
    assert changes["added"] == ["Body2"] and changes["renamed"] == [] and "Body" in changes["unchanged"]


# ---------------------------------------------------------------- 历史图片裁剪


def preview_request(label: str) -> ModelRequest:
    return ModelRequest(parts=[
        ToolReturnPart(tool_name="run_freecad", content="{}", tool_call_id=label),
        UserPromptPart(content=[f"{PREVIEW_MARK}，依次为：正视图。", BinaryContent(data=PNG, media_type="image/png")]),
    ])


def user_upload() -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(content=["看图", BinaryContent(data=b"ORIGINAL", media_type="image/png")])])


def images_in(messages) -> list[bytes]:
    out = []
    for m in messages:
        for p in getattr(m, "parts", []):
            if isinstance(p, UserPromptPart) and isinstance(p.content, list):
                out += [x.data for x in p.content if isinstance(x, BinaryContent)]
    return out


def test_只保留最近一次预览图():
    msgs = [user_upload(), preview_request("a"), ModelResponse(parts=[TextPart("x")]), preview_request("b"), preview_request("c")]
    out = keep_latest_preview(msgs)
    assert images_in(out) == [b"ORIGINAL", PNG]
    assert out[1].parts[1].content == [PLACEHOLDER]
    assert out[3].parts[1].content == [PLACEHOLDER]
    assert out[1].parts[0].content == "{}"  # 工具返回的文字事实保留
    assert images_in(msgs).count(PNG) == 3  # 入参没被修改


def test_没有预览图时原样返回():
    msgs = [user_upload()]
    assert keep_latest_preview(msgs) == msgs


def test_落库前去掉全部预览图_保留原图():
    out = strip_for_storage([user_upload(), preview_request("a"), preview_request("b")])
    assert images_in(out) == [b"ORIGINAL"]


def test_落库前清掉_instructions():
    msg = ModelRequest(parts=[UserPromptPart(content="hi")], instructions="CODE-V1")
    assert strip_for_storage([msg])[0].instructions is None
    assert msg.instructions == "CODE-V1"  # 入参没被修改


def test_落库前丢掉_run_freecad_的调用和返回_别的工具不动():
    from pydantic_ai.messages import ToolCallPart

    call = ModelResponse(parts=[ToolCallPart("run_freecad", {"code": "SECRET_V1"}, tool_call_id="a")])
    other = ModelResponse(parts=[ToolCallPart("other_tool", {"code": "KEEP"}, tool_call_id="c")])
    out = strip_for_storage([user_upload(), call, preview_request("a"), other])
    assert "SECRET_V1" not in str(out) and images_in(out) == [b"ORIGINAL"]
    assert out[-1].parts[0].args == {"code": "KEEP"}  # 别的工具不动
    assert call.parts[0].args["code"] == "SECRET_V1"  # 入参没被修改


def test_历史序列化往返():
    msgs = [user_upload(), preview_request("a")]
    text = history_to_json(msgs)
    back = history_from_json(text)
    assert images_in(back) == [b"ORIGINAL"]
    assert len(text) < 2000


# ---------------------------------------------------------------- 提示词


def test_提示词包含当前版本代码和运行次数():
    base = system_prompt()
    assert f"最多运行 {MAX_RUNS_PER_TURN} 次" in base and "当前版本代码" in base and "{max_runs}" not in base
    with_code = system_prompt(3, "part('A', box(1,1,1))")
    assert "v3" in with_code and "part('A', box(1,1,1))" in with_code
    assert "v3" not in base


def test_提示词要求用户给的尺寸以用户为准_和图矛盾时按用户的建并说明():
    text = system_prompt()
    assert "这些数以用户为准，不要再估" in text and "按用户的数建" in text and "最后说明哪一处不一致" in text
    # 没给尺寸时仍按常识估，不向用户追问
    assert "不需要问用户" in text


def test_提示词要求先列结构与比例表_板状零件用轮廓拉伸_结束前逐项核对():
    text = system_prompt()
    # 第一步的表：零件的形状类型和数量、整体高度的依据、照片透视
    assert "结构与比例表" in text and "形状类型" in text and "照片有透视" in text
    # 带轮廓的板第一次就不用 box
    assert "按轮廓拉伸" in text and "不要用 box 代替" in text
    # 结束条件从“像了就结束”换成逐项核对，并指回实测尺寸和 isolated_parts
    assert "## 结束前核对" in text and "像了就结束" not in text
    assert "isolated_parts" in text and "实测" in text


# ---------------------------------------------------------------- 一轮对话


def good_result(parts: dict[str, Any] | None = None) -> dict[str, Any]:
    parts = parts or {"Body": part((0, 0, 0), (20, 10, 10), 2000.0)}
    return {
        "ok": True, "parts": parts, "stdout": "hi", "elapsed_s": 6.0,
        "connectivity": {"groups": [list(parts)], "isolated": []},
        "exports": {"FCStd": {"ok": True}, "STEP": {"ok": True}},
        "silhouette": {"iou": 0.4}, "preview_error": None,
    }


class FakeBackend:
    """按脚本依次返回运行结果。runs 记录收到的代码。"""

    def __init__(self, outcomes: list[Any]):
        self.outcomes = list(outcomes)
        self.codes: list[str] = []
        self.indexes: list[int] = []
        self.saved: list[dict[str, Any]] = []

    async def run(self, code: str, run_index: int) -> RunOutcome:
        self.codes.append(code)
        self.indexes.append(run_index)
        item = self.outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def save_version(self, code, outcome, changes, replace=None) -> SavedVersion:
        if replace is None:
            number = len(self.saved) + 1
            self.saved.append({"code": code, "changes": changes})
        else:
            number = replace
            self.saved[number - 1] = {"code": code, "changes": changes}
        return SavedVersion(number, {"STEP": f"k/{number}/step"}, {"front": f"k/{number}/front"})


def scripted_model(script: list[Any]) -> tuple[FunctionModel, list[Any]]:
    """script 里每项是一次模型请求的输出：字符串是文字，("tool", code) 是调用 run_freecad。seen 记录每次请求收到的消息。"""
    seen: list[Any] = []
    state = {"i": 0}

    async def stream(messages, info):
        seen.append({"messages": list(messages), "instructions": info.instructions})
        item = script[min(state["i"], len(script) - 1)]
        state["i"] += 1
        if isinstance(item, tuple):
            yield {0: DeltaToolCall(name="run_freecad", json_args=json.dumps({"code": item[1]}), tool_call_id=f"call{state['i']}")}
        else:
            yield item

    return FunctionModel(stream_function=stream), seen


def turn(model, backend, **kw):
    emitted: list[dict[str, Any]] = []
    kw.setdefault("text", "做一个盒子")
    kw.setdefault("images", [(b"IMG", "image/png")])
    kw.setdefault("model_settings", None)
    result = run(run_turn(model=model, backend=backend, emit=emitted.append, **kw))
    return result, emitted


def test_一轮建模_事件顺序和版本():
    model, _seen = scripted_model([("tool", "part('Body', box(20,10,10))"), "建好了，尺寸是估的。"])
    backend = FakeBackend([RunOutcome(good_result(), {"front": PNG, "iso": PNG})])
    result, emitted = turn(model, backend)
    assert result.error is None and result.text == "建好了，尺寸是估的。" and result.versions == [1] and result.runs == 1
    kinds = [e["type"] for e in emitted]
    assert kinds[:3] == ["tool_start", "tool_result", "version"]
    assert "".join(e["delta"] for e in emitted if e["type"] == "text") == "建好了，尺寸是估的。"
    start, res, ver = emitted[0], emitted[1], emitted[2]
    assert start["code"] == "part('Body', box(20,10,10))" and start["n"] == 1
    assert res["ok"] is True and res["summary"]["parts"] == 1 and res["summary"]["version"] == 1
    assert ver["version"] == 1 and ver["files"] == ["STEP"] and ver["previews"] == ["front"]
    assert ver["changes"]["first"] is True


def test_扁平模型的预览是俯视图加斜视图_不给正视图():
    model, seen = scripted_model([("tool", "code"), "好了"])
    top, iso, front = b"\x89PNG\r\n\x1a\nTOP", b"\x89PNG\r\n\x1a\nISO", b"\x89PNG\r\n\x1a\nFRONT"
    turn(model, FakeBackend([RunOutcome(good_result(), {"top": top, "front": front, "iso": iso})]))
    second = seen[1]["messages"]
    shown = images_in(second)
    assert top in shown and iso in shown and front not in shown
    assert shown.index(top) < shown.index(iso)  # 俯视图在前
    label = next(c for m in second if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, UserPromptPart) and isinstance(p.content, list)
                 for c in p.content if isinstance(c, str) and c.startswith(PREVIEW_MARK))
    assert "俯视图（top）、斜视图（iso）" in label and "正视图" not in label


def test_没有俯视图时仍是正视图加斜视图():
    model, seen = scripted_model([("tool", "code"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(), {"front": PNG, "iso": PNG})]))
    label = next(c for m in seen[1]["messages"] if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, UserPromptPart) and isinstance(p.content, list)
                 for c in p.content if isinstance(c, str) and c.startswith(PREVIEW_MARK))
    assert "正视图（front）、斜视图（iso）" in label and "俯视图" not in label


def test_重叠提示和实体块数提示一起交给模型():
    model, seen = scripted_model([("tool", "code"), "好了"])
    result = good_result()
    result["notices"] = ["这些零件对互相穿插（体积重叠）：FloorA 和 FloorB：重叠 100 mm³。"]
    turn(model, FakeBackend([RunOutcome(result, {"front": PNG})]))
    tool_return = next(p for m in seen[1]["messages"] if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart))
    assert "互相穿插" in json.loads(tool_return.content)["notices"][0]


def test_工具返回给模型的内容_有预览图和变化清单_没有剪影重合度():
    model, seen = scripted_model([("tool", "code"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(), {"front": PNG, "iso": PNG})]))
    second = seen[1]["messages"]
    tool_return = next(p for m in second if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart))
    payload = json.loads(tool_return.content)
    assert payload["ok"] and payload["version"] == 1 and "Body" in payload["parts"] and payload["isolated_parts"] == []
    assert payload["exports"] == {"FCStd": True, "STEP": True}
    assert "第一个版本" in payload["changes"]
    assert "iou" not in json.dumps(payload) and "silhouette" not in json.dumps(payload)
    assert images_in(second).count(PNG) == 2  # front + iso


def test_连通性没检查完时_告诉模型哪些零件未检查_不当作悬空():
    result = good_result()
    result["connectivity"] = {"groups": [["Body"]], "isolated": [], "unchecked": ["Body"]}
    model, seen = scripted_model([("tool", "code"), "好了"])
    turn(model, FakeBackend([RunOutcome(result, {"front": PNG})]))
    tool_return = next(p for m in seen[1]["messages"] if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart))
    payload = json.loads(tool_return.content)
    assert payload["unchecked_parts"] == ["Body"] and "不代表悬空" in payload["unchecked_note"]
    assert payload["isolated_parts"] == []


def with_solids(p: dict[str, Any], n: int, gaps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    out = {**p, "solids": n}
    if gaps is not None:
        out["solid_gaps"] = gaps
    return out


def test_块数变多且有块间距离时_notice_写出是哪一块_离主体多远():
    # 对应护栏转录：中部圆环（体积占 4.2%）和立柱主体之间有约 10 mm 的缝
    gaps = [{"volume_pct": 4.2, "gap_mm": 10.3, "center": [90.0, 0.0, 600.0]}]
    first = {"Post": part((0, 0, 0), (20, 10, 100), 1000.0)}
    second = {"Post": with_solids(first["Post"], 2, gaps)}
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(first), {}), RunOutcome(good_result(second), {})]))
    payload = payload_of_last_return(seen)
    text = payload["notices"][0]
    assert "4.2%" in text and "10.3 mm" in text and "(90, 0, 600)" in text
    assert payload["parts"]["Post"]["solid_gaps"] == gaps  # 原始数据也给模型，不只在 notice 里


def test_块间距离接近零时_notice_说明是贴着或点接触():
    gaps = [{"volume_pct": 1.0, "gap_mm": 0.0, "center": [5.0, 0.0, 5.0]}]
    first = {"Post": part((0, 0, 0), (20, 10, 100), 1000.0)}
    second = {"Post": with_solids(first["Post"], 2, gaps)}
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(first), {}), RunOutcome(good_result(second), {})]))
    assert "贴着" in payload_of_last_return(seen)["notices"][0]


def test_没有块间距离字段时_notice_照旧():
    first = {"Post": part((0, 0, 0), (20, 10, 100), 1000.0)}
    second = {"Post": with_solids(first["Post"], 2)}
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(first), {}), RunOutcome(good_result(second), {})]))
    text = payload_of_last_return(seen)["notices"][0]
    assert "从 1 变成 2" in text and "mm" not in text.split("，")[0]


def payload_of_last_return(seen: list[Any]) -> dict[str, Any]:
    returns = [p.content for m in seen[-1]["messages"] if hasattr(m, "parts") for p in m.parts if p.part_kind == "tool-return"]
    return json.loads(returns[-1])


def test_零件实体块数变多时_notices_提示模型():
    # 对应护栏转录：立柱第二次运行从 1 块变成 2 块，工具只报“连接完整”
    first = {"Post": part((0, 0, 0), (20, 10, 100), 1000.0), "Rod": part((30, 0, 0), (34, 4, 100), 50.0)}
    second = {**first, "Post": with_solids(first["Post"], 2)}
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(first), {}), RunOutcome(good_result(second), {})]))
    payload = payload_of_last_return(seen)
    assert len(payload["notices"]) == 1
    assert "Post" in payload["notices"][0] and "从 1 变成 2" in payload["notices"][0]
    assert payload["parts"]["Post"]["solids"] == 2  # 原有的 solids 字段照旧


def test_实体块数没变时不提示_多块的零件也不每次都提示():
    rods = with_solids(part((30, 0, 0), (34, 4, 100), 50.0), 21)  # 一排杆本来就是多块
    parts = {"Post": part((0, 0, 0), (20, 10, 100), 1000.0), "Rods": rods}
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(parts), {}), RunOutcome(good_result(dict(parts)), {})]))
    assert "notices" not in payload_of_last_return(seen)


def test_第一次运行没有可比的上一版_不提示实体块数():
    parts = {"Rods": with_solids(part((30, 0, 0), (34, 4, 100), 50.0), 21)}
    model, seen = scripted_model([("tool", "a"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(parts), {})]))
    assert "notices" not in payload_of_last_return(seen)


def test_追问的第一次运行与当前版本比实体块数():
    old = {"Ring": part((0, 0, 0), (10, 10, 10), 100.0)}
    new = {"Ring": with_solids(old["Ring"], 2)}
    model, seen = scripted_model([("tool", "a"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(new), {})]), current_parts=old)
    assert "Ring" in payload_of_last_return(seen)["notices"][0]


def test_实体块数变少也提示_并和运行时的_notices_合并():
    first = {"Pair": with_solids(part((0, 0, 0), (10, 10, 10), 100.0), 2)}
    second = {"Pair": part((0, 0, 0), (10, 10, 10), 100.0)}
    result = good_result(second)
    result["notices"] = ["扫掠截面缩小了 10%"]
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(first), {}), RunOutcome(result, {})]))
    notices = payload_of_last_return(seen)["notices"]
    assert notices[0] == "扫掠截面缩小了 10%" and "从 2 变成 1" in notices[1]


def test_提示词的结束前核对包含实体块数():
    text = system_prompt()
    assert "实体块数符合预期" in text and "notices" in text


def test_提示词有建筑平面一节_要求房间表_真实墙高_按俯视图核对():
    text = system_prompt()
    assert "## 建筑平面" in text and "房间表" in text and "不重叠、不留缝" in text
    assert "2800" in text and "不要为了让家具在斜视图里看得见而压低" in text
    assert "俯视图" in text and "屏幕向右是 +X，向上是 +Y" in text
    # 新的一节不能挤掉原有的章节
    assert text.index("## 机械结构类产品") < text.index("## 建筑平面") < text.index("## 坐标与单位")


def test_提示词写明_mirror_的_offset_是对称面位置():
    assert "offset 是对称面的位置" in system_prompt() and "x=1000 为对称面" in system_prompt()


def test_连通性检查完整时_不带未检查字段():
    model, seen = scripted_model([("tool", "code"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(), {"front": PNG})]))
    tool_return = next(p for m in seen[1]["messages"] if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart))
    assert "unchecked_parts" not in json.loads(tool_return.content)


def test_模型代码报错_返回给模型继续修_不产出版本():
    err = {"type": "ValueError", "message": "boom", "where": {"line": 2, "source": "x"}}
    model, seen = scripted_model([("tool", "bad"), ("tool", "good"), "好了"])
    backend = FakeBackend([RunOutcome({"ok": False, "error": err, "stdout": ""}), RunOutcome(good_result(), {"front": PNG})])
    result, emitted = turn(model, backend)
    assert result.versions == [1] and result.runs == 2 and result.error is None
    results = [e for e in emitted if e["type"] == "tool_result"]
    assert [r["ok"] for r in results] == [False, True] and results[0]["error"] == err
    assert [e["type"] for e in emitted].count("version") == 1
    second_request = seen[1]["messages"]
    payload = json.loads(next(p for m in second_request if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart)).content)
    assert payload["ok"] is False and payload["error"] == err


def test_追问时当前版本代码进入系统提示_不进入历史():
    model, seen = scripted_model(["改好了"])
    current = {"Body": part((0, 0, 0), (20, 10, 10), 2000.0)}
    result, _ = turn(model, FakeBackend([]), current_version=2, current_code="part('Body', box(20,10,10))", current_parts=current, text="再细一点", images=[])
    assert "v2" in seen[0]["instructions"] and "part('Body', box(20,10,10))" in seen[0]["instructions"]
    assert "box(20,10,10)" not in result.history_json


def test_落库的历史里没有任何一版的建模代码():
    model, _ = scripted_model([("tool", "part('Body', box(99,99,99))"), "好了"])
    result, _ = turn(model, FakeBackend([RunOutcome(good_result(), {"front": PNG})]))
    assert "box(99,99,99)" not in result.history_json


def test_追问的变化清单与当前版本比对():
    model, _ = scripted_model([("tool", "code"), "好了"])
    old = {"Body": part((0, 0, 0), (20, 10, 10), 2000.0), "Hook": part((0, 0, 10), (5, 3, 40), 300.0)}
    new = {"Body": part((0, 0, 0), (20, 10, 10), 2000.0), "Hook": part((0, 0, 10), (5, 3, 40), 150.0)}
    backend = FakeBackend([RunOutcome(good_result(new), {})])
    _, emitted = turn(model, backend, current_parts=old)
    ver = next(e for e in emitted if e["type"] == "version")
    assert ver["changes"]["modified"] == {"Hook": {"volume_pct": -50.0}} and ver["changes"]["unchanged"] == ["Body"]


def test_同一轮多次成功运行只留最后一个版本_变化清单相对本轮开始时的当前版本():
    model, _ = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    base = {"Body": part((0, 0, 0), (20, 10, 10), 1000.0)}
    first = {"Body": part((0, 0, 0), (20, 10, 10), 2000.0)}
    second = {"Body": part((0, 0, 0), (20, 10, 10), 3000.0)}
    backend = FakeBackend([RunOutcome(good_result(first), {}), RunOutcome(good_result(second), {})])
    result, emitted = turn(model, backend, current_parts=base)
    versions = [e for e in emitted if e["type"] == "version"]
    # 两次运行都落在同一个版本号上，第二次覆盖第一次
    assert result.versions == [1] and [v["version"] for v in versions] == [1, 1]
    assert [s["code"] for s in backend.saved] == ["b"]
    # 页面和库里的变化清单都是相对本轮开始时的 base，不是相对第一次运行
    assert versions[1]["changes"]["modified"] == {"Body": {"volume_pct": 200.0}}


def test_给模型看的变化清单仍然是相对上一次运行():
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    first = {"Body": part((0, 0, 0), (20, 10, 10), 2000.0)}
    second = {"Body": part((0, 0, 0), (20, 10, 10), 3000.0)}
    backend = FakeBackend([RunOutcome(good_result(first), {}), RunOutcome(good_result(second), {})])
    turn(model, backend)
    returns = [p.content for m in seen[-1]["messages"] if hasattr(m, "parts") for p in m.parts if p.part_kind == "tool-return"]
    # 第二次运行相对第一次体积 +50%；相对本轮开始（没有上一版）则是 first，所以出现 +50% 说明基准是上一次运行
    assert "体积 +50%" in returns[-1]


def test_超过运行次数上限_工具拒绝且不再执行():
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), ("tool", "c"), "结束"])
    backend = FakeBackend([RunOutcome(good_result(), {}), RunOutcome(good_result(), {})])
    result, emitted = turn(model, backend, max_runs=2)
    assert result.runs == 2 and len(backend.codes) == 2 and result.error is None
    assert [e["type"] for e in emitted].count("tool_start") == 2
    refusal = json.loads(next(p for m in seen[3]["messages"] if isinstance(m, ModelRequest) for p in reversed(m.parts) if isinstance(p, ToolReturnPart) and p.tool_call_id == "call3").content)
    assert refusal["ok"] is False and "不能再运行" in refusal["error"]


def test_节点任务失败_结束这一轮并保持原历史():
    model, _ = scripted_model([("tool", "a"), "不会到这里"])
    backend = FakeBackend([ModelCodeFailed("建模节点执行失败：任务执行超过 120 秒，已终止")])
    before = history_to_json([user_upload()])
    result, emitted = turn(model, backend, history_json=before)
    assert result.error == "建模节点执行失败：任务执行超过 120 秒，已终止"
    assert result.history_json == before and result.versions == []
    assert emitted[-1] == events.error(result.error)
    failed = next(e for e in emitted if e["type"] == "tool_result")
    assert failed["ok"] is False and failed["error"]["type"] == "NodeError"


def test_模型调用失败_给中文说明_不含地址和堆栈():
    from pydantic_ai.exceptions import ModelHTTPError

    async def stream(messages, info):
        raise ModelHTTPError(503, "kimi", body={"error": {"message": "overloaded https://secret.example/v1"}})
        yield ""

    result, emitted = turn(FunctionModel(stream_function=stream), FakeBackend([]), secrets=("https://secret.example/v1",))
    assert result.error and "503" in result.error and "secret.example" not in result.error
    assert emitted[-1]["type"] == "error" and "Traceback" not in emitted[-1]["message"]


def test_取消会向上传递():
    async def stream(messages, info):
        await asyncio.sleep(10)
        yield "x"

    async def go():
        task = asyncio.ensure_future(run_turn(model=FunctionModel(stream_function=stream), model_settings=None, backend=FakeBackend([]), emit=lambda e: None, text="hi", images=[]))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(go())


def test_多轮后历史里的图片不累积():
    model, _ = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    backend = FakeBackend([RunOutcome(good_result(), {"front": PNG, "iso": PNG}), RunOutcome(good_result(), {"front": PNG, "iso": PNG})])
    result, _ = turn(model, backend)
    stored = history_from_json(result.history_json)
    assert images_in(stored) == [b"IMG"]  # 只剩用户上传的原图
    assert "run_freecad" not in result.history_json  # 旧调用和返回都不留


# ---------------------------------------------------------------- 运行次数与收尾


def tool_returns(seen) -> list[dict[str, Any]]:
    """最后一次请求里看到的全部工具返回，按顺序解析成 dict。"""
    return [json.loads(p.content) for m in seen[-1]["messages"] if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart)]


def test_工具返回带剩余次数_最后一次附提醒():
    err = {"type": "ValueError", "message": "boom"}
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), ("tool", "c"), "好了"])
    backend = FakeBackend([RunOutcome(good_result(), {}), RunOutcome({"ok": False, "error": err, "stdout": ""}), RunOutcome(good_result(), {})])
    turn(model, backend, max_runs=3)
    first, second, third = tool_returns(seen)
    assert first["runs_left"] == 2 and "runs_hint" not in first
    assert second["ok"] is False and second["runs_left"] == 1 and "最后 1 次" in second["runs_hint"]  # 失败的运行也带
    assert third["runs_left"] == 0 and "已用完" in third["runs_hint"]


def test_次数用完后的拒绝写明已保存的版本():
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    turn(model, FakeBackend([RunOutcome(good_result(), {})]), max_runs=1)
    refusal = tool_returns(seen)[-1]
    assert refusal["ok"] is False and refusal["runs_left"] == 0 and "v1" in refusal["error"] and "可以直接下载" in refusal["error"]


def test_次数用完且没有成功_拒绝里说没有新版本():
    err = {"type": "ValueError", "message": "boom"}
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    turn(model, FakeBackend([RunOutcome({"ok": False, "error": err, "stdout": ""})]), max_runs=1)
    assert "没有生成新版本" in tool_returns(seen)[-1]["error"]


def test_次数用完_回复末尾追加固定说明_有版本():
    model, _ = scripted_model([("tool", "a"), ("tool", "b"), "暂时无法生成最终可下载模型。"])
    result, emitted = turn(model, FakeBackend([RunOutcome(good_result(), {}), RunOutcome(good_result(), {})]), max_runs=2)
    assert result.error is None
    assert result.text.startswith("暂时无法生成最终可下载模型。\n\n本轮已用完 2 次运行")
    assert "最新结果已保存为 v1，可以直接下载" in result.text
    # 页面在流里看到的文字和落库的回复一致
    assert "".join(e["delta"] for e in emitted if e["type"] == "text") == result.text


def test_次数用完_全部失败_说明当前版本没变():
    err = {"type": "ValueError", "message": "boom"}
    model, _ = scripted_model([("tool", "a"), "没改好"])
    result, _ = turn(model, FakeBackend([RunOutcome({"ok": False, "error": err, "stdout": ""})]), max_runs=1, current_version=3)
    assert result.versions == [] and "都没有成功" in result.text and "当前仍是 v3" in result.text


def test_次数没用完_不追加说明():
    model, _ = scripted_model([("tool", "a"), "建好了"])
    result, _ = turn(model, FakeBackend([RunOutcome(good_result(), {})]), max_runs=2)
    assert result.text == "建好了"


def test_模型请求超过上限_给出中文说明_不说成服务失败():
    from app.agent.runner import REQUEST_LIMIT

    model, seen = scripted_model([("tool", "a")])  # 一直调用工具，不肯结束
    result, emitted = turn(model, FakeBackend([RunOutcome(good_result(), {})]), max_runs=1)
    assert len(seen) == REQUEST_LIMIT
    assert result.error is not None and "Kimi" not in result.error
    assert f"请求次数达到上限（{REQUEST_LIMIT} 次）" in result.error and "v1" in result.error
    assert emitted[-1] == events.error(result.error)
    assert "本轮已用完" not in result.text  # 出错时不追加收尾说明


# ---------------------------------------------------------------- 静态拒绝不计入运行次数


def rejected(message: str = "不允许 import Draft。import 只能用于 FreeCAD、Part、math") -> RunOutcome:
    err = {"type": "ScriptRejected", "message": message, "where": {"line": 1, "source": "import Draft"}, "hint": "执行环境里直接可用的函数：box(...)"}
    return RunOutcome({"ok": False, "error": err, "stdout": ""})


def test_静态拒绝不占运行次数_模型有机会改对():
    """max_runs=2 时，两次静态拒绝之后仍有 2 次真正运行的机会，而不是被拒绝吃光。"""
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), ("tool", "c"), "好了"])
    backend = FakeBackend([rejected(), rejected(), RunOutcome(good_result(), {})])
    result, _ = turn(model, backend, max_runs=2)
    assert result.runs == 1 and result.versions == [1] and result.error is None
    first, second, third = tool_returns(seen)
    assert first["runs_left"] == 2 and "不计入运行次数" in first["note"]
    assert second["runs_left"] == 2 and third["runs_left"] == 1
    assert "note" not in third and "runs_hint" in third


def test_静态拒绝不占页面编号_节点目录名不重复():
    """页面上的“第 N 次”不能超过本轮上限，所以不计次的拒绝在结果里带标记，页面据此不显示编号。节点目录名用另一套计数，不能重复。"""
    model, _ = scripted_model([("tool", "a"), ("tool", "b"), ("tool", "c"), "好了"])
    backend = FakeBackend([rejected(), rejected(), RunOutcome(good_result(), {})])
    _, emitted = turn(model, backend, max_runs=2)
    results = [e for e in emitted if e["type"] == "tool_result"]
    assert [r["summary"].get("not_counted", False) for r in results] == [True, True, False]
    # 计入的运行编号从 1 起、不超过上限；不计次的那几次同样带着当时的编号，页面不显示它
    shown = [e["n"] for e, r in zip([e for e in emitted if e["type"] == "tool_start"], results, strict=True) if not r["summary"].get("not_counted")]
    assert shown == [1] and max(shown) <= 2
    assert backend.indexes == [1, 2, 3]  # 同名目录会让节点互相覆盖产物


def test_超过免费次数的静态拒绝按计入处理_页面显示编号():
    from app.agent.tools import MAX_FREE_REJECTIONS

    total = MAX_FREE_REJECTIONS + 1
    model, _ = scripted_model([("tool", f"c{i}") for i in range(total)] + ["放弃"])
    _, emitted = turn(model, FakeBackend([rejected() for _ in range(total)]), max_runs=5)
    results = [e for e in emitted if e["type"] == "tool_result"]
    assert [r["summary"].get("not_counted", False) for r in results] == [True] * MAX_FREE_REJECTIONS + [False]


def test_静态拒绝的免费次数有上限_之后照常计入():
    from app.agent.tools import MAX_FREE_REJECTIONS

    total = MAX_FREE_REJECTIONS + 2
    model, seen = scripted_model([("tool", f"c{i}") for i in range(total)] + ["放弃"])
    backend = FakeBackend([rejected() for _ in range(total)])
    result, _ = turn(model, backend, max_runs=2)
    # 前 MAX_FREE_REJECTIONS 次免费，之后两次各占一次，共执行 total 次、计入 2 次
    assert result.runs == 2 and len(backend.codes) == total
    returns = tool_returns(seen)
    assert "不计入运行次数" in returns[0]["note"]
    assert "照常计入" in returns[MAX_FREE_REJECTIONS]["note"]
    assert returns[MAX_FREE_REJECTIONS]["runs_left"] == 1 and returns[-1]["runs_left"] == 0


def test_只有静态拒绝才免费_代码运行出错照常计数():
    err = {"type": "NameError", "message": "name 'doc' is not defined"}
    model, seen = scripted_model([("tool", "a"), ("tool", "b"), "好了"])
    backend = FakeBackend([RunOutcome({"ok": False, "error": err, "stdout": ""}), RunOutcome(good_result(), {})])
    result, _ = turn(model, backend, max_runs=2)
    assert result.runs == 2
    first, _ = tool_returns(seen)
    assert first["runs_left"] == 1 and "note" not in first


def test_次数用完判断只看计入的运行():
    """用完 max_runs 次真正的运行后追加的固定说明，不受之前的静态拒绝影响。"""
    model, _ = scripted_model([("tool", "a"), ("tool", "b"), "收尾"])
    backend = FakeBackend([rejected(), RunOutcome(good_result(), {})])
    result, _ = turn(model, backend, max_runs=1)
    assert result.runs == 1 and result.versions == [1]
    assert "本轮已用完 1 次运行" in result.text

