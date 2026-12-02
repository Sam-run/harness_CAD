"""规划兜底：Scene 尺寸补齐、装配约束过滤。"""

from __future__ import annotations

import copy

from app.services.plan_fallbacks import (
    DEFAULT_BLADE_COUNT,
    fill_scene_defaults,
    filter_assembly_constraints,
)


def _scene() -> dict:
    return {
        "machine_type": "turbofan_engine_cutaway",
        "components": [
            {"id": "FanBlade", "name": "风扇叶片", "geometry_type": "blade", "count": 1},
            {"id": "Shaft", "name": "中心轴", "geometry_type": "cylinder"},
        ],
        "dimensions": [
            {"component_id": "assembly", "name": "fan_diameter", "value": 0, "unit": "mm", "source": "unknown", "confidence": 0},
            {"component_id": "Shaft", "name": "diameter", "value": 0, "unit": "mm", "source": "unknown", "confidence": 0},
            {"component_id": "Nacelle", "name": "window_angle", "value": 150, "unit": "deg", "source": "estimated", "confidence": 0.25},
            {"component_id": "Shaft", "name": "length", "value": 180, "unit": "mm", "source": "image_label", "confidence": 0.9},
        ],
        "relations": [],
        "assumptions": [],
        "unknowns": [],
    }


def test_unknown_mm_dimensions_become_positive_estimates() -> None:
    scene = _scene()
    filled, notes = fill_scene_defaults(scene)

    fan = next(d for d in filled["dimensions"] if d["name"] == "fan_diameter")
    shaft = next(d for d in filled["dimensions"] if d["name"] == "diameter")
    assert fan["value"] > 0 and fan["source"] == "estimated"
    assert shaft["value"] > 0 and shaft["source"] == "estimated"
    assert any("估算值" in n for n in notes)


def test_known_and_angle_dimensions_are_untouched() -> None:
    scene = _scene()
    filled, _ = fill_scene_defaults(scene)

    length = next(d for d in filled["dimensions"] if d["name"] == "length")
    angle = next(d for d in filled["dimensions"] if d["name"] == "window_angle")
    assert length["value"] == 180 and length["source"] == "image_label"
    assert angle["value"] == 150


def test_blade_count_below_two_is_filled() -> None:
    filled, notes = fill_scene_defaults(_scene())

    blade = next(c for c in filled["components"] if c["id"] == "FanBlade")
    assert blade["count"] == DEFAULT_BLADE_COUNT
    assert any("FanBlade" in n for n in notes)


def test_fill_does_not_mutate_input() -> None:
    scene = _scene()
    before = copy.deepcopy(scene)
    fill_scene_defaults(scene)
    assert scene == before


def test_contains_relation_is_dropped_from_constraints() -> None:
    plan = {
        "assembly_constraints": [
            {"type": "contains", "components": ["Nacelle", "Shaft"]},
            {"type": "coaxial", "components": ["Shaft", "Nacelle"], "axis": "Z"},
            {"type": "fixed", "components": ["Shaft"]},
        ]
    }
    out, notes = filter_assembly_constraints(plan)

    kinds = [c["type"] for c in out["assembly_constraints"]]
    assert kinds == ["coaxial"]
    assert "axis" not in out["assembly_constraints"][0]
    assert any("contains" in n for n in notes)
    assert any("axis" in n for n in notes)


def test_all_invalid_constraints_removes_the_key() -> None:
    plan = {"assembly_constraints": [{"type": "connected", "components": ["A", "B"]}]}
    out, _ = filter_assembly_constraints(plan)
    assert "assembly_constraints" not in out


def test_plan_without_constraints_is_unchanged() -> None:
    plan = {"steps": []}
    out, notes = filter_assembly_constraints(plan)
    assert out == plan and notes == []
