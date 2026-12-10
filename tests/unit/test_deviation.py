"""模型轮廓与原图轮廓的逐高度对照（app/agent/deviation.py），以及它接进一轮对话的方式。全部用假对象，不碰节点和模型。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.agent import service
from app.agent.deviation import EXPECTED_ROWS, attach_deviation, deviation_text, row_match
from app.agent.tools import tool_payload
from app.config import Settings
from app.sandbox.client import KIND_SANDBOX, SandboxError
from app.services import node_jobs


def profile(segments: list[list[float]], width: float = 100.0) -> dict[str, Any]:
    """每一行都是同一组区间的轮廓。segments 是区间列表，例如 [[-10, 10]]。"""
    return per_row_profile([segments] * EXPECTED_ROWS, width)


def per_row_profile(rows: list[list[list[float]]], width: float = 100.0) -> dict[str, Any]:
    """每行各自一组区间。rows 的长度必须是 EXPECTED_ROWS。"""
    return {"overall": {"width": width, "height": 100.0}, "rows": [{"z": 100.0 - i * 4, "segments_x": list(s)} for i, s in enumerate(rows)]}


OVERALL = {"min": [-50.0, -5.0, 10.0], "max": [50.0, 5.0, 110.0], "size": [100.0, 10.0, 100.0]}  # 高 100 mm，所以 1 个相对单位 = 1 mm


# ---------------------------------------------------------------- row_match


def test_完全相同的行重合度为一():
    assert row_match([[-10, -2], [2, 10]], [[-10, -2], [2, 10]]) == 1.0


def test_两边这一行都没有轮廓算一致():
    assert row_match([], []) == 1.0


def test_只有一边有轮廓重合度为零():
    assert row_match([[0, 10]], []) == 0.0 and row_match([], [[0, 10]]) == 0.0


def test_部分重叠按交集除以并集():
    # 交集 5，并集 15
    assert row_match([[0, 10]], [[5, 15]]) == pytest.approx(1 / 3)


def test_多段区间交错时的交集():
    assert row_match([[0, 4], [6, 10]], [[2, 8]]) == pytest.approx(4 / 10)  # 交集 2+2，并集 8+6-4=10


# ---------------------------------------------------------------- deviation_text：三级反馈


def rows_with(bad_rows: dict[int, list[list[float]]], base: list[list[float]] | None = None) -> dict[str, Any]:
    """整体宽度不变（都是 100），只让指定的几行换成别的区间。"""
    base = base or [[-50.0, 50.0]]
    return per_row_profile([bad_rows.get(i, base) for i in range(EXPECTED_ROWS)])


def test_第一级_整体宽高比偏离超过阈值时只报整体_不列逐行():
    text = deviation_text(profile([[-30, 30]], width=100), profile([[-30, 30]], width=140), OVERALL)
    assert "你的模型比原图偏宽 40%" in text and "这次不给逐个高度的对照" in text
    assert "整体宽度（X 向）应约为 100 mm，现在约 140 mm" in text  # 高度 100 mm，宽高比 1.00 -> 100 mm
    assert "z=" not in text  # 不列逐行


def test_第一级_偏窄的方向和目标宽度():
    text = deviation_text(profile([[-30, 30]], width=150), profile([[-30, 30]], width=100), {**OVERALL, "size": [100.0, 10.0, 60.0]})
    assert "偏窄 33%" in text
    assert "应约为 90 mm，现在约 60 mm" in text  # 模型高 60 mm：原图宽高比 1.5 -> 90 mm；模型 1.0 -> 60 mm


@pytest.mark.parametrize("model_width, gated", [(100, False), (114.9, False), (115.1, True), (85.1, False), (84.9, True)])
def test_第一级的阈值边界是百分之十五(model_width, gated):
    text = deviation_text(profile([[-50, 50]], width=100), profile([[-50, 50]], width=model_width), OVERALL)
    assert ("这次不给逐个高度的对照" in text) is gated


def test_第二级_宽高比对上后列出最对不上的行_坐标换成毫米():
    ref = profile([[-30.0, 30.0]])
    # 13 行错位到完全不重合（重合 0），12 行一致：平均 0.48，低于一致线；13 行都低于 0.5
    rows = [[[40.0, 50.0]] if i < 13 else [[-30.0, 30.0]] for i in range(EXPECTED_ROWS)]
    rows[24] = [[-30.0, 30.0]]
    model = per_row_profile(rows, width=100.0)
    text = deviation_text(ref, model, {"min": [100.0, 0, 50.0], "max": [200.0, 10.0, 150.0], "size": [100.0, 10.0, 100.0]})
    assert "平均重合约 48%" in text and "其中 13 个对不上" in text and "坐标已换成你代码里的 mm" in text
    # 整体水平中心是 150：原图 [-30,30] -> [120.0, 180.0]；模型的错位行 [40,50] -> [190.0, 200.0]
    assert "原图轮廓 x∈[120.0, 180.0]" in text and "你的模型 x∈[190.0, 200.0]" in text
    assert "z=" in text and "不给逐个高度" not in text


def test_第二级_按重合度排序后只列最差的几行_再按从高到低排():
    ref = profile([[-10.0, 10.0]])
    model_rows = [[[-10.0, 10.0]] for _ in range(EXPECTED_ROWS)]
    for i in range(10):  # 10 行对不上，错位越来越大；宽度要保持不变才不会被第一级拦住
        model_rows[i] = [[-10.0 + 2.0 * (i + 1), 10.0 + 2.0 * (i + 1)]]
    model_rows[24] = [[-50.0, 50.0]]  # 把整体宽度撑回去，避免第一级触发
    model = per_row_profile(model_rows, width=100.0)
    text = deviation_text(ref, model, OVERALL)
    listed = [line for line in text.split("\n") if line.startswith("  z=")]
    assert len(listed) == 6 and "下面只列最不一致的 6 个" in text
    heights = [float(line.split("z=")[1].split("：")[0]) for line in listed]
    assert heights == sorted(heights, reverse=True)


def test_第二级_没有哪行特别差时不逐行列出():
    # 每一行都只重合约 65%：低于一致线 75%，但没有一行低于 50%
    ref = profile([[0.0, 100.0]])
    model = profile([[-30.0, 70.0]])  # 交集 70，并集 130 -> 约 0.54，再靠近一点
    model = profile([[-20.0, 80.0]])  # 交集 80，并集 120 -> 0.667
    text = deviation_text(ref, model, OVERALL)
    assert "没有哪个高度特别对不上" in text and "z=" not in text and "平均重合约 67%" in text


def test_第三级_平均重合达到阈值时说轮廓基本一致():
    text = deviation_text(profile([[-20, 20]]), profile([[-20, 20]]), OVERALL)
    assert "轮廓基本一致，不需要再为轮廓调整" in text and "平均重合约 100%" in text and "z=" not in text


@pytest.mark.parametrize("shift, consistent", [(5.0, True), (30.0, False)])
def test_一致线是平均重合度零点七五(shift, consistent):
    # 区间长 100，平移 shift：重合度 = (100 - shift) / (100 + shift)，5 -> 0.905，30 -> 0.538
    text = deviation_text(profile([[0.0, 100.0]]), profile([[shift, 100.0 + shift]]), OVERALL)
    assert ("轮廓基本一致" in text) is consistent


def test_没有轮廓的行写没有():
    ref = profile([[-10.0, 10.0]])
    model_rows = [[[-10.0, 10.0]] for _ in range(EXPECTED_ROWS)]
    for i in range(10):  # 前 10 行模型什么都没有，其余一致：平均重合 0.6，且这 10 行都是 0
        model_rows[i] = []
    model_rows[24] = [[-50.0, 50.0]]
    text = deviation_text(ref, per_row_profile(model_rows, width=100.0), OVERALL)
    assert "你的模型 x∈没有" in text


def test_每一级的说明里都写明只比正视轮廓():
    gated = deviation_text(profile([[-10, 10]], width=100), profile([[-10, 10]], width=200), OVERALL)
    rows = deviation_text(profile([[0.0, 100.0]]), profile([[30.0, 130.0]]), OVERALL)
    good = deviation_text(profile([[-10, 10]]), profile([[-10, 10]]), OVERALL)
    for text in (gated, rows, good):
        assert "只比正视轮廓" in text and "以图为准" in text


def test_文字里没有乱码():
    for width in (100, 200):
        assert "\ufffd" not in deviation_text(profile([[-10, 10]], width=100), profile([[-10, 10]], width=width), OVERALL)


@pytest.mark.parametrize(
    "bad",
    [
        {"overall": {"width": 1}, "rows": []},
        {"overall": {"width": 1}, "rows": [{"z": 1, "segments_x": []}] * 3},  # 行数不对
        {"overall": {}, "rows": [{"z": 1, "segments_x": []}] * EXPECTED_ROWS},
        {"rows": [{"z": 1, "segments_x": [["a", "b"]]}] * EXPECTED_ROWS, "overall": {"width": 1}},
    ],
)
def test_结构不对时抛异常(bad):
    with pytest.raises((KeyError, TypeError, ValueError)):
        deviation_text(profile([[-10, 10]]), bad, OVERALL)


def test_模型高度不是正数时抛异常():
    with pytest.raises(ValueError):
        deviation_text(profile([[-10, 10]]), profile([[-10, 10]]), {"min": [0, 0, 5.0], "max": [1, 1, 5.0], "size": [1, 1, 0.0]})



# ---------------------------------------------------------------- attach_deviation


def good() -> dict[str, Any]:
    return {"ok": True, "overall": OVERALL, "profile": profile([[-30, 30]])}


def test_写入对照文字并去掉_profile():
    result = good()
    attach_deviation(result, profile([[-10, 10]]))
    assert "deviation" in result and "profile" not in result


@pytest.mark.parametrize("ref", [None, {}])
def test_没有原图轮廓时不写对照(ref):
    result = good()
    attach_deviation(result, ref)
    assert "deviation" not in result and "profile" not in result


def test_节点没有给_profile_时不写对照():
    result = {"ok": True, "overall": OVERALL}
    attach_deviation(result, profile([[-10, 10]]))
    assert "deviation" not in result


def test_运行失败的结果不写对照():
    result = {**good(), "ok": False}
    attach_deviation(result, profile([[-10, 10]]))
    assert "deviation" not in result


def test_结构异常时静默跳过_不抛异常():
    result = good()
    result["profile"] = {"overall": {"width": 1}, "rows": []}
    attach_deviation(result, profile([[-10, 10]]))
    assert "deviation" not in result


def test_缺少_overall_时静默跳过():
    result = good()
    del result["overall"]
    attach_deviation(result, profile([[-10, 10]]))
    assert "deviation" not in result


# ---------------------------------------------------------------- 返回给模型的内容


def base_result() -> dict[str, Any]:
    return {"ok": True, "parts": {}, "connectivity": {"groups": [], "isolated": []}, "exports": {}, "stdout": ""}


def test_工具返回里带对照文字():
    payload = tool_payload({**base_result(), "deviation": "对照文字"}, {"first": True, "added": [], "removed": [], "renamed": [], "modified": {}, "unchanged": []}, 1)
    assert payload["compare_with_original"] == "对照文字"


def test_没有对照时工具返回里没有这个键():
    payload = tool_payload(base_result(), {"first": True, "added": [], "removed": [], "renamed": [], "modified": {}, "unchanged": []}, 1)
    assert "compare_with_original" not in payload


# ---------------------------------------------------------------- 配置开关


@pytest.mark.parametrize("raw, expected", [("enabled", True), (" Enabled ", True), ("", False), ("true", False), ("1", False)])
def test_开关只认_enabled(raw, expected):
    assert Settings.model_construct(aicad_deviation_feedback=raw).deviation_feedback_enabled is expected


def test_开关默认关闭():
    assert Settings().deviation_feedback_enabled is False


# ---------------------------------------------------------------- reference_profile


def backend() -> Any:
    return SimpleNamespace(client=object(), data_root="/data", turn_id="turn-1")


def run(coro):
    return asyncio.run(coro)


def patch_measure(monkeypatch, reply: Any) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    async def fake(client, data_root, image, **kw):
        seen.append({"image": image, **kw})
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(node_jobs, "measure_image", fake)
    return seen


def test_量出原图轮廓并要求节点量_profile(monkeypatch):
    p = profile([[-10, 10]])
    seen = patch_measure(monkeypatch, {"ok": True, "profile": p})
    assert run(service.reference_profile(backend(), b"IMG", session_id="s", turn_id="t")) == p
    assert seen == [{"image": b"IMG", "profile": True}]


def test_图不满足前提返回_None并记日志(monkeypatch, caplog):
    patch_measure(monkeypatch, {"ok": False, "reason": "不是线稿：中间调占 0.71"})
    with caplog.at_level("INFO", logger="app.agent.service"):
        assert run(service.reference_profile(backend(), b"IMG", session_id="s", turn_id="t")) is None
    assert "轮廓对照跳过" in caplog.text and "不是线稿" in caplog.text


def test_节点代码没更新时返回的是_measurement_按没有对照处理(monkeypatch, caplog):
    patch_measure(monkeypatch, {"ok": True, "measurement": {"overall": {}}})
    with caplog.at_level("WARNING", logger="app.agent.service"):
        assert run(service.reference_profile(backend(), b"IMG", session_id="s", turn_id="t")) is None
    assert "节点代码可能还没更新" in caplog.text


@pytest.mark.parametrize(
    "failure",
    [node_jobs.ScriptRunFailed("未知的工具"), SandboxError("连不上", kind=KIND_SANDBOX), OSError("x"), ValueError("x")],
)
def test_量图失败一律返回_None_不让这一轮失败(monkeypatch, failure):
    patch_measure(monkeypatch, failure)
    assert run(service.reference_profile(backend(), b"IMG", session_id="s", turn_id="t")) is None


def test_节点返回的轮廓结构异常也返回_None(monkeypatch):
    patch_measure(monkeypatch, {"ok": True, "profile": {"overall": {"width": 1}, "rows": []}})
    assert run(service.reference_profile(backend(), b"IMG", session_id="s", turn_id="t")) is None


def test_取消不被吞掉(monkeypatch):
    patch_measure(monkeypatch, asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        run(service.reference_profile(backend(), b"IMG", session_id="s", turn_id="t"))


# ---------------------------------------------------------------- NodeBackend.run 接入


class FakeClient:
    pass


def make_backend(ref_profile: dict[str, Any] | None) -> service.NodeBackend:
    return service.NodeBackend(
        client=FakeClient(), data_root="/data", storage=None, versions=None, session_id="sess-1", turn_id="turn-0123456789abcdef", ref_profile=ref_profile
    )


def patch_node(monkeypatch, result: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_run_script(client, data_root, code, document, views=("front", "iso"), **kw):
        calls.append(kw)
        return dict(result)

    async def fake_fetch(client, data_root, document, res, **kw):
        return {}, {}

    monkeypatch.setattr(node_jobs, "run_script", fake_run_script)
    monkeypatch.setattr(node_jobs, "fetch_script_files", fake_fetch)
    return calls


def test_有原图轮廓时运行带_profile_并写入对照(monkeypatch):
    calls = patch_node(monkeypatch, good())
    outcome = run(make_backend(profile([[-10, 10]])).run("code", 1))
    assert calls[0]["profile"] is True
    assert "deviation" in outcome.result and "profile" not in outcome.result


def test_没有原图轮廓时运行不带_profile(monkeypatch):
    calls = patch_node(monkeypatch, good())
    outcome = run(make_backend(None).run("code", 1))
    assert calls[0]["profile"] is False
    assert "deviation" not in outcome.result


def test_运行失败时不对照也不报错(monkeypatch):
    patch_node(monkeypatch, {"ok": False, "error": {"type": "ValueError", "message": "x"}, "stdout": ""})
    outcome = run(make_backend(profile([[-10, 10]])).run("code", 1))
    assert outcome.result["ok"] is False and "deviation" not in outcome.result
