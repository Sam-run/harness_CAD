"""布局预检 layout_conflicts：规划完成后、建模前，按基础件参数估算包围盒，找出放不进容器的部件。"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from app.contracts import check_plan, layout_conflicts

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "mini_engine_plan.json"
DOC = "Doc"


def primitive(step_id, name, kind, parameters, position=None):
    arguments = {"document": DOC, "component_name": name, "primitive_type": kind, "parameters": parameters}
    if position is not None:
        arguments["position"] = position
    return {"step_id": step_id, "tool": "cad_create_primitive", "arguments": arguments}


def plan_of(steps, container, components, tolerance=None):
    """steps 是建模步骤。前后补上创建文档、校验、导出，校验步骤带包含检查。"""
    within = {"container": container, "components": components}
    validate_args = {"document": DOC, "expect_solids": 1, "expect_within": within}
    validation = {"expect_solids": 1, "expect_within": within}
    if tolerance is not None:
        validate_args["bbox_tolerance_ratio"] = tolerance
        validation["bbox_tolerance_ratio"] = tolerance
    return {
        "plan_id": "p",
        "machine_type": "test",
        "units": "mm",
        "steps": [
            {"step_id": "s0", "tool": "cad_create_document", "arguments": {"document": DOC}},
            *steps,
            {"step_id": "sv", "tool": "cad_validate", "arguments": validate_args},
            {"step_id": "se", "tool": "cad_export", "arguments": {"document": DOC, "formats": ["FCStd"]}},
        ],
        "validation": validation,
        "exports": ["FCStd"],
    }


def box_housing(height=50):
    return primitive("s1", "Housing", "box", {"length": 180, "width": 45, "height": height})


# ---------------------------------------------------------------- 会话 B 的原型


def test_vertical_roller_taller_than_housing_is_reported():
    """滚筒只能沿 Z 竖放，长度 145 超出高 50 的方盒外壳。"""
    roller = primitive("s2", "Roller", "cylinder", {"radius": 15, "height": 145})
    conflicts = layout_conflicts(plan_of([box_housing(), roller], ["Housing"], ["Roller"]))
    axial = [c for c in conflicts if c["axis"] == "Z"]
    assert len(axial) == 1
    assert axial[0]["kind"] == "axial"
    assert axial[0]["component"] == "Roller"
    assert axial[0]["container"] == "Housing"
    assert axial[0]["actual"] == [0, 145]
    assert axial[0]["allowed"] == [0, 50]
    assert "Z 方向 [0, 145] 超出 [0, 50]" in axial[0]["message"]


def test_solid_container_is_compared_in_all_three_directions():
    """会话 B 的实际报告里 X、Y 也超出：滚筒以原点为中心 [-15, 15]，方盒从原点起 [0, 180]。"""
    roller = primitive("s2", "Roller", "cylinder", {"radius": 15, "height": 145})
    conflicts = layout_conflicts(plan_of([box_housing(), roller], ["Housing"], ["Roller"]))
    assert {c["axis"] for c in conflicts} == {"X", "Y", "Z"}
    by_axis = {c["axis"]: c for c in conflicts}
    assert by_axis["X"]["actual"] == [-15, 15] and by_axis["X"]["allowed"] == [0, 180]
    assert by_axis["Y"]["allowed"] == [0, 45]


def test_part_that_fits_is_not_reported():
    roller = primitive("s2", "Roller", "cylinder", {"radius": 10, "height": 40}, {"x": 90, "y": 20, "z": 5})
    assert layout_conflicts(plan_of([box_housing(), roller], ["Housing"], ["Roller"])) == []


# ---------------------------------------------------------------- 容差


def test_part_exactly_on_the_boundary_is_not_reported():
    inside = primitive("s2", "Inside", "box", {"length": 180, "width": 45, "height": 50})
    assert layout_conflicts(plan_of([box_housing(), inside], ["Housing"], ["Inside"])) == []


def test_axial_overrun_within_tolerance_is_not_reported_and_beyond_it_is():
    """容差是容器轴向长度乘 bbox_tolerance_ratio：高 100 的容器容差 2 mm。"""
    housing = primitive("s1", "Housing", "box", {"length": 100, "width": 100, "height": 100})
    within = primitive("s2", "Within", "box", {"length": 10, "width": 10, "height": 101.9})
    beyond = primitive("s3", "Beyond", "box", {"length": 10, "width": 10, "height": 102.1})
    assert layout_conflicts(plan_of([housing, within], ["Housing"], ["Within"], tolerance=0.02)) == []
    conflicts = layout_conflicts(plan_of([housing, beyond], ["Housing"], ["Beyond"], tolerance=0.02))
    assert [c["axis"] for c in conflicts] == ["Z"]


def test_step_tolerance_overrides_plan_tolerance():
    housing = primitive("s1", "Housing", "box", {"length": 100, "width": 100, "height": 100})
    part = primitive("s2", "Part", "box", {"length": 10, "width": 10, "height": 108})
    plan = plan_of([housing, part], ["Housing"], ["Part"], tolerance=0.1)
    assert layout_conflicts(plan) == []
    next(s for s in plan["steps"] if s["tool"] == "cad_validate")["arguments"]["bbox_tolerance_ratio"] = 0.02
    assert [c["axis"] for c in layout_conflicts(plan)] == ["Z"]


# ---------------------------------------------------------------- 管体容器


def tube(open_angle=None):
    parameters = {"outer_radius": 100, "inner_radius": 90, "height": 200}
    if open_angle:
        parameters["open_angle_deg"] = open_angle
    return primitive("s1", "Casing", "tube", parameters)


def test_tube_container_compares_axial_and_radial_only():
    """管体有内壁时，X、Y 不按包围盒比较，只比轴向和径向。偏心但没有碰到内壁的部件不报。"""
    part = primitive("s2", "Part", "cylinder", {"radius": 30, "height": 100}, {"x": 40, "y": 0, "z": 50})
    assert layout_conflicts(plan_of([tube(), part], ["Casing"], ["Part"])) == []


def test_part_wider_than_the_bore_is_reported_as_radial():
    part = primitive("s2", "Part", "cylinder", {"radius": 95, "height": 100}, {"z": 50})
    conflicts = layout_conflicts(plan_of([tube(), part], ["Casing"], ["Part"]))
    assert [c["kind"] for c in conflicts] == ["radial"]
    assert conflicts[0]["actual"] == 95 and conflicts[0]["allowed"] == 90
    assert "平移解决不了" in conflicts[0]["message"]


def test_part_touching_the_bore_wall_is_not_reported():
    part = primitive("s2", "Part", "cylinder", {"radius": 90, "height": 100}, {"z": 50})
    assert layout_conflicts(plan_of([tube(), part], ["Casing"], ["Part"])) == []


def test_windowed_tube_is_estimated_as_a_full_circle_and_reports_the_same_overrun():
    part = primitive("s2", "Part", "cylinder", {"radius": 30, "height": 100}, {"z": 150})
    for angle in (None, 120):
        conflicts = layout_conflicts(plan_of([tube(angle), part], ["Casing"], ["Part"]))
        assert [c["axis"] for c in conflicts] == ["Z"]


def test_stepped_casing_with_different_bores_skips_the_radial_check():
    """阶梯形机匣各段内孔不同，不知道部件在哪一段，径向宁可不报。"""
    wide = primitive("s1", "Wide", "tube", {"outer_radius": 100, "inner_radius": 90, "height": 100})
    narrow = primitive("s2", "Narrow", "tube", {"outer_radius": 60, "inner_radius": 50, "height": 100}, {"z": 100})
    part = primitive("s3", "Part", "cylinder", {"radius": 70, "height": 50}, {"z": 10})
    assert layout_conflicts(plan_of([wide, narrow, part], ["Wide", "Narrow"], ["Part"])) == []


# ---------------------------------------------------------------- 阵列、位移、叶片


def test_linear_pattern_container_spans_all_copies():
    segment = primitive("s1", "Seg", "tube", {"outer_radius": 100, "inner_radius": 90, "height": 100})
    pattern = {
        "step_id": "s2",
        "tool": "cad_create_linear_pattern",
        "arguments": {"document": DOC, "component_name": "Segs", "source_component": "Seg", "count": 3, "spacing_mm": 100},
    }
    fits = primitive("s3", "Fits", "cylinder", {"radius": 20, "height": 250}, {"z": 20})
    too_long = primitive("s4", "TooLong", "cylinder", {"radius": 20, "height": 400})
    assert layout_conflicts(plan_of([segment, pattern, fits], ["Segs"], ["Fits"])) == []
    conflicts = layout_conflicts(plan_of([segment, pattern, too_long], ["Segs"], ["TooLong"]))
    assert conflicts[0]["allowed"] == [0, 300] and conflicts[0]["actual"] == [0, 400]


def test_move_component_shifts_the_estimated_range():
    housing = box_housing(100)
    part = primitive("s2", "Part", "box", {"length": 10, "width": 10, "height": 40}, {"x": 10, "y": 10})
    move = {
        "step_id": "s3",
        "tool": "cad_move_component",
        "arguments": {"document": DOC, "component_names": ["Part"], "offset": {"z": 80}},
    }
    conflicts = layout_conflicts(plan_of([housing, part, move], ["Housing"], ["Part"]))
    assert [c["actual"] for c in conflicts] == [[80, 120]]


def test_modified_component_is_not_compared():
    roller = primitive("s2", "Roller", "cylinder", {"radius": 15, "height": 145})
    modify = {
        "step_id": "s3",
        "tool": "cad_modify_component",
        "arguments": {"document": DOC, "component_name": "Roller", "parameters": {"Height": 30}},
    }
    assert layout_conflicts(plan_of([box_housing(), roller, modify], ["Housing"], ["Roller"])) == []


def test_blade_is_compared_radially_only():
    """叶片的轴向范围取不到。叶尖半径超过内孔半径才报径向，轴向不报。"""
    blade = {
        "step_id": "s2",
        "tool": "cad_create_blade",
        "arguments": {
            "document": DOC, "component_name": "Blade", "hub_radius": 20, "tip_radius": 120,
            "root_chord": 20, "tip_chord": 10, "thickness_ratio": 0.12, "twist_deg": 20,
        },
    }
    pattern = {
        "step_id": "s3",
        "tool": "cad_create_pattern",
        "arguments": {"document": DOC, "component_name": "Rotor", "source_component": "Blade", "count": 8},
    }
    conflicts = layout_conflicts(plan_of([tube(), blade, pattern], ["Casing"], ["Rotor"]))
    assert [c["kind"] for c in conflicts] == ["radial"]
    assert conflicts[0]["actual"] == 120 and conflicts[0]["allowed"] == 90


# ---------------------------------------------------------------- 取不到时不报


def test_plan_without_containment_check_returns_nothing():
    plan = plan_of([box_housing(), primitive("s2", "Roller", "cylinder", {"radius": 15, "height": 145})], ["Housing"], ["Roller"])
    del plan["validation"]["expect_within"]
    del next(s for s in plan["steps"] if s["tool"] == "cad_validate")["arguments"]["expect_within"]
    assert layout_conflicts(plan) == []


def test_unknown_container_or_part_returns_nothing():
    roller = primitive("s2", "Roller", "cylinder", {"radius": 15, "height": 145})
    assert layout_conflicts(plan_of([box_housing(), roller], ["Missing"], ["Roller"])) == []
    assert layout_conflicts(plan_of([box_housing(), roller], ["Housing"], ["Missing"])) == []


def test_malformed_input_does_not_raise():
    assert layout_conflicts({}) == []
    assert layout_conflicts({"steps": "x"}) == []
    assert layout_conflicts({"steps": [1, None], "validation": {"expect_within": {"container": 1, "components": 2}}}) == []


def test_check_plan_accepts_a_plan_the_precheck_flags():
    """预检只提示，不是契约错误：有冲突的计划仍然是合法计划。"""
    roller = primitive("s2", "Roller", "cylinder", {"radius": 15, "height": 145})
    plan = plan_of([box_housing(), roller], ["Housing"], ["Roller"])
    assert layout_conflicts(plan)
    assert check_plan(plan)["errors"] == []


def test_precheck_does_not_modify_the_plan():
    roller = primitive("s2", "Roller", "cylinder", {"radius": 15, "height": 145})
    plan = plan_of([box_housing(), roller], ["Housing"], ["Roller"])
    before = copy.deepcopy(plan)
    layout_conflicts(plan)
    assert plan == before


def test_regression_fixture_has_no_conflicts():
    """已知能建成的样例不能被误报。"""
    assert layout_conflicts(json.loads(FIXTURE.read_text(encoding="utf-8"))) == []


# ---------------------------------------------------------------- 连通性与按组件尺寸（复盘 P3a、P4）

from app.contracts import component_size_conflicts, connectivity_conflicts


def comp_step(step_id, component_id, name, kind, parameters, position=None):
    step = primitive(step_id, name, kind, parameters, position)
    step["component_id"] = component_id
    return step


def scene_of(components, dimensions, relations=()):
    return {
        "machine_type": "t",
        "components": [{"id": c, "name": n, "geometry_type": "box", **extra} for c, n, extra in components],
        "dimensions": [
            {"component_id": c, "name": name, "value": v, "unit": "mm", "source": "user_input", "confidence": 1}
            for c, name, v in dimensions
        ],
        "relations": [{"type": t, "from": a, "to": b} for t, a, b in relations],
    }


def hook_plan(gap):
    """耳挂三段方棒，每段高 20、相邻两段在 Z 上相隔 gap：gap 为负是重叠，为 0 是刚好接触，为正是断开。"""
    steps = [
        comp_step("s1", "Hook", "HookLower", "box", {"length": 4, "width": 4, "height": 20}, {"x": 0, "y": 0, "z": 0}),
        comp_step("s2", "Hook", "HookMiddle", "box", {"length": 4, "width": 4, "height": 20}, {"x": 0, "y": 0, "z": 20 + gap}),
        comp_step("s3", "Hook", "HookUpper", "box", {"length": 4, "width": 4, "height": 20}, {"x": 0, "y": 0, "z": 40 + 2 * gap}),
    ]
    return plan_of(steps, ["HookLower"], ["HookMiddle"])


HOOK_SCENE = scene_of([("Hook", "耳挂", {})], [("Hook", "length", 4), ("Hook", "width", 4), ("Hook", "height", 60)])


def test_同一组件相邻两段隔2mm报断开():
    found = connectivity_conflicts(hook_plan(2), HOOK_SCENE)
    assert [c["kind"] for c in found] == ["segment", "segment"]
    assert found[0]["gap"] == 2 and "耳挂" in found[0]["message"]


def test_同一组件相邻两段重叠或刚好接触不报():
    assert connectivity_conflicts(hook_plan(-1), HOOK_SCENE) == []
    assert connectivity_conflicts(hook_plan(0), HOOK_SCENE) == []


def test_connected关系的两个组件相距超过半毫米报断开_接触不报():
    def plan(button_x):
        return plan_of(
            [
                comp_step("s1", "Housing", "Housing", "box", {"length": 12, "width": 10, "height": 39}),
                comp_step("s2", "Button", "Button", "box", {"length": 2, "width": 1, "height": 13}, {"x": button_x, "y": 0, "z": 10}),
            ],
            ["Housing"], ["Button"],
        )

    scene = scene_of([("Housing", "壳", {}), ("Button", "按键", {})], [], [("connected", "Button", "Housing")])
    near = connectivity_conflicts(plan(12), scene)
    far = connectivity_conflicts(plan(16.8), scene)
    assert near == []
    assert [c["kind"] for c in far] == ["disconnected"] and far[0]["gap"] == 4.8
    assert "按键" in far[0]["message"] and "壳" in far[0]["message"]


def test_没有component_id的步骤不参与连通性检查():
    plan = hook_plan(2)
    for step in plan["steps"]:
        step.pop("component_id", None)
    assert connectivity_conflicts(plan, HOOK_SCENE) == []


def test_被cad_modify_component改过的部件不比较():
    plan = hook_plan(2)
    plan["steps"].insert(4, {"step_id": "m", "tool": "cad_modify_component", "arguments": {"document": DOC, "component_name": "HookMiddle", "parameters": {"height": 30}}})
    assert connectivity_conflicts(plan, HOOK_SCENE) == []


def test_count大于1的组件不查分段_多级部件本来就分开摆():
    scene = scene_of([("Hook", "耳挂", {"count": 3})], [])
    assert connectivity_conflicts(hook_plan(2), scene) == []
    staged = scene_of([("Hook", "级", {})], [("Hook", "stage_count", 3)])
    staged["dimensions"][0]["unit"] = "count"
    assert connectivity_conflicts(hook_plan(2), staged) == []


def test_叶片和阵列轴向取不到时不比较():
    steps = [
        comp_step("s1", "Hub", "Hub", "cylinder", {"radius": 10, "height": 10}),
        {"step_id": "b", "tool": "cad_create_blade", "component_id": "Blade", "arguments": {"document": DOC, "component_name": "Blade", "tip_radius": 100, "hub_radius": 10}},
    ]
    scene = scene_of([("Hub", "轮毂", {}), ("Blade", "叶片", {})], [], [("connected", "Blade", "Hub")])
    assert connectivity_conflicts(plan_of(steps, ["Hub"], ["Hub"]), scene) == []


def test_缺scene或计划时返回空列表():
    assert connectivity_conflicts({}, None) == []
    assert connectivity_conflicts(hook_plan(2), None) != []  # 同组件分段不依赖 Scene
    assert component_size_conflicts({}, None) == []
    assert component_size_conflicts(hook_plan(2), None) == []


# ---- 按组件尺寸


def base_plan(radius, height):
    return plan_of([comp_step("s1", "Base", "Base", "cylinder", {"radius": radius, "height": height})], ["Base"], ["Base"])


BASE_SCENE = scene_of([("Base", "底座", {})], [("Base", "length", 22), ("Base", "width", 17), ("Base", "thickness", 5)])


def test_椭圆被建成正圆_宽度偏29pct时报尺寸偏差():
    found = component_size_conflicts(base_plan(11, 5), BASE_SCENE)
    assert len(found) == 1 and found[0]["kind"] == "component_size"
    assert found[0]["actual"] == [22, 22, 5] and found[0]["expected"] == [22, 17, 5]
    assert found[0]["deviation"] == pytest.approx(0.294, abs=1e-3)


def test_偏差在10pct以内不报_超过才报():
    def box(width):
        return plan_of([comp_step("s1", "Base", "Base", "box", {"length": 22, "width": width, "height": 5})], ["Base"], ["Base"])

    assert component_size_conflicts(box(17.6), BASE_SCENE) == []  # 17.6 比 17 大 3.5%
    assert component_size_conflicts(box(18.6), BASE_SCENE) == []  # 9.4%
    assert len(component_size_conflicts(box(19), BASE_SCENE)) == 1  # 11.8%


def test_朝向不同但三边一致不报():
    """规划可以决定哪个尺寸落在哪个轴上：只比排序后的三条边。"""
    steps = [comp_step("s1", "B", "B", "box", {"length": 5, "width": 22, "height": 17})]
    scene = scene_of([("B", "块", {})], [("B", "length", 22), ("B", "width", 17), ("B", "thickness", 5)])
    assert component_size_conflicts(plan_of(steps, ["B"], ["B"]), scene) == []


def test_直径按两条边算_内径不参与():
    scene = scene_of([("Tip", "耳塞套", {})], [("Tip", "outer_diameter", 13), ("Tip", "height", 7), ("Tip", "inner_diameter", 3)])
    plan = plan_of([comp_step("s1", "Tip", "Tip", "cone", {"radius1": 6.5, "radius2": 4, "height": 7})], ["Tip"], ["Tip"])
    assert component_size_conflicts(plan, scene) == []
    wrong = plan_of([comp_step("s1", "Tip", "Tip", "cone", {"radius1": 3, "radius2": 2, "height": 7})], ["Tip"], ["Tip"])
    assert len(component_size_conflicts(wrong, scene)) == 1


def test_推不出恰好三条边的组件不比较():
    scene = scene_of([("Base", "底座", {})], [("Base", "length", 22), ("Base", "width", 17)])
    assert component_size_conflicts(base_plan(11, 5), scene) == []
    four = scene_of([("Base", "底座", {})], [("Base", n, 22) for n in ("length", "width", "thickness", "depth")])
    assert component_size_conflicts(base_plan(11, 5), four) == []


def test_没有component_id或组件被改过时不比较():
    plan = base_plan(11, 5)
    plan["steps"][1].pop("component_id")
    assert component_size_conflicts(plan, BASE_SCENE) == []
    modified = base_plan(11, 5)
    modified["steps"].insert(2, {"step_id": "m", "tool": "cad_modify_component", "arguments": {"document": DOC, "component_name": "Base", "parameters": {"height": 9}}})
    assert component_size_conflicts(modified, BASE_SCENE) == []


def test_自定义容差():
    plan = plan_of([comp_step("s1", "Base", "Base", "box", {"length": 22, "width": 17.6, "height": 5})], ["Base"], ["Base"])
    assert component_size_conflicts(plan, BASE_SCENE) == []
    assert component_size_conflicts(plan, BASE_SCENE, tolerance=0.02) != []


# ---- 回放真实数据

REPLAY = Path(__file__).resolve().parents[2] / "data"


def _historical_plans():
    return sorted((REPLAY / "plans").glob("job-*.json")) if (REPLAY / "plans").is_dir() else []


@pytest.mark.skipif(not _historical_plans(), reason="本机没有历史计划（data/plans 不进 git）")
def test_历史涡扇计划不产生分段断开和尺寸偏差的误报():
    for path in _historical_plans():
        scene_path = REPLAY / "scenes" / path.name
        if not scene_path.exists():
            continue
        scene = json.loads(scene_path.read_text(encoding="utf-8"))
        scene = scene.get("scene", scene)
        plan = json.loads(path.read_text(encoding="utf-8"))
        assert [c for c in connectivity_conflicts(plan, scene) if c["kind"] == "segment"] == [], path.name
        assert component_size_conflicts(plan, scene) == [], path.name
