"""零件穿插检查（script_runner._overlaps）和扁平模型的预览视角。检查本身用假零件，不需要 FreeCAD；
最后几条经 cad_run_script 用真实 FreeCAD 跑，没有安装时跳过。

背景：一次户型任务里，次卧地板整块落在主卧地板里（重叠 10 m²）、冰箱压进中岛、衣柜压在床上，连通性检查全都报“连通”，
模型看到的预览图只有正视和斜视，也看不出来。
"""

import sys
from pathlib import Path

import pytest
from conftest import needs_freecad

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "runtime" / "freecad" / "geometry"))
sys.path.insert(0, str(ROOT / "runtime" / "freecad"))
import script_runner as SR


class BB:
    def __init__(self, lo, hi):
        self.XMin, self.YMin, self.ZMin = lo
        self.XMax, self.YMax, self.ZMax = hi
        self.Center = type("C", (), {"x": (lo[0] + hi[0]) / 2, "y": (lo[1] + hi[1]) / 2, "z": (lo[2] + hi[2]) / 2})()


class Box:
    """轴对齐长方体。common 记次数，便于确认哪些零件对真的算过布尔交集。"""

    calls = 0

    def __init__(self, lo, hi, faces=6, fail=False):
        self.lo, self.hi, self.fail = lo, hi, fail
        self.BoundBox = BB(lo, hi)
        self.Faces = [None] * faces
        self.Volume = (hi[0] - lo[0]) * (hi[1] - lo[1]) * (hi[2] - lo[2])

    def common(self, other):
        Box.calls += 1
        if self.fail or other.fail:
            raise RuntimeError("OCC 失败")
        lo = tuple(max(a, b) for a, b in zip(self.lo, other.lo))
        hi = tuple(min(a, b) for a, b in zip(self.hi, other.hi))
        if any(h <= low for h, low in zip(hi, lo)):
            empty = Box((0, 0, 0), (0, 0, 0))
            return empty
        return Box(lo, hi)


class H:
    def __init__(self, parts):
        self.PARTS = {name: (shape, "") for name, shape in parts.items()}


def setup_function():
    Box.calls = 0


def test_整块压在另一块里_按较小零件的占比报出():
    parts = {"Master": Box((0, 0, 0), (100, 50, 2)), "Bed2": Box((20, 10, 0), (60, 40, 2)), "Far": Box((500, 500, 0), (510, 510, 2))}
    got = SR._overlaps(H(parts))
    assert [(o["a"], o["b"], o["smaller"], o["fraction"]) for o in got] == [("Master", "Bed2", "Bed2", 1.0)]
    assert got[0]["volume_mm3"] == 2400 and got[0]["center"] == [40.0, 25.0, 1.0]


def test_只是相贴或嵌进去很浅_不报():
    parts = {
        "A": Box((0, 0, 0), (100, 100, 10)),
        "Touch": Box((100, 0, 0), (200, 100, 10)),          # 面贴面
        "Shallow": Box((10, 10, 9), (30, 30, 30)),          # 嵌进 A 1 mm，占自己体积的 1/21
    }
    got = SR._overlaps(H(parts))
    assert got == []


def test_包围盒筛掉的零件对不做布尔运算():
    # 两个零件的包围盒只相交一小条：最多重叠 5%，不到阈值，不用算
    parts = {"A": Box((0, 0, 0), (100, 100, 100)), "B": Box((98, 0, 0), (200, 100, 100)), "C": Box((300, 0, 0), (400, 100, 100))}
    SR._overlaps(H(parts))
    assert Box.calls == 0


def test_按占比从大到小排_交集算不出来的跳过():
    parts = {
        "Big": Box((0, 0, 0), (100, 100, 100)),
        "Half": Box((50, 0, 0), (150, 100, 100)),           # 和 Big 重叠占 Half 的 50%
        "Most": Box((10, 0, 0), (60, 100, 100)),            # 和 Big 重叠占 Most 的 100%，和 Half 重叠占 Most 的 20%
        "Broken": Box((0, 0, 0), (100, 100, 100), fail=True),
    }
    got = SR._overlaps(H(parts))
    assert [(o["a"], o["b"], o["fraction"]) for o in got] == [("Big", "Most", 1.0), ("Big", "Half", 0.5), ("Half", "Most", 0.2)]
    assert all("Broken" not in (o["a"], o["b"]) for o in got)  # 算不出交集的零件对被跳过，不报错也不报重叠


def test_超过时间预算后剩下的不再算():
    parts = {f"P{i}": Box((0, 0, i), (10, 10, i + 5)) for i in range(0, 8, 2)}
    parts.update({f"Q{i}": Box((0, 0, i), (10, 10, i + 5)) for i in range(1, 8, 2)})
    ticks = iter(range(0, 1000, 100))
    got = SR._overlaps(H(parts), budget_s=50, clock=lambda: next(ticks))
    assert Box.calls <= 1 and len(got) <= 1


def test_提示写出零件对_数值和位置_并只说一次可忽略():
    found = [
        {"a": "FloorMaster", "b": "FloorBed2", "smaller": "FloorBed2", "volume_mm3": 202240000.0, "fraction": 1.0, "center": [5680.0, 3460.0, -10.0]},
        {"a": "Island", "b": "Fridge", "smaller": "Fridge", "volume_mm3": 144000000.0, "fraction": 0.14, "center": [4500.0, 7050.0, 450.0]},
    ]
    notices = SR._overlap_notices(found)
    assert len(notices) == 1
    text = notices[0]
    assert "FloorMaster 和 FloorBed2" in text and "占较小的 FloorBed2 的 100%" in text and "(5680, 3460, -10)" in text
    assert "Island 和 Fridge" in text and "14%" in text
    assert text.count("可以忽略") == 1


def test_超过上限时只列占比最大的几对_其余报个数():
    found = [{"a": f"A{i}", "b": f"B{i}", "smaller": f"B{i}", "volume_mm3": 1000.0, "fraction": 1 - i / 100, "center": [0, 0, 0]} for i in range(8)]
    text = SR._overlap_notices(found)[0]
    assert "A4 和 B4" in text and "A5 和 B5" not in text
    assert "另有 3 对占比更小，没有列出" in text


def test_没有重叠时没有提示():
    assert SR._overlap_notices([]) == []


# ---------------------------------------------------------------- 扁平模型：多出俯视图，并且只对它们做穿插检查


@pytest.mark.parametrize(
    ("size", "flat"),
    [
        ((11000, 9900, 1820), True), ((100, 100, 25), True), ((100, 100, 26), False), ((30, 30, 77), False), ((200, 20, 20), True), ((20, 200, 20), True), ((0, 0, 0), False),
        # 带 2800 高墙的户型：按 0.25 的占比已经不扁，靠“建筑尺度”这一条
        ((11000, 9900, 2820), True), ((6000, 4050, 2820), True), ((3000, 3000, 3000), True), ((3000, 3000, 3001), False),
        # 不到 3 米的一边：不算建筑。车、家具、耳机样例都在这里
        ((4500, 1800, 1500), False), ((2900, 2900, 2000), False), ((150, 18, 58), False), ((86, 26, 107), False), ((122, 18, 58), False),
    ],
    # 只看 Z 向够不够扁：俯视图对“Z 向扁”才有意义。沿 X 躺着的长杆（Z 向也小）算扁平，从上面看就是它的长度，没有坏处
    ids=[
        "户型", "刚好 0.25", "略高于 0.25", "立式小件", "沿 X 躺着的长杆", "沿 Y 躺着的长杆", "空",
        "大户型 2800 墙", "小户型 2800 墙", "建筑尺度：高等于短边", "建筑尺度：高略大于短边",
        "车", "不到 3 米的方块", "耳机 r1", "耳机 r2", "耳机 r4",
    ],
)
def test_扁平判断(size, flat):
    assert SR._is_flat(size) is flat


def test_扁平模型自动加俯视图放在最前_已经要了就不重复():
    assert SR._preview_views(["front", "iso"], (11000, 9900, 1820)) == ["top", "front", "iso"]
    assert SR._preview_views(["front", "top"], (11000, 9900, 1820)) == ["front", "top"]
    # 立式模型保持原样：又细又高的东西从上面看是一个点，不出 top
    assert SR._preview_views(["front", "iso"], (30, 30, 77)) == ["front", "iso"]


# ---------------------------------------------------------------- 真实 FreeCAD


# 整体 6000 × 4000 × 约 900：Z 向不超过较大边的 0.25 倍，算扁平。床和衣柜叠在一起，次卧地板整块落在主卧地板里
TWO_FLOORS = """
part('FloorMaster', box(6000, 4000, 20, center=(3000, 2000, -10)))
part('FloorBed2', box(3000, 3000, 20, center=(2000, 2000, -10)))
part('Wall', box(6000, 100, 300, center=(3000, 0, 140)))
part('Bed', box(2000, 2000, 450, center=(4500, 2000, 225)))
part('Wardrobe', box(1800, 600, 900, center=(4500, 2500, 450)))
"""


@needs_freecad
def test_扁平模型的重叠写进_notices_并多出俯视图(fc):
    result = fc.ok("cad_run_script", code=TWO_FLOORS, document="flat", views=["front", "iso"])
    assert result["ok"], result["error"]
    text = " ".join(result["notices"])
    assert "FloorMaster 和 FloorBed2" in text or "FloorBed2 和 FloorMaster" in text
    assert "Bed 和 Wardrobe" in text or "Wardrobe 和 Bed" in text
    assert (fc.workdir / "flat" / "preview_top.png").stat().st_size > 0
    assert result["preview_error"] is None


@needs_freecad
def test_立式模型有嵌入也不报_不出俯视图(fc):
    # 螺钉嵌进板里：立式产品的常见做法，不该被当成问题
    code = "part('Plate', box(40, 40, 60, center=(0, 0, 30)))\npart('Screw', cylinder(3, 20, center=(0, 0, 55)))\n"
    result = fc.ok("cad_run_script", code=code, document="upright", views=["front", "iso"])
    assert result["ok"], result["error"]
    assert "notices" not in result
    assert not (fc.workdir / "upright" / "preview_top.png").exists()


@needs_freecad
def test_扁平模型没有重叠时没有_notices(fc):
    code = "part('A', box(1000, 1000, 20, center=(500, 500, -10)))\npart('B', box(1000, 1000, 20, center=(1500, 500, -10)))\n"
    result = fc.ok("cad_run_script", code=code, document="clean", views=["front", "iso"])
    assert result["ok"] and "notices" not in result
    assert (fc.workdir / "clean" / "preview_top.png").exists()


# ---------------------------------------------------------------- 平面 DXF：只对扁平的建筑模型导出，水平截面压平到 z=0，一个零件一个图层


@pytest.mark.parametrize(
    ("zmin", "zmax", "cut"),
    [(-20, 2800, 1200), (0, 2800, 1200), (500, 3300, 1700), (-3000, -100, -1800)],
    ids=["地板在 Z=0 下面", "楼面就是 Z=0", "整体抬高：楼面取模型最低处", "整体都在 Z=0 下面：楼面取模型最低处"],
)
def test_平面图切高以楼面为准(zmin, zmax, cut):
    assert SR._plan_cut_z(zmin, zmax) == cut


@pytest.mark.parametrize(
    ("zmin", "zmax", "height"),
    [(0, 2800, 1200), (-20, 0, -10), (0, 450, 225), (1500, 2100, 1800), (1199.5, 2800, 1999.75), (0, 1200.5, 600.25)],
    ids=["墙：被切高穿过", "地板：比切高矮", "床：比切高矮", "吊柜：比切高高", "顶面差不到 1 毫米：不算穿过", "底面差不到 1 毫米：不算穿过"],
)
def test_零件的截面高度(zmin, zmax, height):
    assert SR._section_height(zmin, zmax, 1200) == height


DXF_LINES = ["0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", "4", "0", "ENDSEC",
             "0", "SECTION", "2", "ENTITIES", "0", "LINE", "8", "Wall", "10", "0.0", "0", "LINE", "8", "Wall", "0", "CIRCLE", "8", "Table", "0", "ENDSEC", "0", "EOF"]


def test_读回_dxf_的实体和图层(tmp_path):
    path = tmp_path / "a.dxf"
    path.write_text("\n".join(f"{v:>3}" if i % 2 == 0 else v for i, v in enumerate(DXF_LINES)) + "\n", encoding="utf-8")
    assert SR._dxf_entities(path) == {"entities": {"LINE": 2, "CIRCLE": 1}, "layers": {"Wall", "Table"}, "units": "4"}


def test_读回_dxf_时头部和结束段里的内容不算实体(tmp_path):
    # 头部里也有 0 组码（SECTION、ENDSEC），不能算进实体
    path = tmp_path / "b.dxf"
    path.write_text("  0\nSECTION\n  2\nHEADER\n  0\nENDSEC\n  0\nEOF\n", encoding="utf-8")
    assert SR._dxf_entities(path) == {"entities": {}, "layers": set(), "units": None}


# 6000 × 4000 的地板 + 带门洞的墙 + 圆桌 + 圆柱 + 椭球：地板、桌子、椭球比切高矮，墙和圆柱被切高穿过，门洞处墙被切成两段
PLAN = """
part('Floor', box(6000, 4000, 20, center=(3000, 2000, -10)))
wall = box(6000, 100, 2800, center=(3000, 50, 1400))
part('Wall', cut(wall, box(900, 100, 2100, center=(1500, 50, 1050))))
part('Table', cylinder(400, 750, center=(4000, 2500, 375)))
part('Pillar', cylinder(150, 2800, center=(5500, 1000, 1400)))
part('Oval', ellipsoid(300, 200, 300, center=(2000, 2500, 300)))
"""


@needs_freecad
def test_扁平模型导出平面_dxf(fc):
    result = fc.ok("cad_run_script", code=PLAN, document="plan", views=["front", "iso"])
    assert result["ok"], result["error"]
    report = result["exports"]["DXF"]
    assert report["ok"], report
    assert report["layers"] == 5 and report["cut_z"] == 1200
    assert "model.dxf" in result["files"]
    back = SR._dxf_entities(fc.workdir / "plan" / "model.dxf")
    assert back["layers"] == {"Floor", "Wall", "Table", "Pillar", "Oval"}
    assert back["units"] == "4"
    # 圆桌、圆柱各一个圆；椭球在 Z=300 切出椭圆（ELLIPSE 或转成样条）；地板 4 条边，墙在门洞处被切成两块，至少 8 条边
    assert back["entities"]["CIRCLE"] == 2
    assert back["entities"].get("ELLIPSE", 0) + back["entities"].get("SPLINE", 0) >= 1
    assert back["entities"]["LINE"] >= 4 + 8
    assert "no_section" not in report


@needs_freecad
def test_dxf_的坐标和模型一致且压平到_z_0(fc):
    result = fc.ok("cad_run_script", code=PLAN, document="plan2", views=["front", "iso"])
    assert result["exports"]["DXF"]["ok"]
    lines = [ln.strip() for ln in (fc.workdir / "plan2" / "model.dxf").read_text(encoding="utf-8").splitlines()]
    pairs = list(zip(lines[0::2], lines[1::2]))
    body = pairs[pairs.index(("2", "ENTITIES")):]
    zs = [float(v) for c, v in body if c in ("30", "31")]
    xs = [float(v) for c, v in body if c in ("10", "11")]
    ys = [float(v) for c, v in body if c in ("20", "21")]
    assert zs and all(abs(z) < 1e-6 for z in zs)
    assert min(xs) == pytest.approx(0, abs=1) and max(xs) == pytest.approx(6000, abs=1)
    assert min(ys) == pytest.approx(0, abs=1) and max(ys) == pytest.approx(4000, abs=1)


@needs_freecad
def test_立式模型不导出_dxf(fc):
    code = "part('Plate', box(40, 40, 60, center=(0, 0, 30)))\npart('Screw', cylinder(3, 20, center=(0, 0, 55)))\n"
    result = fc.ok("cad_run_script", code=code, document="upright2", views=["front", "iso"])
    assert "DXF" not in result["exports"]
    assert "model.dxf" not in result["files"]
    assert not (fc.workdir / "upright2" / "model.dxf").exists()


@needs_freecad
def test_比切高矮和比切高高的零件也有图层(fc):
    # 板悬在 1500 到 1600：切高穿不过它，取它自己的中间高度，平面图里仍然看得到
    code = (
        "part('Floor', box(5000, 4000, 20, center=(2500, 2000, -10)))\n"
        "part('Shelf', box(1000, 300, 100, center=(1000, 150, 1550)))\n"
        "part('Wall', box(5000, 100, 2800, center=(2500, 50, 1400)))\n"
    )
    result = fc.ok("cad_run_script", code=code, document="shelf", views=["front", "iso"])
    report = result["exports"]["DXF"]
    assert report["ok"] and report["layers"] == 3 and "no_section" not in report
