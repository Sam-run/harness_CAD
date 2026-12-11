"""导出的 FCStd 里补的界面文件（GuiDocument.xml、ShapeAppearance*）：颜色和视角要和网页预览一致。

前三个用例是纯 Python。相机和 zip 顺序的用例需要 freecadcmd。最后一个用 GUI 版 FreeCAD 把颜色读回来，没有 GUI 版时跳过。
"""

import re
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from conftest import FREECAD, needs_freecad

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "runtime" / "freecad"), str(ROOT / "runtime" / "freecad" / "geometry")]
import script_runner  # noqa: E402

GUI_BIN = Path(FREECAD).with_name("freecad")
needs_gui = pytest.mark.skipif(not GUI_BIN.exists(), reason="本机没有 GUI 版 FreeCAD")


def test_配色和网页查看器的PALETTE完全一致():
    """网页里每个零件的颜色来自 client-src/model.js 的 PALETTE，这里改了一边没改另一边，下载的文件就和网页对不上。"""
    source = (ROOT / "client-src" / "model.js").read_text(encoding="utf-8")
    palette = re.search(r"export const PALETTE = \[(.*?)\]", source).group(1)
    assert tuple(re.findall(r"'(#[0-9a-fA-F]{6})'", palette)) == script_runner.PALETTE


def test_轮廓线颜色和网页查看器一致():
    source = (ROOT / "client-src" / "viewer.js").read_text(encoding="utf-8")
    edge = re.search(r"EdgesGeometry\(geometry, 40\),\s*new LineBasicMaterial\(\{ color: (0x[0-9a-fA-F]+)", source).group(1)
    assert "#" + edge[2:].rjust(6, "0") == script_runner.EDGE_COLOR


def test_网页默认等轴测方向和脚本里的常量一致():
    source = (ROOT / "client-src" / "views.js").read_text(encoding="utf-8")
    toward = re.search(r"iso: \[([-\d., ]+)\],\s*front:", source).group(1)
    assert tuple(float(x) for x in toward.split(",")) == script_runner.UPRIGHT_ISO_TOWARD


def test_ShapeAppearance二进制布局():
    """布局取自 FreeCAD 1.1 自己保存的文件：数量、四个 ARGB 颜色、六个 float 的头部。漫反射色在第二个颜色位。"""
    data = script_runner._shape_appearance("#6f95c4")
    assert len(data) == 40
    assert struct.unpack("<I", data[:4])[0] == 1
    assert struct.unpack("<I", data[8:12])[0] == 0x6F95C4FF
    assert struct.unpack("<f", data[20:24])[0] == pytest.approx(0.9)


@needs_freecad
def test_GuiDocument排在它引用的数据文件之前_相机瞄准模型中心(tmp_path):
    """FreeCAD 按 zip 顺序读条目，GuiDocument.xml 排在后面时颜色数据会被丢掉。相机也要对准零件的包围盒中心。"""
    script = tmp_path / "make.py"
    script.write_text(
        f"""
import sys, types, zipfile, re
sys.path[:0] = [{str(ROOT / 'runtime' / 'freecad')!r}, {str(ROOT / 'runtime' / 'freecad' / 'geometry')!r}]
import FreeCAD, Part
from pathlib import Path
import script_runner as sr
from pivy import coin

doc = FreeCAD.newDocument("M")
objs = []
for i, (name, x) in enumerate((("A", 0), ("B", 5000), ("C", 9000))):
    o = doc.addObject("Part::Feature", name)
    o.Shape = Part.makeBox(800, 600, 400, FreeCAD.Vector(x, 0, 0))
    objs.append(o)
doc.recompute()
H = types.SimpleNamespace(PARTS={{o.Name: (o.Shape, "") for o in objs}})
path = Path({str(tmp_path / 'm.FCStd')!r})
doc.saveAs(str(path))
print("RESULT written", sr._add_gui_document(path, H, objs))
z = zipfile.ZipFile(path)
names = z.namelist()
print("RESULT order_ok", names.index("GuiDocument.xml") < min(names.index(n) for n in names if n.startswith("ShapeAppearance")))
xml = z.read("GuiDocument.xml").decode()
print("RESULT providers", xml.count("<ViewProvider "))
txt = re.search(r'settings="([^"]*)"', xml).group(1).replace("&#10;", "\\n")
inp = coin.SoInput(); inp.setBuffer(txt)
cam = coin.SoDB.readAll(inp).getChild(0)
rot = cam.orientation.getValue()
pos = cam.position.getValue().getValue()
look = rot.multVec(coin.SbVec3f(0, 0, -1)).getValue()
up = rot.multVec(coin.SbVec3f(0, 1, 0)).getValue()
focal = cam.focalDistance.getValue()
aim = [pos[i] + look[i] * focal for i in range(3)]
c = Part.makeCompound([o.Shape for o in objs]).BoundBox.Center
print("RESULT aim_off", ((aim[0]-c.x)**2 + (aim[1]-c.y)**2 + (aim[2]-c.z)**2) ** 0.5)
# 相机在 +X、-Y、+Z 一侧，屏幕朝上偏 +Z
print("RESULT toward", [round(-v, 3) for v in look])
print("RESULT up_z", up[2])
print("RESULT height_ok", cam.height.getValue() >= Part.makeCompound([o.Shape for o in objs]).BoundBox.DiagonalLength)
""",
        encoding="utf-8",
    )
    run = subprocess.run([FREECAD, str(script)], capture_output=True, text=True, timeout=120)
    got = dict(line[len("RESULT "):].split(" ", 1) for line in run.stdout.splitlines() if line.startswith("RESULT "))
    assert got.get("written") == "True", run.stdout[-800:] + run.stderr[-800:]
    assert got["order_ok"] == "True"
    assert got["providers"] == "3"
    # 相机位置只写 6 位有效数字，坐标到万的量级时精度约 0.01 mm，而视野高度有上万毫米，0.1 mm 的偏差看不出来
    assert float(got["aim_off"]) < 0.1
    toward = eval(got["toward"])  # noqa: S307  上面脚本自己打印的列表
    assert toward[0] > 0 and toward[1] < 0 and toward[2] > 0
    assert float(got["up_z"]) > 0.8
    assert got["height_ok"] == "True"


@needs_gui
def test_GUI读回的零件颜色就是网页上的颜色(tmp_path):
    """用 GUI 版 FreeCAD 打开补过界面文件的 FCStd，每个零件的颜色要等于网页给它的颜色，轮廓线色和可见性也要对。"""
    build = tmp_path / "build.py"
    build.write_text(
        f"""
import sys, types
sys.path[:0] = [{str(ROOT / 'runtime' / 'freecad')!r}, {str(ROOT / 'runtime' / 'freecad' / 'geometry')!r}]
import FreeCAD, Part
from pathlib import Path
import script_runner as sr
doc = FreeCAD.newDocument("M")
objs = []
for i in range(12):  # 超过 10 个，检查色板循环
    o = doc.addObject("Part::Feature", f"P{{i}}")
    o.Shape = Part.makeBox(10, 10, 10, FreeCAD.Vector(i * 20, 0, 0))
    objs.append(o)
doc.recompute()
H = types.SimpleNamespace(PARTS={{o.Name: (o.Shape, "") for o in objs}})
path = Path({str(tmp_path / 'g.FCStd')!r})
doc.saveAs(str(path))
sr._add_gui_document(path, H, objs)
""",
        encoding="utf-8",
    )
    subprocess.run([FREECAD, str(build)], capture_output=True, text=True, timeout=120, check=True)

    out = tmp_path / "gui.out"
    read = tmp_path / "read.py"
    read.write_text(
        f"""
import os
import FreeCAD
doc = FreeCAD.openDocument({str(tmp_path / 'g.FCStd')!r})
with open({str(out)!r}, "w") as f:
    for o in doc.Objects:
        vo = o.ViewObject
        shape = "#%02x%02x%02x" % tuple(round(v * 255) for v in vo.ShapeColor[:3])
        line = "#%02x%02x%02x" % tuple(round(v * 255) for v in vo.LineColor[:3])
        f.write(f"{{o.Name}} {{shape}} {{line}} {{vo.Visibility}}\\n")
os._exit(0)
""",
        encoding="utf-8",
    )
    subprocess.run([str(GUI_BIN), str(read)], capture_output=True, text=True, timeout=120)
    rows = [line.split() for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 12
    for i, (name, shape, line, visible) in enumerate(rows):
        assert name == f"P{i}"
        assert shape == script_runner.PALETTE[i % len(script_runner.PALETTE)], name
        assert line == script_runner.EDGE_COLOR, name
        assert visible == "True", name
