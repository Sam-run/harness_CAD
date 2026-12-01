"""Contract checks. Ports tests/js/contracts.test.js and the contract-level cases of tests/js/regression.test.js.

The FreeCAD-based cases in regression.test.js need a local FreeCAD and are not ported here.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from app.contracts import (
    ASSEMBLY_ID,
    CAD_TOOLS,
    MAX_AUTO_MOVE_MM,
    MAX_REPAIR_ACTIONS,
    TUNABLE_ARGUMENTS,
    TUNABLE_PROPERTIES,
    apply_confirmations,
    check_plan,
    check_repair,
    check_review,
    check_scene,
    component_names_by_id,
    diff_plans,
    expected_solids,
    normalize_plan,
    pending_confirmations,
    plan_facts,
    validate,
)
from app.contracts.jsfmt import js_json, js_number, js_str, object_is
from app.contracts.schema import SCENE_SCHEMA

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


def test_r3_wrong_solid_count_is_corrected_by_normalization():
    wrong = sample_plan()
    step_of(wrong, "S12")["arguments"]["expect_solids"] = 5
    wrong["validation"]["expect_solids"] = 5
    fixed = normalize_plan(check_plan(wrong)["plan"], None)
    assert step_of(fixed["plan"], "S12")["arguments"]["expect_solids"] == 14
    assert any("校正实体数期望：5 -> 14" in n for n in fixed["notes"])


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
