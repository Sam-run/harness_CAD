"""cad_render_preview：真实 FreeCAD 渲染，检查文件、尺寸和图像内容。"""
from pathlib import Path

import pytest

from conftest import needs_freecad
from test_fan_rotor import build_fan

pytestmark = needs_freecad

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _png_size(path: Path) -> tuple[int, int]:
    head = path.read_bytes()[:24]
    assert head[:8] == PNG_MAGIC, f"{path.name} 不是 PNG"
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


def test_圆柱_默认渲染四个视角_文件有效且不是空白(fc):
    fc.ok("cad_create_document", document="Cyl")
    fc.ok("cad_create_primitive", document="Cyl", component_name="Hub", primitive_type="cylinder", parameters={"radius": 250, "height": 120})
    out = fc.ok("cad_render_preview", document="Cyl")
    assert [f["view"] for f in out["files"]] == ["iso", "front", "side", "top"]
    assert out["component"] == "Hub" and out["valid"]
    for f in out["files"]:
        path = Path(f["path"])
        assert path.parent.name == "previews" and path.name == f"Cyl_{f['view']}.png"
        assert f["bytes"] == path.stat().st_size > 2000
        assert _png_size(path) == (f["width"], f["height"]) == (640, 640)
        assert f["coverage"] > 0.02, f"{f['view']} 几乎是空白"


def test_只渲染指定视角_且不修改文档(fc):
    fc.ok("cad_create_document", document="Cyl")
    fc.ok("cad_create_primitive", document="Cyl", component_name="Hub", primitive_type="cylinder", parameters={"radius": 250, "height": 120})
    doc_file = fc.workdir / "Cyl.FCStd"
    before = doc_file.read_bytes()
    out = fc.ok("cad_render_preview", document="Cyl", views=["top"])
    assert [f["view"] for f in out["files"]] == ["top"]
    assert not (fc.workdir / "previews" / "Cyl_iso.png").exists()
    assert doc_file.read_bytes() == before, "预览不应改动模型文件"


def test_重复渲染覆盖同名文件_不报错(fc):
    fc.ok("cad_create_document", document="Cyl")
    fc.ok("cad_create_primitive", document="Cyl", component_name="Hub", primitive_type="cylinder", parameters={"radius": 100, "height": 50})
    fc.ok("cad_render_preview", document="Cyl", views=["iso"])
    again = fc.ok("cad_render_preview", document="Cyl", views=["iso"])
    assert Path(again["files"][0]["path"]).exists()


def test_文档不存在_返回明确错误(fc):
    got = fc.run("cad_render_preview", document="Nope")
    assert got["state"] == "FAILED" and "不存在" in got["error"]


def test_风扇转子_俯视图能看到叶片(fc):
    build_fan(fc, name="FanP", count=8)
    out = fc.ok("cad_render_preview", document="FanP", views=["top", "iso"])
    assert out["solids"] == 1 and out["facets"] > 1000
    top = next(f for f in out["files"] if f["view"] == "top")
    front = next(f for f in out["files"] if f["view"] == "iso")
    x0, y0, x1, y1 = top["content_bbox_px"]
    # 俯视图沿转轴看，风扇是个圆：内容铺满画面（边距 5%），宽高相等
    assert (x1 - x0) > 0.9 * top["width"] and (y1 - y0) > 0.9 * top["height"]
    assert abs((x1 - x0) - (y1 - y0)) <= 4
    # 8 片窄叶片加轮毂，覆盖率不高，但明显不是空白，也比只剩轮毂的图大
    assert top["coverage"] > 0.05 and front["coverage"] > 0.05


def test_侧视图里风扇是扁平的_正交投影保持真实比例(fc):
    build_fan(fc, name="FanS", count=8)
    out = fc.ok("cad_render_preview", document="FanS", views=["front"])
    x0, y0, x1, y1 = out["files"][0]["content_bbox_px"]
    width, height = x1 - x0, y1 - y0
    # 风扇直径 1800，轴向（叶片扭转后）厚度远小于直径：正视图又宽又扁
    assert width > 0.9 * out["files"][0]["width"]
    assert height < width * 0.3
