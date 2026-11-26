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
