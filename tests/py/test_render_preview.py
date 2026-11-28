"""cad_render_preview：真实 FreeCAD 渲染，检查文件、尺寸和图像内容。"""
import struct
import zlib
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
    assert out["axial"] is False  # 扁平的模型仍然是 Z 轴向上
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


def _ink_columns(path: Path) -> list[int]:
    """每一列里非白色像素的个数（纯标准库解 PNG：matplotlib 写的是 8 位 RGBA、无交错）。"""
    data = path.read_bytes()
    pos, idat, width, height, kind_code = 8, b"", 0, 0, 6
    while pos < len(data):
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + size]
        pos += 12 + size
        if kind == b"IHDR":
            width, height = struct.unpack(">II", body[:8])
            kind_code = body[9]
        elif kind == b"IDAT":
            idat += body
    bpp = 4 if kind_code == 6 else 3
    raw, stride = zlib.decompress(idat), width * bpp
    columns, previous = [0] * width, bytearray(stride)
    for row in range(height):
        base = row * (stride + 1)
        mode, line = raw[base], bytearray(raw[base + 1:base + 1 + stride])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = previous[i]
            c = previous[i - bpp] if i >= bpp else 0
            if mode == 1:
                line[i] = (line[i] + a) & 255
            elif mode == 2:
                line[i] = (line[i] + b) & 255
            elif mode == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif mode == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        for x in range(width):
            if min(line[x * bpp:x * bpp + 3]) < 240:
                columns[x] += 1
        previous = line
    return columns


def test_沿Z细长的模型_转轴水平_Z小端在画面左边(fc):
    # 尖端在 Z=0 的细长圆锥：Z 小端（进气端）尖，Z 大端宽。正视和等轴测里尖端都应在左边
    fc.ok("cad_create_document", document="Spike")
    fc.ok("cad_create_primitive", document="Spike", component_name="Cone", primitive_type="cone", parameters={"radius1": 0, "radius2": 100, "height": 500})
    out = fc.ok("cad_render_preview", document="Spike", views=["front", "iso"])
    assert out["axial"] is True
    for f in out["files"]:
        columns = _ink_columns(Path(f["path"]))
        left, top, right, bottom = f["content_bbox_px"]
        span = right - left + 1
        edge = max(span // 5, 1)
        tip_side, wide_side = sum(columns[left:left + edge]), sum(columns[right - edge + 1:right + 1])
        assert tip_side < 0.5 * wide_side, f"{f['view']}：左端应是尖端，左 {tip_side} / 右 {wide_side}"
        # 转轴水平：内容明显比高宽（500 长、200 径）
        assert (right - left) > 1.5 * (bottom - top), f"{f['view']}：转轴应当是水平的 {f['content_bbox_px']}"
