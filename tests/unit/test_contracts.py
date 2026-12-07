"""Contract checks. Ports tests/js/contracts.test.js and the contract-level cases of tests/js/regression.test.js.

The FreeCAD-based cases in regression.test.js need a local FreeCAD and are not ported here.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from app.contracts import (
    apply_confirmations,
    check_plan,
    check_repair,
    check_scene,
    component_names_by_id,
    expected_part_solids,
    expected_solids,
    normalize_plan,
    pending_confirmations,
    plan_facts,
    validate,
)
from app.contracts.checks import _confirmed_outer_diameter
from app.contracts.jsfmt import js_json, js_number, js_str, object_is

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "mini_engine_plan.json"

REQUEST = "根据图片创建一个轴流风扇转子：风扇直径 1800 mm，轮毂直径 500 mm，叶片数量 24，叶片扭转角 25°"


def dim(component_id, name, value, unit, source="user_input", confidence=1):
    return {"component_id": component_id, "name": name, "value": value, "unit": unit, "source": source, "confidence": confidence}


def good_scene():
    return {
        "machine_type": "axial_fan_rotor",
        "components": [
            {"id": "Hub", "name": "轮毂", "geometry_type": "cylinder"},
            {"id": "Shaft", "name": "主轴", "geometry_type": "cylinder"},
            {"id": "Blade", "name": "叶片", "geometry_type": "blade", "count": 24},
        ],
        "dimensions": [
            dim("assembly", "fan_diameter", 1800, "mm"),
            dim("Hub", "diameter", 500, "mm"),
            dim("Blade", "count", 24, "count"),
            dim("Blade", "twist_angle", 25, "deg"),
            dim("Shaft", "diameter", 120, "mm", "estimated", 0.4),
        ],
        "relations": [
            {"type": "coaxial", "from": "Hub", "to": "Shaft"},
            {"type": "pattern_of", "from": "Blade", "to": "Hub"},
        ],
        "assumptions": ["主轴直径按轮毂比例估算"],
        "unknowns": ["叶片弦长"],
    }


def good_plan():
    return {
        "plan_id": "p1",
        "machine_type": "axial_fan_rotor",
        "units": "mm",
        "parameters": {"fan_diameter": 1800},
        "steps": [
            {"step_id": "s1", "tool": "cad_create_document", "arguments": {"document": "FanRotor"}},
            {
                "step_id": "s2",
                "tool": "cad_create_primitive",
                "arguments": {
                    "document": "FanRotor",
                    "component_name": "Hub",
                    "primitive_type": "cylinder",
                    "parameters": {"radius": 250, "height": 120},
                },
                "depends_on": ["s1"],
            },
            {"step_id": "s3", "tool": "cad_validate", "arguments": {"document": "FanRotor"}, "depends_on": ["s2"]},
            {
                "step_id": "s4",
                "tool": "cad_export",
                "arguments": {"document": "FanRotor", "formats": ["FCStd", "STEP", "STL"]},
                "depends_on": ["s3"],
            },
        ],
        "validation": {"expect_solids": 1},
        "exports": ["FCStd", "STEP", "STL"],
    }


def sample_plan():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def step_of(plan, step_id):
    return next(s for s in plan["steps"] if s["step_id"] == step_id)


# ---------------------------------------------------------------- scene (contracts.test.js)


def test_valid_fan_scene_passes():
    result = check_scene(good_scene(), REQUEST)
    assert result["errors"] == []
    assert len(result["scene"]["components"]) == 3


def test_missing_required_field_is_rejected_with_path():
    bad = good_scene()
    del bad["unknowns"]
    errors = check_scene(bad, REQUEST)["errors"]
    assert any("unknowns" in e for e in errors)


def test_unknown_field_is_rejected():
    bad = good_scene()
    bad["components"][0]["script"] = "import os"
    errors = check_scene(bad, REQUEST)["errors"]
    assert any("script" in e for e in errors)


@pytest.mark.parametrize("value", [-5, 0, 1e7])
def test_invalid_length_is_rejected(value):
    bad = good_scene()
    bad["dimensions"][1] = dim("Hub", "diameter", value, "mm")
    assert check_scene(bad, f"轮毂直径 {value}")["errors"]


def test_blade_count_must_be_integer_from_1_to_1000():
    bad = good_scene()
    bad["dimensions"][2] = dim("Blade", "count", 24.5, "count")
    assert check_scene(bad, "叶片数量 24.5")["errors"]


def test_hub_not_smaller_than_fan_is_rejected():
    bad = good_scene()
    bad["dimensions"][1] = dim("Hub", "diameter", 2000, "mm")
    errors = check_scene(bad, "风扇直径 1800 轮毂直径 2000")["errors"]
    assert any("轮毂直径" in e for e in errors)


def test_user_input_not_in_request_is_downgraded_to_estimated():
    sneaky = good_scene()
    sneaky["dimensions"][1] = dim("Hub", "diameter", 480, "mm", "user_input")
    result = check_scene(sneaky, REQUEST)
    assert result["errors"] == []
    hub = next(d for d in result["scene"]["dimensions"] if d["name"] == "diameter" and d["component_id"] == "Hub")
    assert hub["source"] == "estimated"
    assert hub["confidence"] <= 0.5
    assert len(result["warnings"]) == 1


def test_trusted_confirmed_value_is_accepted_without_downgrade():
    confirmed = good_scene()
    confirmed["dimensions"][4] = dim("Shaft", "diameter", 100, "mm", "user_input")
    assert check_scene(confirmed, REQUEST)["scene"]["dimensions"][4]["source"] == "estimated"
    result = check_scene(confirmed, REQUEST, [100])
    assert result["scene"]["dimensions"][4]["source"] == "user_input"
    assert result["warnings"] == []


def test_unknown_component_reference_and_duplicate_id_are_rejected():
    a = good_scene()
    a["relations"].append({"type": "connected", "from": "Hub", "to": "Ghost"})
    assert any("Ghost" in e for e in check_scene(a, REQUEST)["errors"])
    b = good_scene()
    b["components"].append({"id": "Hub", "name": "重复", "geometry_type": "box"})
    assert any("重复" in e for e in check_scene(b, REQUEST)["errors"])


def test_pending_confirmations_only_estimated_and_unknown():
    scene = check_scene(good_scene(), REQUEST)["scene"]
    pending = pending_confirmations(scene)
    assert [f"{p['component_id']}.{p['name']}" for p in pending] == ["Shaft.diameter"]


def test_confirmation_makes_value_user_input_and_stays_range_checked():
    scene = check_scene(good_scene(), REQUEST)["scene"]
    ok = apply_confirmations(scene, [{"component_id": "Shaft", "name": "diameter", "value": 100}])
    assert ok["errors"] == []
    assert pending_confirmations(ok["scene"]) == []
    bad = apply_confirmations(scene, [{"component_id": "Shaft", "name": "diameter", "value": -1}])
    assert bad["errors"]
    missing = apply_confirmations(scene, [{"component_id": "Shaft", "name": "nope", "value": 1}])
    assert any("不在尺寸清单" in e for e in missing["errors"])


# ---------------------------------------------------------------- plan (contracts.test.js)


def test_valid_plan_passes():
    assert check_plan(good_plan())["errors"] == []


def test_tool_outside_schema_is_rejected():
    bad = good_plan()
    bad["steps"][1]["tool"] = "run_python"
    assert check_plan(bad)["errors"]


def test_dependencies_point_backwards_and_first_step_is_create_document():
    a = good_plan()
    a["steps"][1]["depends_on"] = ["s9"]
    assert any("s9" in e for e in check_plan(a)["errors"])
    b = good_plan()
    b["steps"].reverse()
    assert check_plan(b)["errors"]


def test_step_arguments_are_checked_against_tool_contract():
    missing = good_plan()
    del missing["steps"][1]["arguments"]["primitive_type"]
    assert any("s2.arguments" in e and "primitive_type" in e for e in check_plan(missing)["errors"])
    extra = good_plan()
    extra["steps"][1]["arguments"]["code"] = "import os"
    assert any("code" in e for e in check_plan(extra)["errors"])
    bad_enum = good_plan()
    bad_enum["steps"][3]["arguments"]["formats"] = ["EXE"]
    assert check_plan(bad_enum)["errors"]


def test_exports_cannot_be_empty():
    empty = good_plan()
    empty["exports"] = []
    empty["steps"] = [s for s in empty["steps"] if s["tool"] != "cad_export"]
    assert any("exports" in e for e in check_plan(empty)["errors"])


def test_validate_must_come_before_export():
    a = good_plan()
    a["steps"] = [s for s in a["steps"] if s["tool"] != "cad_validate"]
    assert any("cad_validate" in e for e in check_plan(a)["errors"])
    b = good_plan()
    b["steps"][2], b["steps"][3] = b["steps"][3], b["steps"][2]
    assert check_plan(b)["errors"]


def test_validator_enum_required_additional_and_min_items():
    schema = {
        "type": "object",
        "required": ["a"],
        "additionalProperties": False,
        "properties": {"a": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": ["x"]}}},
    }
    assert validate(schema, {"a": ["x"]}) == []
    assert validate(schema, {"a": []})
    assert validate(schema, {"a": ["y"]})
    assert validate(schema, {"a": ["x"], "b": 1})
    assert validate(schema, {})


# ---------------------------------------------------------------- regression: fixed plan (no FreeCAD)


def test_fixed_sample_plan_is_valid_and_derives_14_solids():
    result = check_plan(sample_plan())
    assert result["errors"] == []
    plan = result["plan"]
    validate_at = next(i for i, s in enumerate(plan["steps"]) if s["tool"] == "cad_validate")
    assert expected_solids(plan["steps"][:validate_at], "MiniAssembly") == 14
    normalized = normalize_plan(plan, None)
    assert normalized["notes"] == []
    assert normalized["plan"] == plan


def _pattern_steps() -> list[dict[str, Any]]:
    """与 tests/js/gate.test.js 的 PATTERN_PLAN 同构：compound 装配 FanHub、Blades（24 片阵列）、Shaft。"""
    doc = "E"
    return [
        {"step_id": "doc", "tool": "cad_create_document", "arguments": {"document": doc}},
        {"step_id": "hub", "tool": "cad_create_primitive", "arguments": {"document": doc, "component_name": "FanHub", "primitive_type": "cylinder", "parameters": {"radius": 10, "height": 10}}},
        {"step_id": "blade", "tool": "cad_create_blade", "arguments": {"document": doc, "component_name": "Blade", "hub_radius": 10, "tip_radius": 50, "root_chord": 5, "tip_chord": 3, "thickness_ratio": 0.12, "twist_deg": 20}},
        {"step_id": "blades", "tool": "cad_create_pattern", "arguments": {"document": doc, "source_component": "Blade", "count": 24, "component_name": "Blades"}},
        {"step_id": "shaft", "tool": "cad_create_primitive", "arguments": {"document": doc, "component_name": "Shaft", "primitive_type": "cylinder", "parameters": {"radius": 3, "height": 40}}},
        {"step_id": "asm", "tool": "cad_assemble", "arguments": {"document": doc, "assembly_name": "Asm", "components": ["FanHub", "Blades", "Shaft"], "mode": "compound"}},
    ]


def test_expected_part_solids_lists_each_part_of_an_assembly():
    steps = _pattern_steps()
    assert expected_part_solids(steps, "Asm") == {"FanHub": 1, "Blades": 24, "Shaft": 1}
    assert expected_part_solids(steps) == {"FanHub": 1, "Blades": 24, "Shaft": 1}, "no target: the last component created"
    assert expected_part_solids(steps, "Blades") is None, "a pattern is not an assembly"
    assert expected_part_solids(steps, "FanHub") is None


def test_expected_part_solids_for_fuse_and_for_parts_that_cannot_be_counted():
    steps = _pattern_steps()
    steps[5]["arguments"]["mode"] = "fuse"
    assert expected_solids(steps, "Asm") is None
    assert expected_part_solids(steps, "Asm") == {"FanHub": 1, "Blades": 24, "Shaft": 1}, "each part is certain before the fuse"
    steps[5]["arguments"]["components"] = ["FanHub", "Ghost", "Shaft"]
    assert expected_part_solids(steps, "Asm") == {"FanHub": 1, "Shaft": 1}
    steps[5]["arguments"]["components"] = ["Ghost", "Phantom"]
    assert expected_part_solids(steps, "Asm") is None, "not one part can be counted"
    modified = [*_pattern_steps()[:5], {"step_id": "m", "tool": "cad_modify_component", "arguments": {}}, _pattern_steps()[5]]
    assert expected_part_solids(modified, "Asm") is None, "a modify step can change the geometry"


def _pattern_plan() -> dict[str, Any]:
    steps = _pattern_steps()
    steps.append({"step_id": "val", "tool": "cad_validate", "arguments": {"document": "E", "component_name": "Asm", "expect_solids": 3}, "depends_on": ["asm"]})
    return {"plan_id": "p", "machine_type": "simplified_turbofan_engine", "units": "mm", "steps": steps, "validation": {"expect_solids": 3}, "exports": ["FCStd"]}


def _validate_args(plan: dict[str, Any]) -> dict[str, Any]:
    return next(s for s in plan["steps"] if s["tool"] == "cad_validate")["arguments"]


def test_normalize_adds_part_solids_to_the_validation_step_and_does_not_trust_the_model():
    planned = normalize_plan(_pattern_plan(), None)["plan"]
    assert _validate_args(planned)["expect_part_solids"] == {"FanHub": 1, "Blades": 24, "Shaft": 1}
    forged = _pattern_plan()
    _validate_args(forged)["expect_part_solids"] = {"FanHub": 99}
    assert _validate_args(normalize_plan(forged, None)["plan"])["expect_part_solids"] == {"FanHub": 1, "Blades": 24, "Shaft": 1}, "derived value wins"
    next(s for s in forged["steps"] if s["tool"] == "cad_assemble")["arguments"]["components"] = ["Ghost", "Phantom"]
    assert "expect_part_solids" not in _validate_args(normalize_plan(forged, None)["plan"]), "removed when it cannot be derived"


def test_r3_wrong_solid_count_is_corrected_by_normalization():
    wrong = sample_plan()
    step_of(wrong, "S12")["arguments"]["expect_solids"] = 5
    wrong["validation"]["expect_solids"] = 5
    fixed = normalize_plan(check_plan(wrong)["plan"], None)
    assert step_of(fixed["plan"], "S12")["arguments"]["expect_solids"] == 14
    assert any("校正实体数期望：5 -> 14" in n for n in fixed["notes"])


# ---------------------------------------------------------------- outer diameter expectation (non fan rotor)


def outer_diameter_scene(machine_type, *dimensions):
    return {"machine_type": machine_type, "components": [], "dimensions": list(dimensions), "relations": []}


def plan_with_diameter(value):
    plan = good_plan()
    plan["validation"]["expect_bbox_diameter_mm"] = value
    step_of(plan, "s3")["arguments"]["expect_bbox_diameter_mm"] = value
    return check_plan(plan)["plan"]


def test_non_fan_diameter_comes_from_confirmed_scene_dimension():
    scene = outer_diameter_scene("retractable_drain", dim("assembly", "overall_diameter", 420, "mm"))
    result = normalize_plan(plan_with_diameter(424), scene)
    assert result["plan"]["validation"]["expect_bbox_diameter_mm"] == 420
    assert step_of(result["plan"], "s3")["arguments"]["expect_bbox_diameter_mm"] == 420
    assert any("外径期望：424 -> 420" in n for n in result["notes"])


def test_non_fan_diameter_is_added_when_the_model_left_it_out():
    scene = outer_diameter_scene("retractable_drain", dim("assembly", "max_casing_diameter", 300, "mm", "image_label"))
    result = normalize_plan(check_plan(good_plan())["plan"], scene)
    assert result["plan"]["validation"]["expect_bbox_diameter_mm"] == 300
    assert step_of(result["plan"], "s3")["arguments"]["expect_bbox_diameter_mm"] == 300
    assert any("外径期望：未写 -> 300" in n for n in result["notes"])


def test_non_fan_diameter_is_removed_without_a_confirmed_dimension():
    estimated = dim("assembly", "overall_diameter", 420, "mm", "estimated", 0.4)
    for scene in (
        outer_diameter_scene("retractable_drain"),
        outer_diameter_scene("retractable_drain", estimated),
        outer_diameter_scene("retractable_drain", dim("Housing", "outer_diameter", 420, "mm")),
    ):
        result = normalize_plan(plan_with_diameter(424), scene)
        assert "expect_bbox_diameter_mm" not in result["plan"]["validation"]
        assert "expect_bbox_diameter_mm" not in step_of(result["plan"], "s3")["arguments"]
        assert any("去掉外径期望 424 mm" in n for n in result["notes"])


def test_non_fan_diameter_without_model_value_or_confirmed_dimension_adds_no_note():
    result = normalize_plan(check_plan(good_plan())["plan"], outer_diameter_scene("retractable_drain"))
    assert "expect_bbox_diameter_mm" not in result["plan"]["validation"]
    assert not any("外径" in n for n in result["notes"])


def test_unknown_dimension_does_not_count_as_confirmed():
    unknown = dim("assembly", "overall_diameter", 0, "mm", "unknown", 0)
    result = normalize_plan(plan_with_diameter(424), outer_diameter_scene("retractable_drain", unknown))
    assert "expect_bbox_diameter_mm" not in result["plan"]["validation"]


def test_fan_rotor_keeps_the_model_diameter():
    result = normalize_plan(plan_with_diameter(1800), good_scene())
    assert result["plan"]["validation"]["expect_bbox_diameter_mm"] == 1800
    assert step_of(result["plan"], "s3")["arguments"]["expect_bbox_diameter_mm"] == 1800
    assert not any("外径" in n for n in result["notes"])


def test_diameter_is_left_alone_when_no_scene_is_given():
    result = normalize_plan(plan_with_diameter(424), None)
    assert result["plan"]["validation"]["expect_bbox_diameter_mm"] == 424
    assert not any("外径" in n for n in result["notes"])


def test_non_fan_diameter_does_not_mutate_the_input_plan():
    plan = plan_with_diameter(424)
    before = copy.deepcopy(plan)
    normalize_plan(plan, outer_diameter_scene("retractable_drain"))
    assert plan == before


def test_non_fan_diameter_is_stable_when_normalized_twice():
    scene = outer_diameter_scene("retractable_drain", dim("assembly", "overall_diameter", 420, "mm"))
    once = normalize_plan(plan_with_diameter(424), scene)["plan"]
    again = normalize_plan(once, scene)
    assert again["plan"]["validation"]["expect_bbox_diameter_mm"] == 420
    assert not any("外径" in n for n in again["notes"])


# ---------------------------------------------------------------- JS quirks and edge cases


def test_js_number_formatting_matches_number_to_string():
    assert js_number(1800.0) == "1800"
    assert js_number(0.5) == "0.5"
    assert js_number(1e-7) == "1e-7"
    assert js_number(1e21) == "1e+21"
    assert js_number(-0.0) == "0"
    assert js_number(123456789012345680000.0) == "123456789012345680000"


def test_js_str_and_json_match_js_output_shape():
    assert js_str(None) == "null"
    assert js_str(3.0) == "3"
    assert js_json({"b": 1, "a": [1.0, None]}) == '{"b":1,"a":[1,null]}'
    assert js_json({"a": None}) == '{"a":null}'


def test_object_is_separates_negative_zero_and_equates_nan():
    assert object_is(float("nan"), float("nan"))
    assert not object_is(0.0, -0.0)
    assert object_is(2, 2.0)


def test_js_quirk_pattern_dollar_does_not_match_before_trailing_newline():
    # JS `$` matches only at the end of the string. A Python `$` would accept "24\n".
    schema = {"type": "string", "pattern": "^[0-9]+$"}
    assert validate(schema, "24\n")
    assert validate(schema, "24") == []


def test_js_quirk_min_length_counts_utf16_units():
    # One astral-plane character is two UTF-16 units in JS, so a minLength of 2 is satisfied by it.
    schema = {"type": "string", "minLength": 2}
    assert validate(schema, "\U0001F600") == []
    assert validate(schema, "a")


def test_js_quirk_unique_items_compares_json_text():
    # JS compares items with JSON.stringify. 1 and 1.0 stringify the same, so they are duplicates.
    # Objects with the same keys in a different order stringify differently, so they are not.
    schema = {"type": "array", "uniqueItems": True}
    assert validate(schema, [1, 1.0]) == ["$: 不能有重复项"]
    assert validate(schema, [{"a": 1, "b": 2}, {"b": 2, "a": 1}]) == []


def test_plan_facts_prefers_validate_step_arguments_over_plan_validation():
    plan = copy.deepcopy(sample_plan())
    step_of(plan, "S12")["arguments"]["expect_solids"] = 99
    facts = plan_facts(plan)
    assert facts["validation"]["expect_solids"] == 99
    assert facts["parts"] == step_of(plan, "S10")["arguments"]["components"]


def test_component_names_map_ids_to_assembled_parts_and_drop_pattern_sources():
    # FanBlade is the source of the FanRotor pattern, so only FanRotor reaches the assembly under id Fan.
    names = component_names_by_id(sample_plan())
    assert names == {
        "Casing": ["CasingSegments"],
        "Intake": ["IntakeCone"],
        "Fan": ["FanRotor"],
        "Shaft": ["Shaft"],
        "Tail": ["TailCone"],
    }


# ---------------------------------------------------------------- 确认时保留来源（复盘 P2）


def _scene_with_estimates():
    scene = check_scene(good_scene(), REQUEST)["scene"]
    scene["dimensions"].append(dim("Shaft", "length", 300, "mm", "estimated", 0.4))
    scene["dimensions"].append(dim("Hub", "height", 0, "mm", "unknown", 0))
    return scene


def _source_of(scene, component_id, name):
    return next(d for d in scene["dimensions"] if d["component_id"] == component_id and d["name"] == name)


def test_采用候选值时来源是user_confirmed_置信度保持原值():
    out = apply_confirmations(_scene_with_estimates(), [{"component_id": "Shaft", "name": "diameter", "value": 120}])
    d = _source_of(out["scene"], "Shaft", "diameter")
    assert (d["value"], d["source"], d["confidence"]) == (120, "user_confirmed", 0.4)


def test_改了数时来源是user_input_置信度为1():
    out = apply_confirmations(_scene_with_estimates(), [{"component_id": "Shaft", "name": "diameter", "value": 100}])
    d = _source_of(out["scene"], "Shaft", "diameter")
    assert (d["value"], d["source"], d["confidence"]) == (100, "user_input", 1)


def test_unknown填数时来源是user_input():
    out = apply_confirmations(_scene_with_estimates(), [{"component_id": "Hub", "name": "height", "value": 80}])
    d = _source_of(out["scene"], "Hub", "height")
    assert (d["source"], d["confidence"]) == ("user_input", 1)


def test_unknown填0也不会被当成采用候选值():
    """unknown 的 value 是占位的 0，用户填的数恰好等于它时（0 本身会被范围检查拒绝），也不能算采用候选值。"""
    out = apply_confirmations(_scene_with_estimates(), [{"component_id": "Hub", "name": "height", "value": 0}])
    assert out["errors"]


def test_已确定的来源在值没变时保持原样():
    scene = _scene_with_estimates()
    out = apply_confirmations(scene, [{"component_id": "Hub", "name": "diameter", "value": 500}])
    d = _source_of(out["scene"], "Hub", "diameter")
    assert (d["source"], d["confidence"]) == ("user_input", 1)


def test_user_confirmed不再待确认():
    scene = _scene_with_estimates()
    confirmed = apply_confirmations(scene, [{"component_id": "Shaft", "name": "diameter", "value": 120}])["scene"]
    assert "Shaft.diameter" not in [f"{p['component_id']}.{p['name']}" for p in pending_confirmations(confirmed)]
    # 还没确认的另一项仍在待确认里
    assert "Shaft.length" in [f"{p['component_id']}.{p['name']}" for p in pending_confirmations(confirmed)]


def test_模型自己输出user_confirmed时降级为估算():
    raw = good_scene()
    raw["dimensions"][4] = dim("Shaft", "diameter", 120, "mm", "user_confirmed", 1)
    result = check_scene(raw, REQUEST)
    d = _source_of(result["scene"], "Shaft", "diameter")
    assert d["source"] == "estimated" and d["confidence"] <= 0.5
    assert any("Shaft.diameter" in w for w in result["warnings"])


def test_user_confirmed的整机外径可用于校验():
    """用户认可过的整机尺寸可以当作校验依据（复盘 P2 第 3 项，有意的行为）。"""
    scene = _scene_with_estimates()
    scene["machine_type"] = "turbofan"
    scene["dimensions"].append(dim("assembly", "overall_diameter", 400, "mm", "estimated", 0.5))
    confirmed = apply_confirmations(scene, [{"component_id": "assembly", "name": "overall_diameter", "value": 400}])["scene"]
    assert _source_of(confirmed, "assembly", "overall_diameter")["source"] == "user_confirmed"
    assert _confirmed_outer_diameter(confirmed)["value"] == 400


# ---------------------------------------------------------------- 旋转与沿路径扫掠（与 tests/js/gate.test.js 对称）

SWEEP_PATH = [{"x": 0, "y": 0, "z": 0}, {"x": 0, "y": 0, "z": 20}, {"x": 10, "y": 0, "z": 36}]


def sweep_plan():
    plan = good_plan()
    plan["steps"] = [
        {"step_id": "s1", "tool": "cad_create_document", "arguments": {"document": "E"}},
        {"step_id": "s2", "tool": "cad_create_sweep", "component_id": "Hook",
         "arguments": {"document": "E", "component_name": "Hook", "path": SWEEP_PATH, "width": 8, "thickness": 5}},
        {"step_id": "s3", "tool": "cad_create_primitive", "component_id": "Tip",
         "arguments": {"document": "E", "component_name": "Tip", "primitive_type": "cone",
                       "parameters": {"radius1": 6, "radius2": 3, "height": 10}, "rotation": {"x": 90, "y": 20}}},
        {"step_id": "s4", "tool": "cad_rotate_component",
         "arguments": {"document": "E", "component_names": ["Tip"], "rotation": {"z": 180}}},
        {"step_id": "s5", "tool": "cad_assemble",
         "arguments": {"document": "E", "assembly_name": "Asm", "components": ["Hook", "Tip"], "mode": "compound"}},
        {"step_id": "s6", "tool": "cad_validate", "arguments": {"document": "E"}},
        {"step_id": "s7", "tool": "cad_export", "arguments": {"document": "E", "formats": ["FCStd"]}},
    ]
    plan["exports"] = ["FCStd"]
    plan["validation"] = {"expect_solids": 2}
    return plan


def test_扫掠和旋转的步骤通过计划检查():
    assert check_plan(sweep_plan())["errors"] == []


def test_扫掠步骤缺path时错误带步骤号和字段名():
    plan = sweep_plan()
    del step_of(plan, "s2")["arguments"]["path"]
    errors = check_plan(plan)["errors"]
    assert any("s2" in e and "path" in e for e in errors)


def test_旋转步骤的参数按契约校验():
    # 全 0 的旋转 JSON Schema 表达不了（和 cad_move_component 的全 0 位移一样），计划层放过，由 MCP 入口的 pydantic 拒绝
    # （tests/py/test_schemas.py::test_旋转组件的入参和契约一致）
    for bad in ({}, {"z": 400}, {"w": 1}):
        plan = sweep_plan()
        step_of(plan, "s4")["arguments"]["rotation"] = bad
        assert check_plan(plan)["errors"], bad
    plan = sweep_plan()
    step_of(plan, "s3")["arguments"]["rotation"] = {}
    assert check_plan(plan)["errors"], "基本体的 rotation 也不能是空对象"


def test_扫掠件和旋转过的基本体各算一个实体_部件明细按名字对应():
    steps = sweep_plan()["steps"][:5]
    assert expected_solids(steps, "Asm") == 2
    assert expected_part_solids(steps, "Asm") == {"Hook": 1, "Tip": 1}


def test_扫掠件按组件id归到装配的部件里():
    assert component_names_by_id(sweep_plan()) == {"Hook": ["Hook"], "Tip": ["Tip"]}


def test_旋转步骤不改变实体数推算_不像cad_modify_component那样让推算失效():
    steps = sweep_plan()["steps"][:5]
    assert expected_solids(steps, "Asm") == 2
    modified = [*steps[:4], {"step_id": "m", "tool": "cad_modify_component", "arguments": {"document": "E", "component_name": "Tip", "parameters": {"Radius1": 7}}}, steps[4]]
    assert expected_solids(modified, "Asm") is None


def test_normalize_plan对含扫掠的计划补齐校验期望_不抛异常():
    plan = check_plan(sweep_plan())["plan"]
    result = normalize_plan(plan)
    validate_step = next(s for s in result["plan"]["steps"] if s["tool"] == "cad_validate")
    assert validate_step["arguments"]["expect_solids"] == 2
    assert validate_step["arguments"]["expect_part_solids"] == {"Hook": 1, "Tip": 1}


def test_修复方案的动作里没有cad_rotate_component_模型不能自行旋转():
    failed = {"step_id": "s2", "tool": "cad_create_primitive", "arguments": {"document": "E", "component_name": "Hub", "primitive_type": "cylinder", "parameters": {"radius": 1, "height": 1}}}
    repair = {"diagnosis": "d", "strategy": "parameter", "can_auto_repair": True,
              "actions": [{"tool": "cad_rotate_component", "arguments": {"document": "E", "component_names": ["Hub"], "rotation": {"z": 30}}}]}
    assert check_repair(repair, failed_step=failed, document="E")["errors"]
