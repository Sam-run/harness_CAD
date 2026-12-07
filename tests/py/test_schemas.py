"""pydantic 入参模型的行为，以及与 contracts/cad-tools.json 的一致性。"""
import json
from pathlib import Path

import pytest
from freecad_mcp.schemas import (
    TOOL_MODELS,
    CreateBlade,
    CreateDocument,
    CreatePattern,
    CreatePrimitive,
    Export,
)
from pydantic import ValidationError

CONTRACT = json.loads((Path(__file__).parents[2] / "contracts" / "cad-tools.json").read_text(encoding="utf-8"))["tools"]


def test_工具集合与契约一致():
    assert set(TOOL_MODELS) == set(CONTRACT)


@pytest.mark.parametrize("tool", sorted(CONTRACT))
def test_必填字段与契约一致(tool):
    model_required = {name for name, f in TOOL_MODELS[tool].model_fields.items() if f.is_required()}
    assert model_required == set(CONTRACT[tool]["arguments"]["required"])


@pytest.mark.parametrize("tool", sorted(CONTRACT))
def test_字段集合与契约一致(tool):
    assert set(TOOL_MODELS[tool].model_fields) == set(CONTRACT[tool]["arguments"]["properties"])


@pytest.mark.parametrize("tool", sorted(CONTRACT))
def test_契约要求禁止额外字段且模型也禁止(tool):
    assert CONTRACT[tool]["arguments"]["additionalProperties"] is False
    assert TOOL_MODELS[tool].model_config.get("extra") == "forbid"


def test_枚举值与契约一致():
    prim = CONTRACT["cad_create_primitive"]["arguments"]["properties"]["primitive_type"]["enum"]
    assert set(prim) == set(CreatePrimitive.model_fields["primitive_type"].annotation.__args__)
    fmts = CONTRACT["cad_export"]["arguments"]["properties"]["formats"]["items"]["enum"]
    assert set(fmts) == {"FCStd", "STEP", "STL", "GLB"}
    # 模型和契约接受的格式必须完全一致：契约里的每一个都能通过，契约之外的都被拒绝
    for fmt in fmts:
        Export(document="F", formats=[fmt])
    for bad in ("glb", "OBJ", "3MF"):
        with pytest.raises(ValidationError):
            Export(document="F", formats=[bad])


def test_多传字段被拒绝_不能夹带代码():
    with pytest.raises(ValidationError):
        CreateDocument(document="Fan", script="import os")
    with pytest.raises(ValidationError):
        CreatePrimitive(document="Fan", component_name="Hub", primitive_type="cylinder", parameters={"radius": 1, "height": 1}, code="x")


@pytest.mark.parametrize("name", ["", "1abc", "a b", "../x", "a" * 65, "中文"])
def test_非法名字被拒绝(name):
    with pytest.raises(ValidationError):
        CreateDocument(document=name)


def test_图元参数必须齐全且为正():
    ok = CreatePrimitive(document="F", component_name="Hub", primitive_type="cylinder", parameters={"radius": 250, "height": 120})
    assert ok.parameters["radius"] == 250
    for bad in ({"radius": 250}, {"radius": 250, "height": 120, "x": 1}, {"radius": -1, "height": 1}, {"radius": 0, "height": 1}, {"radius": 1e9, "height": 1}):
        with pytest.raises(ValidationError):
            CreatePrimitive(document="F", component_name="Hub", primitive_type="cylinder", parameters=bad)


def test_管的内径必须小于外径():
    with pytest.raises(ValidationError):
        CreatePrimitive(document="F", component_name="T", primitive_type="tube", parameters={"outer_radius": 10, "inner_radius": 10, "height": 5})


def test_全局参数名必须是合法标识符且为有限数():
    CreateDocument(document="F", parameters={"fan_diameter": 1800})
    for bad in ({"1x": 1}, {"a b": 1}, {"_x": 1}, {"x": float("nan")}, {"x": float("inf")}):
        with pytest.raises(ValidationError):
            CreateDocument(document="F", parameters=bad)


def _blade(**over):
    base = {"document": "F", "component_name": "Blade", "hub_radius": 250, "tip_radius": 900, "root_chord": 120, "tip_chord": 80, "thickness_ratio": 0.12, "twist_deg": 25}
    base.update(over)
    return CreateBlade(**base)


def test_叶片合法与非法():
    b = _blade()
    assert b.sections == 5 and b.overlap_into_hub == 5.0
    for bad in ({"tip_radius": 250}, {"tip_radius": 100}, {"thickness_ratio": 0}, {"thickness_ratio": 0.9},
                {"root_chord": 0}, {"root_chord": 5000}, {"twist_deg": 400}, {"sections": 1}, {"overlap_into_hub": 250}):
        with pytest.raises(ValidationError):
            _blade(**bad)


def test_阵列数量范围():
    CreatePattern(document="F", source_component="Blade", count=24)
    for bad in (1, 0, 1001, 24.5):
        with pytest.raises(ValidationError):
            CreatePattern(document="F", source_component="Blade", count=bad)


def test_导出格式不能为空或重复():
    Export(document="F", formats=["FCStd", "STEP", "STL", "GLB"])
    for bad in ([], ["EXE"], ["STEP", "STEP"], ["glb"], ["GLB", "GLB"]):
        with pytest.raises(ValidationError):
            Export(document="F", formats=bad)


# ---------------------------------------------------------------- 新工具：契约与 pydantic 的行为对账

def test_批量步骤可用的工具与契约枚举一致():
    from freecad_mcp.schemas import BATCH_TOOLS, MAX_BATCH_STEPS

    items = CONTRACT["cad_run_steps"]["arguments"]["properties"]["steps"]
    assert set(items["items"]["properties"]["tool"]["enum"]) == set(BATCH_TOOLS)
    assert items["maxItems"] == MAX_BATCH_STEPS
    # 批量里可以放的工具必须都是登记过的，并且不含它自己和 cad_get_job
    assert set(BATCH_TOOLS) <= set(CONTRACT)
    assert "cad_run_steps" not in BATCH_TOOLS and "cad_get_job" not in BATCH_TOOLS


def test_契约里的数值边界和pydantic一致():
    from freecad_mcp.schemas import (
        CreateLinearPattern,
        MoveComponent,
        Validate,
        WithinSpec,
    )

    lin = CONTRACT["cad_create_linear_pattern"]["arguments"]["properties"]
    assert (lin["count"]["minimum"], lin["count"]["maximum"]) == (2, 1000)
    for bad in (1, 1001):
        with pytest.raises(ValidationError):
            CreateLinearPattern(document="D", source_component="S", count=bad, spacing_mm=1)
    for bad in (0, float("nan"), float("inf"), 1e9):
        with pytest.raises(ValidationError):
            CreateLinearPattern(document="D", source_component="S", count=2, spacing_mm=bad)
    assert CreateLinearPattern(document="D", source_component="S", count=2, spacing_mm=-325).spacing_mm == -325

    mv = CONTRACT["cad_move_component"]["arguments"]["properties"]
    assert (mv["component_names"]["minItems"], mv["component_names"]["maxItems"]) == (1, 60)
    assert mv["offset"]["minProperties"] == 1
    with pytest.raises(ValidationError):
        MoveComponent(document="D", component_names=[], offset={"z": 1})
    with pytest.raises(ValidationError):
        MoveComponent(document="D", component_names=["A"], offset={"z": 0})
    with pytest.raises(ValidationError):
        MoveComponent(document="D", component_names=["A"], offset={"w": 1})
    with pytest.raises(ValidationError):
        MoveComponent(document="D", component_names=["A", "A"], offset={"z": 1})
    assert MoveComponent(document="D", component_names=["A"], offset={"z": 1}).offset.x == 0

    part_solids = CONTRACT["cad_validate"]["arguments"]["properties"]["expect_part_solids"]
    assert part_solids["type"] == "object" and part_solids["additionalProperties"]["minimum"] == 1
    assert Validate(document="D", expect_part_solids={"Blades": 24}).expect_part_solids == {"Blades": 24}
    for bad in ({"Blades": 0}, {"1bad": 1}, {"Blades": 1.5}):
        with pytest.raises(ValidationError):
            Validate(document="D", expect_part_solids=bad)
    val = CONTRACT["cad_validate"]["arguments"]["properties"]
    assert set(val["expect_within"]["required"]) == {"container", "components"}
    with pytest.raises(ValidationError):
        Validate(document="D", expect_length_mm=0)
    with pytest.raises(ValidationError):
        Validate(document="D", expect_within={"container": ["C"]})
    with pytest.raises(ValidationError):
        WithinSpec(container=[], components=["A"])
    assert Validate(document="D", expect_length_mm=1500, expect_within={"container": ["C"], "components": ["A"]}).expect_within.container == ["C"]


# ---------------------------------------------------------------- 旋转与扫掠：契约与 pydantic 的行为对账

def _sweep(**over):
    from freecad_mcp.schemas import CreateSweep

    base = {"document": "F", "component_name": "Hook", "path": [{"x": 0, "y": 0, "z": 0}, {"x": 0, "y": 0, "z": 20}], "width": 8, "thickness": 5}
    base.update(over)
    return CreateSweep(**base)


def test_rotation的范围和契约一致():
    from freecad_mcp.schemas import Rotation

    props = CONTRACT["cad_create_primitive"]["arguments"]["properties"]["rotation"]
    assert props["minProperties"] == 1
    for axis in "xyz":
        bound = props["properties"][axis]
        assert (bound["minimum"], bound["maximum"]) == (-360, 360)
        Rotation(**{axis: bound["minimum"]})
        Rotation(**{axis: bound["maximum"]})
        for bad in (bound["minimum"] - 1, bound["maximum"] + 1):
            with pytest.raises(ValidationError):
                Rotation(**{axis: bad})
    with pytest.raises(ValidationError):
        Rotation()  # 契约 minProperties: 1：一个轴都没写
    with pytest.raises(ValidationError):
        Rotation(w=1)


def test_图元可以带rotation_也可以不带():
    p = CreatePrimitive(document="F", component_name="C", primitive_type="cylinder", parameters={"radius": 1, "height": 1}, rotation={"x": 90})
    assert p.model_dump(exclude_none=True)["rotation"] == {"x": 90.0, "y": 0.0, "z": 0.0}
    assert "rotation" not in CreatePrimitive(document="F", component_name="C", primitive_type="cylinder", parameters={"radius": 1, "height": 1}).model_dump(exclude_none=True)


def test_旋转组件的入参和契约一致():
    from freecad_mcp.schemas import RotateComponent

    ok = RotateComponent(document="F", component_names=["A", "B"], rotation={"z": 30}, pivot={"x": 5})
    assert ok.pivot.x == 5
    for bad in (
        {"component_names": []},
        {"component_names": ["A", "A"]},
        {"component_names": ["A"] * 61},
        {"rotation": {"x": 0, "y": 0, "z": 0}},   # 契约：不能全为 0
        {"rotation": {}},
        {"pivot": {"x": 1e9}},
    ):
        args = {"document": "F", "component_names": ["A"], "rotation": {"z": 30}, **bad}
        with pytest.raises(ValidationError):
            RotateComponent(**args)
    contract = CONTRACT["cad_rotate_component"]["arguments"]["properties"]["component_names"]
    assert (contract["minItems"], contract["maxItems"], contract["uniqueItems"]) == (1, 60, True)


def test_扫掠路径点数和契约一致():
    from freecad_mcp.schemas import MAX_PATH_POINTS

    path = CONTRACT["cad_create_sweep"]["arguments"]["properties"]["path"]
    assert (path["minItems"], path["maxItems"]) == (2, MAX_PATH_POINTS)
    line = lambda n: [{"x": float(i), "y": 0.0, "z": 0.0} for i in range(n)]  # noqa: E731
    _sweep(path=line(2))
    _sweep(path=line(MAX_PATH_POINTS))
    for bad in (line(1), line(MAX_PATH_POINTS + 1), []):
        with pytest.raises(ValidationError):
            _sweep(path=bad)


def test_扫掠路径点三个坐标都必须写_坐标必须有限():
    for bad in ([{"x": 0, "y": 0}, {"x": 1, "y": 1, "z": 1}], [{"x": 0, "y": 0, "z": 0}, {"x": float("nan"), "y": 0, "z": 0}],
                [{"x": 0, "y": 0, "z": 0}, {"x": 1e9, "y": 0, "z": 0}]):
        with pytest.raises(ValidationError):
            _sweep(path=bad)


def test_扫掠截面尺寸必须为正_圆角只用于矩形且小于最小边的一半():
    for key in ("width", "thickness", "end_width", "end_thickness"):
        _sweep(**{key: 1})
        for bad in (0, -1):
            with pytest.raises(ValidationError):
                _sweep(**{key: bad})
    with pytest.raises(ValidationError):
        _sweep(profile="circle")
    with pytest.raises(ValidationError):
        _sweep(corner_radius=1)  # 默认是椭圆，圆角不适用
    _sweep(profile="rect", corner_radius=2.4)  # 最小边 5 的一半是 2.5
    for bad in (2.5, 3):
        with pytest.raises(ValidationError):
            _sweep(profile="rect", corner_radius=bad)
    # 终点比起点窄时，以更小的那个为准
    with pytest.raises(ValidationError):
        _sweep(profile="rect", corner_radius=1.5, end_thickness=2)


def test_扫掠的厚度方向不能是零向量():
    _sweep(thickness_direction={"x": 0, "y": 0, "z": 1})
    with pytest.raises(ValidationError):
        _sweep(thickness_direction={"x": 0, "y": 0, "z": 0})
    with pytest.raises(ValidationError):
        _sweep(thickness_direction={"x": float("inf"), "y": 0, "z": 0})


def test_新工具的必填字段_默认值_额外字段():
    sweep = CONTRACT["cad_create_sweep"]["arguments"]
    assert set(sweep["required"]) == {"document", "component_name", "path", "width", "thickness"}
    assert sweep["properties"]["profile"]["enum"] == ["ellipse", "rect"]
    assert _sweep().profile == "ellipse"
    with pytest.raises(ValidationError):
        _sweep(code="import os")
