"""布局类操作：线性阵列、移动组件、管体开窗、轴向总长与包含关系校验。都用真实 FreeCAD。"""
import pytest

from conftest import needs_freecad

pytestmark = needs_freecad


def _doc(fc, name="Lay"):
    fc.ok("cad_create_document", document=name)
    return name


def _tube(fc, doc, name, z=0.0, outer=350, inner=345, height=325, **extra):
    return fc.ok("cad_create_primitive", document=doc, component_name=name, primitive_type="tube",
                 parameters={"outer_radius": outer, "inner_radius": inner, "height": height, **extra}, position={"z": z})


# ---------------------------------------------------------------- 线性阵列

def test_线性阵列_四段机匣首尾相接(fc):
    d = _doc(fc)
    _tube(fc, d, "Seg")
    r = fc.ok("cad_create_linear_pattern", document=d, source_component="Seg", count=4, spacing_mm=325, component_name="Casing")
    assert r["solids"] == 4 and r["valid"]
    assert r["bbox_mm"]["z"] == pytest.approx(1300, abs=0.01) and r["bbox_mm"]["x"] == pytest.approx(700, abs=0.01)


def test_线性阵列_默认名_负间距向下排(fc):
    d = _doc(fc)
    fc.ok("cad_create_primitive", document=d, component_name="Disc", primitive_type="cylinder", parameters={"radius": 100, "height": 30}, position={"z": 0})
    r = fc.ok("cad_create_linear_pattern", document=d, source_component="Disc", count=3, spacing_mm=-50)
    assert r["component"] == "Disc_LinearPattern" and r["solids"] == 3
    v = fc.ok("cad_validate", document=d, expect_length_mm=130, bbox_tolerance_ratio=0.01)
    assert v["bbox_mm"]["z"] == pytest.approx(130, abs=0.01)  # -100 到 30


def test_线性阵列_间距小于长度会重叠_被拒绝并说明(fc):
    d = _doc(fc)
    _tube(fc, d, "Seg")
    got = fc.run("cad_create_linear_pattern", document=d, source_component="Seg", count=3, spacing_mm=100)
    assert got["state"] == "FAILED" and "重叠" in got["error"] and "起点到起点" in got["error"]


def test_线性阵列_保存后能校验导出_部件数是一个(fc):
    d = _doc(fc)
    _tube(fc, d, "Seg")
    fc.ok("cad_create_linear_pattern", document=d, source_component="Seg", count=4, spacing_mm=325, component_name="Casing")
    assert fc.ok("cad_validate", document=d, expect_solids=4, expect_length_mm=1300, bbox_tolerance_ratio=0.01)["passed"]
    out = fc.ok("cad_export", document=d, formats=["STEP", "GLB"])
    glb = next(f for f in out["files"] if f["format"] == "GLB")
    assert glb["reimport_parts"] == 1  # 阵列算一个部件


# ---------------------------------------------------------------- 移动

def _fan_like(fc, d):
    _tube(fc, d, "Casing", z=40, height=1300)
    fc.ok("cad_create_primitive", document=d, component_name="Hub", primitive_type="cylinder", parameters={"radius": 90, "height": 100}, position={"z": -50})
    fc.ok("cad_create_primitive", document=d, component_name="Cone", primitive_type="cone", parameters={"radius1": 90, "radius2": 0, "height": 160}, position={"z": -160})
    fc.ok("cad_assemble", document=d, assembly_name="Asm", components=["Casing", "Hub", "Cone"], mode="compound")


def test_移动_装配体跟着更新_返回移动前后的范围(fc):
    d = _doc(fc)
    _fan_like(fc, d)
    before = fc.ok("cad_validate", document=d)
    assert before["bbox_mm"]["z"] == pytest.approx(1500, abs=0.01)  # -160 到 1340
    r = fc.ok("cad_move_component", document=d, component_names=["Hub", "Cone"], offset={"z": 210})
    by = {m["component"]: m for m in r["moved"]}
    assert by["Hub"]["z_before"] == [-50, 50] and by["Hub"]["z_after"] == [160, 260]
    after = fc.ok("cad_validate", document=d)
    assert after["bbox_mm"]["z"] == pytest.approx(1300, abs=0.01)  # 40 到 1340，部件进了机匣


def test_移动_移阵列本身_源组件不动_阵列实体数不变(fc):
    d = _doc(fc)
    fc.ok("cad_create_primitive", document=d, component_name="Disc", primitive_type="cylinder", parameters={"radius": 100, "height": 30}, position={"z": 0})
    fc.ok("cad_create_linear_pattern", document=d, source_component="Disc", count=3, spacing_mm=50, component_name="Stack")
    r = fc.ok("cad_move_component", document=d, component_names=["Stack"], offset={"z": 500})
    assert r["moved"][0]["z_after"] == [500, 630] and r["solids"] == 3


def test_移动_同时移动阵列和它的源会位移两次_被拒绝(fc):
    d = _doc(fc)
    fc.ok("cad_create_primitive", document=d, component_name="Disc", primitive_type="cylinder", parameters={"radius": 100, "height": 30})
    fc.ok("cad_create_linear_pattern", document=d, source_component="Disc", count=3, spacing_mm=50, component_name="Stack")
    got = fc.run("cad_move_component", document=d, component_names=["Stack", "Disc"], offset={"z": 10})
    assert got["state"] == "FAILED" and "位移两次" in got["error"]


def test_移动_组件不存在有明确错误(fc):
    d = _doc(fc)
    assert "不存在" in fc.run("cad_move_component", document=d, component_names=["Ghost"], offset={"z": 1})["error"]


def test_移动后保存的文件重新打开仍在新位置(fc):
    d = _doc(fc)
    fc.ok("cad_create_primitive", document=d, component_name="A", primitive_type="box", parameters={"length": 10, "width": 10, "height": 10})
    fc.ok("cad_create_primitive", document=d, component_name="B", primitive_type="box", parameters={"length": 10, "width": 10, "height": 10}, position={"x": 50})
    fc.ok("cad_move_component", document=d, component_names=["A"], offset={"x": 5, "y": 7})
    r = fc.ok("cad_move_component", document=d, component_names=["B"], offset={"z": 3})
    assert r["moved"][0]["z_after"] == [3, 13]
    assert fc.ok("cad_validate", document=d, component_name="A")["bbox_mm"]["x"] == pytest.approx(10, abs=0.01)


# ---------------------------------------------------------------- 管体开窗

def test_管体开窗_体积按剩余扇形计算_保存后有效(fc):
    d = _doc(fc)
    full = _tube(fc, d, "Full")
    cut = _tube(fc, d, "Cut", open_angle_deg=120)
    assert cut["valid"] and cut["solids"] == 1
    assert cut["volume_mm3"] == pytest.approx(full["volume_mm3"] * (240 / 360), rel=1e-3)


def test_管体开窗_窗口朝负Y_露出里面的东西(fc):
    d = _doc(fc)
    r = _tube(fc, d, "Cut", open_angle_deg=120)
    # 窗口中心在 -Y：管壁只占 +Y 一侧和两边，-Y 方向的最远点被切掉，所以 Y 向范围小于完整外径
    assert r["bbox_mm"]["y"] < 700 - 1
    assert r["bbox_mm"]["x"] == pytest.approx(700, abs=0.5)


def test_校验_外径对账_开窗后窗口一侧小于外径是正常的_超出或整体偏小仍然失败(fc):
    d = _doc(fc)
    _tube(fc, d, "Cut", outer=350, inner=345, height=100, open_angle_deg=120)  # X 向 700，Y 向约 525（-Y 一侧被切掉）
    ok = fc.ok("cad_validate", document=d, expect_bbox_diameter_mm=700, bbox_tolerance_ratio=0.02)
    assert ok["passed"] is True and ok["bbox_mm"]["y"] < 700 * 0.98

    # 期望外径比实际最大尺寸小：任何方向超出都失败
    over = fc.run("cad_validate", document=d, expect_bbox_diameter_mm=600, bbox_tolerance_ratio=0.02)
    assert over["state"] == "FAILED" and "超过期望外径" in over["error"]
    # 期望外径比实际最大尺寸大：最大的方向也够不到，失败，并写出两个方向的实际值
    under = fc.run("cad_validate", document=d, expect_bbox_diameter_mm=800, bbox_tolerance_ratio=0.02)
    assert under["state"] == "FAILED" and "最大外径 700" in under["error"] and "X 700" in under["error"]


def test_校验_外径对账_没有开窗的整圆仍然两个方向都要对上(fc):
    d = _doc(fc)
    _tube(fc, d, "Full", outer=350, inner=345, height=100)
    assert fc.ok("cad_validate", document=d, expect_bbox_diameter_mm=700, bbox_tolerance_ratio=0.01)["passed"] is True
    # 偏心的部件把 X 方向撑大：超出外径被发现
    fc.ok("cad_create_primitive", document=d, component_name="Off", primitive_type="cylinder", parameters={"radius": 20, "height": 10}, position={"x": 400})
    fc.ok("cad_assemble", document=d, assembly_name="Asm", components=["Full", "Off"], mode="compound")
    got = fc.run("cad_validate", document=d, component_name="Asm", expect_bbox_diameter_mm=700, bbox_tolerance_ratio=0.01)
    assert got["state"] == "FAILED" and "X 方向" in got["error"] and "超过期望外径" in got["error"]


def test_管体开窗_角度不合理被入参模型拒绝():
    # 拒绝发生在 MCP 入口，不会入队；这里直接测入参模型，不需要 FreeCAD
    from pydantic import ValidationError

    from freecad_mcp.schemas import CreatePrimitive

    def tube(**extra):
        return CreatePrimitive(document="D", component_name="T", primitive_type="tube", parameters={"outer_radius": 10, "inner_radius": 9, "height": 5, **extra})

    assert tube(open_angle_deg=120).parameters["open_angle_deg"] == 120
    for bad in (0, -5, 301, 360):
        with pytest.raises(ValidationError):
            tube(open_angle_deg=bad)
    with pytest.raises(ValidationError):
        CreatePrimitive(document="D", component_name="C", primitive_type="cylinder", parameters={"radius": 1, "height": 1, "open_angle_deg": 90})


# ---------------------------------------------------------------- 校验：总长与包含关系

def test_校验_总长不符_失败并给出实际值(fc):
    d = _doc(fc)
    _fan_like(fc, d)
    got = fc.run("cad_validate", document=d, expect_length_mm=1300, bbox_tolerance_ratio=0.02)
    assert got["state"] == "FAILED" and "轴向总长" in got["error"] and "1500" in got["error"]


def test_校验_部件在机匣外面_失败并写出范围_移回后通过(fc):
    d = _doc(fc)
    _fan_like(fc, d)
    spec = {"container": ["Casing"], "components": ["Hub", "Cone"]}
    got = fc.run("cad_validate", document=d, expect_within=spec)
    assert got["state"] == "FAILED"
    assert "Hub 在 Casing 之外" in got["error"] and "Cone 在 Casing 之外" in got["error"]
    assert "Z 方向 [-50, 50] 超出 [40, 1340]" in got["error"]
    fc.ok("cad_move_component", document=d, component_names=["Hub", "Cone"], offset={"z": 210})
    assert fc.ok("cad_validate", document=d, expect_within=spec)["passed"] is True


def test_校验_包含关系的容差来自容器尺寸(fc):
    d = _doc(fc)
    _tube(fc, d, "Box", height=1000)
    fc.ok("cad_create_primitive", document=d, component_name="P", primitive_type="cylinder", parameters={"radius": 10, "height": 30}, position={"z": -10})
    spec = {"container": ["Box"], "components": ["P"]}
    assert fc.run("cad_validate", document=d, expect_within=spec, bbox_tolerance_ratio=0.0)["state"] == "FAILED"
    assert fc.ok("cad_validate", document=d, expect_within=spec, bbox_tolerance_ratio=0.02)["passed"] is True  # 1000 的 2% 是 20


def test_校验_包含关系引用不存在的组件有明确错误(fc):
    d = _doc(fc)
    _tube(fc, d, "Box")
    assert "不存在" in fc.run("cad_validate", document=d, expect_within={"container": ["Box"], "components": ["Ghost"]})["error"]
