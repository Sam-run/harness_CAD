"""任务 A：unknown 尺寸占比过高时，让模型重估；最后一次尝试放行，不让分析整体失败。"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from app.contracts import check_scene
from app.contracts.checks import (
    MAX_UNKNOWN_RATIO,
    MIN_DIMS_FOR_UNKNOWN_RATIO,
    unknown_ratio_error,
)
from app.llm.agents import analyze_scene
from tests.unit.test_llm import FakeGateway, gateway_for, make_settings, ok, run, sleeps  # noqa: F401


def _scene(sources: list[str]) -> dict[str, Any]:
    """按给定的来源列表造一个场景：每项尺寸一个 Part 上的一个参数。"""
    components = [{"id": f"P{i}", "name": f"部件{i}", "geometry_type": "box"} for i in range(len(sources))]
    dimensions = [
        {
            "component_id": f"P{i}",
            "name": "length",
            "value": 0 if source == "unknown" else 100 + i,
            "unit": "mm",
            "source": source,
            "confidence": 0 if source == "unknown" else 0.4,
        }
        for i, source in enumerate(sources)
    ]
    return {
        "machine_type": "umbrella_gutter",
        "components": components,
        "dimensions": dimensions,
        "relations": [],
        "assumptions": [],
        "unknowns": [],
    }


MOSTLY_UNKNOWN = ["unknown"] * 5 + ["estimated"]
MOSTLY_ESTIMATED = ["estimated"] * 5 + ["unknown"]


def test_unknown占比超限时给出修正说明() -> None:
    message = unknown_ratio_error(_scene(MOSTLY_UNKNOWN))
    assert message is not None
    assert "5/6" in message
    assert "P0.length" in message
    assert "estimated" in message


def test_unknown占比刚好等于上限时不报() -> None:
    sources = ["unknown"] * 3 + ["estimated"] * 3
    assert 3 / 6 == MAX_UNKNOWN_RATIO
    assert unknown_ratio_error(_scene(sources)) is None


def test_尺寸太少时不检查占比() -> None:
    assert len(["unknown"] * 4) < MIN_DIMS_FOR_UNKNOWN_RATIO
    assert unknown_ratio_error(_scene(["unknown"] * 4)) is None


def test_修正说明最多列出八项并写明总数() -> None:
    message = unknown_ratio_error(_scene(["unknown"] * 12))
    assert message is not None
    assert "12/12" in message
    assert "等 12 项" in message
    assert "P7.length" in message
    assert "P8.length" not in message


def test_check_scene默认放行且可以要求更严() -> None:
    scene = _scene(MOSTLY_UNKNOWN)
    assert check_scene(scene)["errors"] == []
    strict = check_scene(scene, allow_many_unknown=False)
    assert strict["scene"] is None
    assert any("5/6" in e for e in strict["errors"])


def test_严格检查只在其他校验都通过时才追加占比错误() -> None:
    scene = _scene(MOSTLY_UNKNOWN)
    scene["relations"] = [{"type": "coaxial", "from": "P0", "to": "Missing"}]
    errors = check_scene(scene, allow_many_unknown=False)["errors"]
    assert any("Missing" in e for e in errors)
    assert not any("5/6" in e for e in errors)


def test_第一次unknown太多时重试并采用第二次(gateway_for, sleeps):  # noqa: F811
    gateway = FakeGateway(ok(json.dumps(_scene(MOSTLY_UNKNOWN))), ok(json.dumps(_scene(MOSTLY_ESTIMATED))))
    gateway_for(gateway)
    result = run(analyze_scene(request="做一个接水装置", settings=make_settings()))
    assert result.attempts == 2
    assert sum(d["source"] == "unknown" for d in result.value["dimensions"]) == 1
    retry_text = json.dumps(gateway.bodies()[1]["messages"], ensure_ascii=False)
    assert "5/6" in retry_text


def test_两次都太多unknown时最后一次放行而不是失败(gateway_for, sleeps):  # noqa: F811
    bad = _scene(MOSTLY_UNKNOWN)
    gateway = FakeGateway(ok(json.dumps(bad)), ok(json.dumps(copy.deepcopy(bad))))
    gateway_for(gateway)
    result = run(analyze_scene(request="做一个接水装置", settings=make_settings()))
    assert result.attempts == 2
    assert sum(d["source"] == "unknown" for d in result.value["dimensions"]) == 5


def test_占比正常时只调用一次(gateway_for, sleeps):  # noqa: F811
    gateway = FakeGateway(ok(json.dumps(_scene(MOSTLY_ESTIMATED))))
    gateway_for(gateway)
    result = run(analyze_scene(request="做一个接水装置", settings=make_settings()))
    assert result.attempts == 1


@pytest.mark.parametrize("name", ["scene.md"])
def test_提示词要求优先给估算值而不是unknown(name: str) -> None:
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "prompts" / name).read_text(encoding="utf-8")
    assert "不要因为没有把握就整批标 `unknown`" in text
    assert "先估整体包络" in text
