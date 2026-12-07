"""真实 FreeCAD 的端到端流程。每个测试都会启动 freecadcmd 子进程，所以只覆盖关键路径。"""
from pathlib import Path

import pytest
from conftest import needs_freecad

pytestmark = needs_freecad


def test_圆柱_校验_导出三种格式并重新导入(fc):
    fc.ok("cad_create_document", document="Cyl", parameters={"radius": 250.0})
    r = fc.ok("cad_create_primitive", document="Cyl", component_name="Hub", primitive_type="cylinder", parameters={"radius": 250, "height": 120})
    assert r["valid"] and r["solids"] == 1
    assert r["bbox_mm"]["x"] == pytest.approx(500, abs=0.01) and r["bbox_mm"]["z"] == pytest.approx(120, abs=0.01)
    assert r["volume_mm3"] == pytest.approx(3.14159265 * 250**2 * 120, rel=1e-4)

    v = fc.ok("cad_validate", document="Cyl", expect_solids=1, expect_bbox_diameter_mm=500, bbox_tolerance_ratio=0.01)
    assert v["passed"] is True

    out = fc.ok("cad_export", document="Cyl", formats=["FCStd", "STEP", "STL"])
    files = {f["format"]: f for f in out["files"]}
    assert set(files) == {"FCStd", "STEP", "STL"}
    for f in files.values():
        assert Path(f["path"]).exists() and f["bytes"] > 0
    assert files["STEP"]["reimport_solids"] == 1 and files["STEP"]["reimport_valid"]
    assert files["STL"]["reimport_facets"] > 0 and files["STL"]["reimport_closed"]
    assert files["FCStd"]["reimport_objects"] >= 2


def test_管体_用Part_Feature承载_体积和位置正确且保存后仍在(fc):
    # FreeCAD 没有 Part::Tube 文档对象类型，回归：此前创建管体直接报 TypeError
    fc.ok("cad_create_document", document="Tube")
    r = fc.ok("cad_create_primitive", document="Tube", component_name="Sleeve", primitive_type="tube",
              parameters={"outer_radius": 50, "inner_radius": 40, "height": 100}, position={"x": 10, "y": 20, "z": 30})
    assert r["valid"] and r["solids"] == 1
    assert r["bbox_mm"]["x"] == pytest.approx(100, abs=0.01) and r["bbox_mm"]["z"] == pytest.approx(100, abs=0.01)
    assert r["volume_mm3"] == pytest.approx(3.14159265 * (50**2 - 40**2) * 100, rel=1e-4)  # 有内孔，体积是环形截面

    # 保存后重新打开仍能校验、导出，说明 Shape 已写进 FCStd
    assert fc.ok("cad_validate", document="Tube", expect_solids=1, expect_bbox_diameter_mm=100, bbox_tolerance_ratio=0.01)["passed"] is True
    out = fc.ok("cad_export", document="Tube", formats=["FCStd", "STEP"])
    step = next(f for f in out["files"] if f["format"] == "STEP")
    assert step["reimport_solids"] == 1 and step["reimport_valid"]


def test_校验失败返回明确错误_任务状态为FAILED(fc):
    fc.ok("cad_create_document", document="Cyl")
    fc.ok("cad_create_primitive", document="Cyl", component_name="Hub", primitive_type="cylinder", parameters={"radius": 250, "height": 120})
    got = fc.run("cad_validate", document="Cyl", expect_solids=3, expect_bbox_diameter_mm=1800)
    assert got["state"] == "FAILED" and got["result"] is None
    assert "实体数量 1，期望 3" in got["error"] and "包围盒" in got["error"]


def test_覆盖已有文件需要显式确认(fc):
    fc.ok("cad_create_document", document="Doc")
    got = fc.run("cad_create_document", document="Doc")
    assert got["state"] == "FAILED" and "overwrite=true" in got["error"]
    assert fc.run("cad_create_document", document="Doc", overwrite=True)["state"] == "COMPLETED"


def test_文档不存在_组件重名_组件不存在都有明确错误(fc):
    assert "不存在" in fc.run("cad_validate", document="Nope")["error"]
    fc.ok("cad_create_document", document="D")
    fc.ok("cad_create_primitive", document="D", component_name="A", primitive_type="box", parameters={"length": 1, "width": 2, "height": 3})
    assert "已存在" in fc.run("cad_create_primitive", document="D", component_name="A", primitive_type="box", parameters={"length": 1, "width": 2, "height": 3})["error"]
    assert "不存在" in fc.run("cad_assemble", document="D", assembly_name="X", components=["A", "Ghost"])["error"]


# ---------------------------------------------------------------- 实体数不符时的部件明细


def _three_parts(fc, name: str) -> None:
    """A 是 6 个实体的圆周阵列，B 是 3 个实体的线性阵列，C 是单个圆柱。compound 装配共 10 个。"""
    fc.ok("cad_create_document", document=name)
    for part in ("A", "B", "C"):
        fc.ok("cad_create_primitive", document=name, component_name=part, primitive_type="cylinder", parameters={"radius": 5, "height": 10})
    fc.ok("cad_create_pattern", document=name, source_component="A", count=6, component_name="APat")
    fc.ok("cad_create_linear_pattern", document=name, source_component="B", count=3, spacing_mm=30, component_name="BLin")


def test_实体数不符_装配体按部件列出实际值和计划值_有出入的在前(fc):
    _three_parts(fc, "Asm")
    fc.ok("cad_assemble", document="Asm", assembly_name="Whole", components=["APat", "BLin", "C"], mode="compound")
    # 计划以为 BLin 只有 2 个：总数期望 9，部件期望里 BLin 写 2，其余与实际一致
    got = fc.run("cad_validate", document="Asm", component_name="Whole", expect_solids=9, expect_part_solids={"APat": 6, "BLin": 2, "C": 1})
    assert got["state"] == "FAILED"
    assert "实体数量 10，期望 9。各部件实体数：BLin 3 个（计划 2 个），其余 2 个与计划一致" in got["error"]
    assert "；" not in got["error"].split("几何检查未通过：", 1)[1], "只有一个失败项，不能被拆成两项"


def test_实体数不符_部件都与计划一致时说明总数的差别不在部件上(fc):
    _three_parts(fc, "Asm")
    fc.ok("cad_assemble", document="Asm", assembly_name="Whole", components=["APat", "BLin", "C"], mode="compound")
    got = fc.run("cad_validate", document="Asm", component_name="Whole", expect_solids=11, expect_part_solids={"APat": 6, "BLin": 3, "C": 1})
    assert "实体数量 10，期望 11。各部件实体数都与计划一致（3 个部件）" in got["error"]


def test_实体数不符_计划推算不出来的部件单独标明(fc):
    _three_parts(fc, "Asm")
    fc.ok("cad_assemble", document="Asm", assembly_name="Whole", components=["APat", "BLin", "C"], mode="compound")
    got = fc.run("cad_validate", document="Asm", component_name="Whole", expect_solids=9, expect_part_solids={"APat": 6, "C": 1})
    assert "BLin 3 个（计划推算不出来）" in got["error"]


def test_实体数不符_没有部件明细时和以前一样只有总数(fc):
    _three_parts(fc, "Asm")
    fc.ok("cad_assemble", document="Asm", assembly_name="Whole", components=["APat", "BLin", "C"], mode="compound")
    got = fc.run("cad_validate", document="Asm", component_name="Whole", expect_solids=9)
    # 没给计划值，每个部件都是“推算不出来”，不会冒出“计划 N 个”
    assert "实体数量 10，期望 9。各部件实体数：" in got["error"]
    assert "APat 6 个（计划推算不出来）" in got["error"] and "（计划 " not in got["error"]


def test_实体数不符_单个组件不列部件明细(fc):
    _three_parts(fc, "Asm")
    got = fc.run("cad_validate", document="Asm", component_name="APat", expect_solids=5, expect_part_solids={"APat": 6})
    assert got["error"].endswith("实体数量 6，期望 5")


def test_实体数不符_融合装配标明是融合前的部件实体数(fc):
    _three_parts(fc, "Asm")
    # B（3 个线性排开，不相接）和 C（原点）：融合后互不相交的仍各算一个，总数 4
    fc.ok("cad_assemble", document="Asm", assembly_name="Fused", components=["BLin", "C"], mode="fuse")
    got = fc.run("cad_validate", document="Asm", component_name="Fused", expect_solids=1, expect_part_solids={"BLin": 3, "C": 1})
    assert got["state"] == "FAILED"
    assert "融合前各部件实体数都与计划一致（2 个部件）" in got["error"]


def test_实体数通过时不受部件明细影响(fc):
    _three_parts(fc, "Asm")
    fc.ok("cad_assemble", document="Asm", assembly_name="Whole", components=["APat", "BLin", "C"], mode="compound")
    out = fc.ok("cad_validate", document="Asm", component_name="Whole", expect_solids=10, expect_part_solids={"APat": 99})
    assert out["passed"] is True and out["solids"] == 10, "部件明细不参与通过与否"
