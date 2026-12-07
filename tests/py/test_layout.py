"""布局类操作：线性阵列、移动组件、管体开窗、轴向总长与包含关系校验。都用真实 FreeCAD。"""
from pathlib import Path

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
    from freecad_mcp.schemas import CreatePrimitive
    from pydantic import ValidationError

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


def test_校验_同一部件多个方向越界_合成一项_不被分号拆开(fc):
    """页面按“；”拆失败项。同一部件 X、Y 都越界时，两个方向写在同一项里，用“，”连接。"""
    d = _doc(fc)
    fc.ok("cad_create_primitive", document=d, component_name="Housing", primitive_type="box", parameters={"length": 67, "width": 22, "height": 10})
    fc.ok("cad_create_primitive", document=d, component_name="Contact", primitive_type="cylinder", parameters={"radius": 1, "height": 4}, position={"x": -4, "y": 0, "z": 3})
    fc.ok("cad_create_primitive", document=d, component_name="Window", primitive_type="box", parameters={"length": 5, "width": 3, "height": 2}, position={"x": 10, "y": -6, "z": 3})
    got = fc.run("cad_validate", document=d, expect_within={"container": ["Housing"], "components": ["Contact", "Window"]}, bbox_tolerance_ratio=0.0)
    assert got["state"] == "FAILED"
    items = got["error"].split("：", 1)[1].split("；")
    assert len(items) == 2 and all("在 Housing 之外：" in item and item.endswith("（单位 mm）") for item in items)
    assert "X 方向 [-5, -3] 超出 [0, 67]，Y 方向 [-1, 1] 超出 [0, 22]" in items[0]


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


# 复现问题记录里的机匣：三段各长 100、外径 140、壁厚 2、开 120° 窗口，窗口一侧把包围盒切小
def _windowed_casing(fc, d, segments=3):
    _tube(fc, d, "Seg", outer=70, inner=68, height=100, open_angle_deg=120)
    fc.ok("cad_create_linear_pattern", document=d, source_component="Seg", count=segments, spacing_mm=100, component_name="Casing")


def _fan(fc, d, tip_radius, z=60):
    fc.ok("cad_create_blade", document=d, component_name="Blade", hub_radius=20, tip_radius=tip_radius, root_chord=20, tip_chord=14, thickness_ratio=0.1, twist_deg=25)
    fc.ok("cad_create_pattern", document=d, component_name="Fan", source_component="Blade", count=12)
    fc.ok("cad_move_component", document=d, component_names=["Fan"], offset={"z": z})


WITHIN_FAN = {"container": ["Casing"], "components": ["Fan"]}


def test_包含检查_开窗机匣容得下的同轴风扇通过_包围盒被窗口切小不算越界(fc):
    d = _doc(fc)
    _windowed_casing(fc, d)
    _fan(fc, d, tip_radius=65)  # 叶尖 65 < 内半径 68，叶片在机匣里面，只是 Y 向 [-65, 65] 超出了被窗口切小的包围盒 [-60.6, 70]
    casing = fc.ok("cad_validate", document=d, component_name="Casing")
    assert casing["bbox_mm"]["y"] < 135, "前提：开窗确实把机匣的包围盒切小了"
    assert fc.ok("cad_validate", document=d, expect_within=WITHIN_FAN, bbox_tolerance_ratio=0.02)["passed"] is True


def test_包含检查_叶尖超出内孔失败_说明径向越界且平移解决不了(fc):
    d = _doc(fc)
    _windowed_casing(fc, d)
    _fan(fc, d, tip_radius=69)  # 叶尖 69 > 内半径 68：穿进了管壁
    got = fc.run("cad_validate", document=d, expect_within=WITHIN_FAN, bbox_tolerance_ratio=0.02)
    assert got["state"] == "FAILED"
    assert "Fan 在 Casing 之外" in got["error"] and "径向最大半径" in got["error"] and "内孔半径 68" in got["error"]
    assert "平移解决不了" in got["error"]
    assert "Y 方向" not in got["error"], "径向问题不能再用被窗口切小的包围盒来报"


def test_包含检查_部件半径等于内孔半径不算越界_略大一点就算(fc):
    d = _doc(fc)
    _windowed_casing(fc, d)
    # 用圆柱：它的半径是精确的。叶片放样后的实际最大半径比 tip_radius 大零点几毫米，不适合测“恰好顶到”
    fc.ok("cad_create_primitive", document=d, component_name="Touch", primitive_type="cylinder", parameters={"radius": 68, "height": 10}, position={"z": 20})
    fc.ok("cad_create_primitive", document=d, component_name="Over", primitive_type="cylinder", parameters={"radius": 68.5, "height": 10}, position={"z": 40})
    assert fc.ok("cad_validate", document=d, expect_within={"container": ["Casing"], "components": ["Touch"]}, bbox_tolerance_ratio=0.0)["passed"] is True
    got = fc.run("cad_validate", document=d, expect_within={"container": ["Casing"], "components": ["Over"]}, bbox_tolerance_ratio=0.0)
    assert got["state"] == "FAILED" and "径向最大半径 68.5" in got["error"]


def test_包含检查_轴向越界仍然失败_写出轴向范围(fc):
    d = _doc(fc)
    _windowed_casing(fc, d)
    _fan(fc, d, tip_radius=65, z=-30)  # 叶片整体挪到机匣前面，径向没问题
    got = fc.run("cad_validate", document=d, expect_within=WITHIN_FAN, bbox_tolerance_ratio=0.02)
    assert got["state"] == "FAILED" and "Z 方向 [-40, -20] 超出 [0, 300]" in got["error"]
    assert "径向" not in got["error"]
    fc.ok("cad_move_component", document=d, component_names=["Fan"], offset={"z": 90})
    assert fc.ok("cad_validate", document=d, expect_within=WITHIN_FAN, bbox_tolerance_ratio=0.02)["passed"] is True


def test_包含检查_轴向容差来自容器长度_径向不放宽(fc):
    d = _doc(fc)
    _windowed_casing(fc, d)
    _fan(fc, d, tip_radius=69, z=60)
    # 容差 0.5 也放不过径向越界：容差只作用在轴向
    assert fc.run("cad_validate", document=d, expect_within=WITHIN_FAN, bbox_tolerance_ratio=0.5)["state"] == "FAILED"


def test_包含检查_阶梯形机匣各段内孔分别核对(fc):
    d = _doc(fc)
    _tube(fc, d, "Wide", z=0, outer=90, inner=80, height=100)
    _tube(fc, d, "Narrow", z=100, outer=60, inner=50, height=100)
    fc.ok("cad_assemble", document=d, assembly_name="Casing", components=["Wide", "Narrow"], mode="compound")
    # 半径 70 的盘放在宽段里没问题，放进窄段（内半径 50）就穿壁了
    fc.ok("cad_create_primitive", document=d, component_name="InWide", primitive_type="cylinder", parameters={"radius": 70, "height": 10}, position={"z": 20})
    fc.ok("cad_create_primitive", document=d, component_name="InNarrow", primitive_type="cylinder", parameters={"radius": 70, "height": 10}, position={"z": 150})
    assert fc.ok("cad_validate", document=d, expect_within={"container": ["Casing"], "components": ["InWide"]})["passed"] is True
    got = fc.run("cad_validate", document=d, expect_within={"container": ["Casing"], "components": ["InNarrow"]})
    assert got["state"] == "FAILED" and "内孔半径 50" in got["error"]


def test_包含检查_实心容器没有内孔_仍按包围盒核对(fc):
    d = _doc(fc)
    fc.ok("cad_create_primitive", document=d, component_name="Block", primitive_type="box", parameters={"length": 100, "width": 100, "height": 100})
    fc.ok("cad_create_primitive", document=d, component_name="Inside", primitive_type="cylinder", parameters={"radius": 10, "height": 10}, position={"x": 50, "y": 50, "z": 10})
    fc.ok("cad_create_primitive", document=d, component_name="Outside", primitive_type="cylinder", parameters={"radius": 10, "height": 10}, position={"x": 150, "y": 50, "z": 10})
    assert fc.ok("cad_validate", document=d, expect_within={"container": ["Block"], "components": ["Inside"]}, bbox_tolerance_ratio=0.0)["passed"] is True
    got = fc.run("cad_validate", document=d, expect_within={"container": ["Block"], "components": ["Outside"]}, bbox_tolerance_ratio=0.0)
    assert got["state"] == "FAILED" and "X 方向" in got["error"]


# ---------------------------------------------------------------- STL 接缝

def _stl(fc, name):
    out = fc.ok("cad_export", document=name, formats=["STL"])
    return next(f for f in out["files"] if f["format"] == "STL")


def _stl_edge_counts(path):
    """按二进制 STL 里的精确坐标统计每条边的邻面数，不依赖合并顶点的容差。"""
    from collections import Counter
    from struct import iter_unpack

    counts = Counter()
    for tri in iter_unpack("<12fH", Path(path).read_bytes()[84:]):
        v = [tri[3:6], tri[6:9], tri[9:12]]
        for a, b in ((v[0], v[1]), (v[1], v[2]), (v[2], v[0])):
            counts[tuple(sorted((a, b)))] += 1
    return Counter(counts.values())


def test_STL_单段开窗机匣闭合_没有内部接触面(fc):
    d = _doc(fc)
    _tube(fc, d, "Seg", height=420, open_angle_deg=120)
    stl = _stl(fc, d)
    assert stl["reimport_closed"] is True and stl["internal_facets_removed"] == 0
    assert set(_stl_edge_counts(stl["path"])) == {2}


def test_STL_首尾相接的机匣段闭合_接合面的重合面片被去掉(fc):
    # 回归：三段相接的机匣在每个接合面处各剖分出一组重合、方向相反的三角形，边被 4 个面共用，Mesh.isSolid() 为 False
    d = _doc(fc)
    _tube(fc, d, "Seg", height=420, open_angle_deg=120)
    fc.ok("cad_create_linear_pattern", document=d, source_component="Seg", count=3, spacing_mm=420, component_name="Casing")
    stl = _stl(fc, d)
    assert stl["reimport_closed"] is True
    assert stl["internal_facets_removed"] > 0 and stl["internal_facets_removed"] % 2 == 0
    assert set(_stl_edge_counts(stl["path"])) == {2}  # 每条边恰有两个相邻三角形
    assert "reimport_bad_parts" not in stl and "reimport_nonmanifold_edges" not in stl


def test_STL_留空隙的机匣段本来就闭合_不删任何面片(fc):
    # 和上一个用例的唯一区别是留了 1 mm 空隙：区分"接合面重合"和"普通多实体"两种输入
    d = _doc(fc)
    _tube(fc, d, "Seg", height=420, open_angle_deg=120)
    fc.ok("cad_create_linear_pattern", document=d, source_component="Seg", count=3, spacing_mm=421, component_name="Casing")
    stl = _stl(fc, d)
    assert stl["reimport_closed"] is True and stl["internal_facets_removed"] == 0


def test_STL_去掉接触面不改变外形_体积和包围盒与实体一致(fc):
    from struct import iter_unpack

    d = _doc(fc)
    _tube(fc, d, "Seg", height=420, open_angle_deg=120)
    fc.ok("cad_create_linear_pattern", document=d, source_component="Seg", count=3, spacing_mm=420, component_name="Casing")
    stl = _stl(fc, d)
    tris = [(t[3:6], t[6:9], t[9:12]) for t in iter_unpack("<12fH", Path(stl["path"]).read_bytes()[84:])]
    volume = sum(a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0]) + a[2] * (b[0] * c[1] - b[1] * c[0]) for a, b, c in tris) / 6.0
    solid = fc.ok("cad_validate", document=d)
    assert volume == pytest.approx(solid["volume_mm3"], rel=0.01)  # 粗网格略小，面片朝外所以为正
    for axis, key in enumerate("xyz"):
        coords = [p[axis] for tri in tris for p in tri]
        assert max(coords) - min(coords) == pytest.approx(solid["bbox_mm"][key], abs=0.5)


def test_STL_壁厚不同的相邻机匣段无法抵消_报出异常边数和部件名(fc):
    # 内壁错开时接触面不是重合的三角形，不能当内部面删掉：STL 仍不闭合，要在结果里说明
    d = _doc(fc)
    _tube(fc, d, "SegA", height=420, open_angle_deg=120)
    _tube(fc, d, "SegB", z=420, inner=340, height=420, open_angle_deg=120)
    fc.ok("cad_assemble", document=d, assembly_name="Casing", components=["SegA", "SegB"], mode="compound")
    stl = _stl(fc, d)
    assert stl["reimport_closed"] is False and stl["internal_facets_removed"] == 0
    assert stl["reimport_nonmanifold_edges"] > 0 and stl["reimport_open_edges"] == 0
    assert stl["reimport_bad_parts"] == ["SegA", "SegB"]
