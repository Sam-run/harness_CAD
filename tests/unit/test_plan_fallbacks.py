"""plan_fallbacks 的单元测试：每次建模使用唯一的文档名，避免覆盖节点上已有的 FCStd。"""

from __future__ import annotations

import copy

from app.services.plan_fallbacks import (
    DEFAULT_BLADE_COUNT,
    FAN_ROTOR_DEFAULT_DIMENSION_MM,
    fill_scene_defaults,
    with_unique_document,
)


def _plan(name: str = "Turbo") -> dict:
    return {
        "steps": [
            {"step_id": "S1", "tool": "cad_create_document", "arguments": {"document": name}},
            {"step_id": "S2", "tool": "cad_create_primitive", "arguments": {"document": name, "component_name": "A"}},
            {"step_id": "S3", "tool": "cad_export", "arguments": {"document": name, "formats": ["FCStd"]}},
        ]
    }


def test_所有步骤使用同一个新文档名() -> None:
    out, name = with_unique_document(_plan())
    documents = {s["arguments"]["document"] for s in out["steps"]}
    assert documents == {name}


def test_新名字以原名开头并带随机后缀() -> None:
    _, name = with_unique_document(_plan("Turbo"))
    assert name.startswith("Turbo_")
    assert len(name) == len("Turbo_") + 8


def test_两次调用得到不同的名字() -> None:
    _, first = with_unique_document(_plan())
    _, second = with_unique_document(_plan())
    assert first != second


def test_原计划不被修改() -> None:
    plan = _plan("Turbo")
    snapshot = copy.deepcopy(plan)
    with_unique_document(plan)
    assert plan == snapshot


def test_原名不合法或缺失时使用默认名() -> None:
    _, name = with_unique_document({"steps": [{"tool": "cad_create_document", "arguments": {"document": "../bad"}}]})
    assert name.startswith("Model_")


def test_原名超长时截断到64字符以内() -> None:
    _, name = with_unique_document(_plan("A" * 60))
    assert len(name) <= 64
    assert name.endswith(tuple("0123456789abcdef"))


def _dim(component_id: str, name: str, value: float, source: str = "unknown", unit: str = "mm") -> dict:
    return {"component_id": component_id, "name": name, "value": value, "unit": unit, "source": source, "confidence": 0.2}


def _scene(machine_type: str, dimensions: list[dict], components: list[dict] | None = None) -> dict:
    return {"machine_type": machine_type, "components": components or [], "dimensions": dimensions, "relations": []}


def test_风扇转子的零值长度补成默认估算值() -> None:
    scene = _scene("axial_fan_rotor", [_dim("assembly", "fan_diameter", 0), _dim("Hub", "diameter", 0, "estimated")])
    out, notes = fill_scene_defaults(scene)
    values = {(d["component_id"], d["name"]): d for d in out["dimensions"]}
    assert values[("assembly", "fan_diameter")]["value"] == FAN_ROTOR_DEFAULT_DIMENSION_MM["fan_diameter"]
    assert values[("Hub", "diameter")]["value"] == FAN_ROTOR_DEFAULT_DIMENSION_MM["hub_diameter"]
    assert all(d["source"] == "estimated" for d in out["dimensions"])
    assert len(notes) == 2


def test_非风扇机型的尺寸不按风扇默认值补() -> None:
    # 整机外径、主体直径都不能被补成风扇的 300、90 mm
    scene = _scene("turbojet_engine", [_dim("assembly", "overall_diameter", 0), _dim("Hub", "diameter", 0)])
    out, notes = fill_scene_defaults(scene)
    assert [d["value"] for d in out["dimensions"]] == [0, 0]
    assert [d["source"] for d in out["dimensions"]] == ["unknown", "unknown"]
    assert notes == []


def test_叶片数量无效时补默认值_与机型无关() -> None:
    scene = _scene("turbojet_engine", [], [{"id": "FanBlade", "name": "风扇叶片", "geometry_type": "blade"}])
    out, notes = fill_scene_defaults(scene)
    assert out["components"][0]["count"] == DEFAULT_BLADE_COUNT
    assert len(notes) == 1


def test_已有有效叶片数量时不改() -> None:
    scene = _scene("turbojet_engine", [], [{"id": "FanBlade", "name": "叶片", "geometry_type": "blade", "count": 18}])
    out, notes = fill_scene_defaults(scene)
    assert out["components"][0]["count"] == 18
    assert notes == []


def test_补默认值不修改原_scene() -> None:
    scene = _scene("axial_fan_rotor", [_dim("assembly", "fan_diameter", 0)])
    snapshot = copy.deepcopy(scene)
    fill_scene_defaults(scene)
    assert scene == snapshot
