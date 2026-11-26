"""MVP 验收对象：轴流风扇转子（设计文档 15）。直径 1800、轮毂 500、24 片叶片、扭转 25°。"""
from pathlib import Path

import pytest

from conftest import needs_freecad

pytestmark = needs_freecad

PARAMS = {"fan_diameter": 1800.0, "hub_diameter": 500.0, "hub_height": 120.0, "blade_count": 24.0, "twist": 25.0}


def build_fan(fc, name="Fan", count=24):
    params = dict(PARAMS, blade_count=float(count))
    fc.ok("cad_create_document", document=name, parameters=params)
    fc.ok("cad_create_primitive", document=name, component_name="Hub", primitive_type="cylinder",
          parameters={"radius": 250, "height": 120}, position={"z": -60})
    fc.ok("cad_create_primitive", document=name, component_name="Shaft", primitive_type="cylinder",
          parameters={"radius": 60, "height": 400}, position={"z": -200})
    blade = fc.ok("cad_create_blade", document=name, component_name="Blade", hub_radius=250, tip_radius=900,
                  root_chord=120, tip_chord=80, thickness_ratio=0.12, twist_deg=25)
    pattern = fc.ok("cad_create_pattern", document=name, component_name="BladeArray", source_component="Blade", count=count)
    rotor = fc.ok("cad_assemble", document=name, assembly_name="Rotor", components=["Hub", "Shaft", "BladeArray"])
    return blade, pattern, rotor


def test_风扇转子_24叶片_一个有效实体_包围盒等于风扇直径(fc):
    blade, pattern, rotor = build_fan(fc)
    assert blade["valid"] and blade["solids"] == 1 and blade["volume_mm3"] > 0
    # 叶片的关键参数应绑定到全局参数表，才能"改参数后重算"
    assert {"HubRadius", "TipRadius", "TwistDeg"} <= set(blade["bound_to_params"])
    assert pattern["solids"] == 24 and pattern["valid"]
    assert rotor["valid"] and rotor["solids"] == 1
    assert rotor["bbox_mm"]["x"] == pytest.approx(1800, rel=0.01)
    assert rotor["bbox_mm"]["y"] == pytest.approx(1800, rel=0.01)

    v = fc.ok("cad_validate", document="Fan", expect_solids=1, expect_bbox_diameter_mm=1800, bbox_tolerance_ratio=0.02)
    assert v["passed"] and v["component"] == "Rotor"


def test_修改叶片数量后重算_仍是有效的单一实体_体积变化(fc):
    build_fan(fc, count=24)
    before = fc.ok("cad_validate", document="Fan", expect_solids=1)["volume_mm3"]
    changed = fc.ok("cad_modify_component", document="Fan", component_name="Params", parameters={"blade_count": 20})
    assert changed["changed"] == {"blade_count": 20}
    assert changed["valid"] and changed["solids"] == 1
    after = fc.ok("cad_validate", document="Fan", expect_solids=1)["volume_mm3"]
    assert after < before, "叶片变少，体积应该减小"
    # 一片叶片的体积约占总量的差值/4
    assert (before - after) > 0


def test_修改叶片数量也能在导出之后生效(fc):
    build_fan(fc, count=24)
    fc.ok("cad_modify_component", document="Fan", component_name="Params", parameters={"blade_count": 12})
    out = fc.ok("cad_export", document="Fan", formats=["STEP"])
    step = out["files"][0]
    assert step["reimport_solids"] == 1 and step["reimport_valid"]


def test_修改不存在的参数_叶片被全局参数驱动的属性不能直接改(fc):
    build_fan(fc)
    bad = fc.run("cad_modify_component", document="Fan", component_name="Params", parameters={"nope": 1})
    assert bad["state"] == "FAILED" and "nope" in bad["error"] and "fan_diameter" in bad["error"]
    driven = fc.run("cad_modify_component", document="Fan", component_name="Blade", parameters={"TipRadius": 800})
    assert driven["state"] == "FAILED" and "Params" in driven["error"]


def test_修改后几何无效时不会覆盖原文件(fc):
    build_fan(fc, count=24)
    path = fc.workdir / "Fan.FCStd"
    before = path.read_bytes()
    # 轮毂直径大于风扇直径，叶片 tip<hub，重算会失败
    got = fc.run("cad_modify_component", document="Fan", component_name="Params", parameters={"hub_diameter": 2000})
    assert got["state"] == "FAILED"
    assert path.read_bytes() == before, "失败的修改不能改动已有文件"


def test_完整导出三种格式(fc):
    build_fan(fc)
    out = fc.ok("cad_export", document="Fan", formats=["FCStd", "STEP", "STL"])
    files = {f["format"]: f for f in out["files"]}
    assert files["STEP"]["reimport_solids"] == 1
    assert files["STL"]["reimport_facets"] > 1000
    assert files["FCStd"]["reimport_objects"] >= 6
    for f in files.values():
        assert Path(f["path"]).stat().st_size > 0
    again = fc.run("cad_export", document="Fan", formats=["STEP"])
    assert again["state"] == "FAILED" and "overwrite=true" in again["error"]
    assert fc.run("cad_export", document="Fan", formats=["STEP"], overwrite=True)["state"] == "COMPLETED"
