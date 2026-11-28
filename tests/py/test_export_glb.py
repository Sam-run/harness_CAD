"""按部件导出 GLB：真实 FreeCAD，装配体的每个直接子组件是 GLB 里的一个节点。"""
import sys
from pathlib import Path

import pytest

from conftest import needs_freecad

pytestmark = needs_freecad

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runtime" / "freecad" / "geometry"))
import glb  # noqa: E402


def build(fc, name="Asm", mode="compound", with_pattern=True):
    fc.ok("cad_create_document", document=name, parameters={"blade_count": 6.0})
    fc.ok("cad_create_primitive", document=name, component_name="Hub", primitive_type="cylinder", parameters={"radius": 50, "height": 40})
    fc.ok("cad_create_primitive", document=name, component_name="Shaft", primitive_type="cylinder", parameters={"radius": 10, "height": 200}, position={"z": -80})
    parts = ["Hub", "Shaft"]
    if with_pattern:
        fc.ok("cad_create_blade", document=name, component_name="Blade", hub_radius=50, tip_radius=120, root_chord=30, tip_chord=20, thickness_ratio=0.12, twist_deg=20)
        fc.ok("cad_create_pattern", document=name, component_name="BladeArray", source_component="Blade", count=6)
        parts.append("BladeArray")
    return fc.ok("cad_assemble", document=name, assembly_name="Rotor", components=parts, mode=mode)


def test_装配体按部件导出_每个直接子组件一个节点_阵列算一个部件(fc):
    build(fc)
    out = fc.ok("cad_export", document="Asm", formats=["STL", "GLB"])
    files = {f["format"]: f for f in out["files"]}
    g = files["GLB"]
    assert Path(g["path"]).name == "Asm.glb" and g["bytes"] > 0
    assert g["reimport_parts"] == 3
    assert [(p["name"], p["solids"]) for p in g["parts"]] == [("Hub", 1), ("Shaft", 1), ("BladeArray", 6)]
    # GLB 和 STL 用同一组网格参数：STL 的面片数等于 GLB 之和减去接合面上成对去掉的内部面片
    assert g["reimport_facets"] == files["STL"]["reimport_facets"] + files["STL"]["internal_facets_removed"]
    assert sum(p["facets"] for p in g["parts"]) == g["reimport_facets"]


def test_GLB读回的几何_部件名_附加信息_体积_包围盒都对(fc):
    build(fc)
    path = Path(fc.ok("cad_export", document="Asm", formats=["GLB"])["files"][0]["path"])
    doc = glb.read_glb(path)
    parts = {p["name"]: p for p in doc["parts"]}
    assert parts["Hub"]["extras"]["solids"] == 1 and parts["BladeArray"]["extras"]["solids"] == 6
    assert parts["Hub"]["extras"]["volume_mm3"] == pytest.approx(3.14159265 * 50**2 * 40, rel=1e-4)
    # 坐标保持毫米：圆柱 Hub 半径 50、高 40
    xs = [v[0] for v in parts["Hub"]["vertices"]]
    zs = [v[2] for v in parts["Hub"]["vertices"]]
    assert min(xs) == pytest.approx(-50, abs=0.1) and max(xs) == pytest.approx(50, abs=0.1)
    assert (max(zs) - min(zs)) == pytest.approx(40, abs=0.1)
    # 面片朝外：网格体积接近实体体积（粗网格略小）
    ratio = glb.signed_volume(parts["Hub"]["vertices"], parts["Hub"]["faces"]) / parts["Hub"]["extras"]["volume_mm3"]
    assert 0.98 < ratio <= 1.0
    # 根节点把毫米、Z 向上转成米、Y 向上
    root = doc["json"]["nodes"][0]
    assert root["scale"] == [0.001, 0.001, 0.001] and root["extras"]["source_up"] == "Z"


def test_融合装配_按参与融合的组件分部件(fc):
    build(fc, name="Fused", mode="fuse")
    g = next(f for f in fc.ok("cad_export", document="Fused", formats=["GLB"])["files"])
    assert [p["name"] for p in g["parts"]] == ["Hub", "Shaft", "BladeArray"]


def test_单个组件作为最终组件_导出成只有一个节点的GLB(fc):
    fc.ok("cad_create_document", document="One")
    fc.ok("cad_create_primitive", document="One", component_name="Box", primitive_type="box", parameters={"length": 10, "width": 20, "height": 30})
    g = fc.ok("cad_export", document="One", formats=["GLB"])["files"][0]
    assert g["reimport_parts"] == 1 and g["parts"][0]["name"] == "Box" and g["reimport_facets"] == 12


def test_指定组件导出_按那个组件自己的子组件分部件(fc):
    build(fc)
    g = fc.ok("cad_export", document="Asm", formats=["GLB"], component_name="Hub")["files"][0]
    assert [p["name"] for p in g["parts"]] == ["Hub"]


def test_GLB已存在需要确认才能覆盖(fc):
    build(fc, with_pattern=False)
    fc.ok("cad_export", document="Asm", formats=["GLB"])
    again = fc.run("cad_export", document="Asm", formats=["GLB"])
    assert again["state"] == "FAILED" and "Asm.glb" in again["error"] and "overwrite=true" in again["error"]
    assert fc.run("cad_export", document="Asm", formats=["GLB"], overwrite=True)["state"] == "COMPLETED"


def test_三种旧格式的导出不受影响_不带GLB时不生成glb文件(fc):
    build(fc, with_pattern=False)
    out = fc.ok("cad_export", document="Asm", formats=["FCStd", "STEP", "STL"])
    assert {f["format"] for f in out["files"]} == {"FCStd", "STEP", "STL"}
    assert not (Path(out["files"][0]["path"]).parent / "Asm.glb").exists()


def _step_products(path):
    """读 STEP 文本里的产品名和装配关系条数：别的 CAD 软件打开后装配树就是由它们构成的。"""
    import re

    text = Path(path).read_text(errors="ignore")
    return re.findall(r"= PRODUCT\('([^']*)'", text), text.count("NEXT_ASSEMBLY_USAGE_OCCURRENCE")


def test_STEP带装配结构_每个部件一个产品_名字和GLB部件一致(fc):
    build(fc)
    out = fc.ok("cad_export", document="Asm", formats=["STEP", "GLB"])
    files = {f["format"]: f for f in out["files"]}
    step = files["STEP"]
    names, usages = _step_products(step["path"])
    # 根产品是文档名，其后是每个直接子组件，名字与 GLB 的部件一致
    assert names[0] == "Asm"
    assert sorted(names[1:]) == sorted(p["name"] for p in files["GLB"]["parts"])
    assert usages == 3
    assert step["reimport_parts"] == 3 and step["reimport_solids"] == 8 and step["reimport_valid"]


def test_STEP_融合装配仍导出融合后的单个产品_不拆开(fc):
    # fuse 的目的是得到融合后的实体，拆成零件会让别的 CAD 软件里得到未融合的结果
    build(fc, name="Fused", mode="fuse")
    step = fc.ok("cad_export", document="Fused", formats=["STEP"])["files"][0]
    names, usages = _step_products(step["path"])
    assert len(names) == 1 and usages == 0 and step["reimport_parts"] == 1


def test_STEP_单个组件_只有一个产品_不带装配关系(fc):
    fc.ok("cad_create_document", document="One")
    fc.ok("cad_create_primitive", document="One", component_name="Box", primitive_type="box", parameters={"length": 10, "width": 20, "height": 30})
    step = fc.ok("cad_export", document="One", formats=["STEP"])["files"][0]
    names, usages = _step_products(step["path"])
    assert names == ["Box"] and usages == 0
    assert step["reimport_parts"] == 1 and step["reimport_solids"] == 1 and step["reimport_valid"]
