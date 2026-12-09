"""量图文字的拼装（app/agent/measure.py）和接入一轮对话（app/agent/service.py）。全部用假对象。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.agent import service
from app.agent.measure import measurement_text
from app.config import Settings
from app.sandbox.client import KIND_SANDBOX, SandboxError
from app.services import node_jobs

MEASUREMENT = {
    "units_per_px": 0.13,
    "overall": {"width": 150.5, "height": 100.0},
    "bodies": [
        {"side": "左", "x": [-75.2, -1.5], "z": [0.0, 100.0], "profile": [{"z": 100.0, "segments_x": [[-30.0, -25.5]]}, {"z": 50.0, "segments_x": [[-63.0, -39.0], [-10.5, -1.5]]}]},
        {"side": "右", "x": [1.5, 75.2], "z": [0.0, 100.0], "profile": [{"z": 100.0, "segments_x": [[25.5, 30.0]]}]},
    ],
}


def test_文字用相对单位_要求模型先估整体高度再换算():
    text = measurement_text(MEASUREMENT)
    assert "整体从最低点到最高点是 100 单位" in text and "整体宽 150.5 单位" in text
    assert "H / 100" in text and "不要把这些数字直接当毫米" in text
    assert "mm 换算" not in text.split("再把")[0]  # 没有替模型假定一个整体高度


def test_文字含两侧各高度的区间():
    text = measurement_text(MEASUREMENT)
    assert "左侧：x 从 -75.2 到 -1.5" in text and "右侧：x 从 1.5 到 75.2" in text
    assert "x∈[-63.0,-39.0]、x∈[-10.5,-1.5]" in text


@pytest.mark.parametrize("bad", [{}, {"overall": {}, "bodies": []}, {"overall": {"width": 1, "height": 100}, "bodies": [{"side": "左"}]}])
def test_结构不对时抛异常_由调用方当作没有量图(bad):
    with pytest.raises((KeyError, TypeError, ValueError, IndexError)):
        measurement_text(bad)


# ---------------------------------------------------------------- measure_note


def backend() -> Any:
    return SimpleNamespace(client=object(), data_root="/data", turn_id="turn-1")


def run(coro):
    return asyncio.run(coro)


def patch_measure(monkeypatch, reply: Any) -> list[bytes]:
    seen: list[bytes] = []

    async def fake(client, data_root, image, **kw):
        seen.append(image)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(node_jobs, "measure_image", fake)
    return seen


def test_量图成功返回文字(monkeypatch):
    seen = patch_measure(monkeypatch, {"ok": True, "measurement": MEASUREMENT})
    text = run(service.measure_note(backend(), b"IMG", session_id="s", turn_id="t"))
    assert "程序自动量图" in text and seen == [b"IMG"]


def test_图不满足前提返回空串并记日志(monkeypatch, caplog):
    patch_measure(monkeypatch, {"ok": False, "reason": "不是线稿：中间调占 0.71"})
    with caplog.at_level("INFO", logger="app.agent.service"):
        assert run(service.measure_note(backend(), b"IMG", session_id="s", turn_id="t")) == ""
    assert "量图跳过" in caplog.text and "不是线稿" in caplog.text


@pytest.mark.parametrize(
    "failure",
    [node_jobs.ScriptRunFailed("未知的工具：cad_measure_image"), SandboxError("连不上", kind=KIND_SANDBOX), OSError("x"), ValueError("x")],
)
def test_量图失败一律返回空串_不让这一轮失败(monkeypatch, failure):
    patch_measure(monkeypatch, failure)
    assert run(service.measure_note(backend(), b"IMG", session_id="s", turn_id="t")) == ""


def test_节点返回的结构异常也返回空串(monkeypatch):
    patch_measure(monkeypatch, {"ok": True, "measurement": {"overall": {}}})
    assert run(service.measure_note(backend(), b"IMG", session_id="s", turn_id="t")) == ""


def test_取消不被吞掉(monkeypatch):
    patch_measure(monkeypatch, asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        run(service.measure_note(backend(), b"IMG", session_id="s", turn_id="t"))


# ---------------------------------------------------------------- 配置开关


@pytest.mark.parametrize("raw,expected", [("", False), ("disabled", False), ("true", False), ("enabled", True), ("  ENABLED ", True)])
def test_开关只认_enabled(raw, expected):
    assert Settings.model_construct(aicad_measure_image=raw).measure_image_enabled is expected
