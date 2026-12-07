"""旋转（cad_create_primitive 的 rotation、cad_rotate_component）和沿路径扫掠（cad_create_sweep）。

用真实 FreeCAD 跑。重点是方向和位置的数值：旋转约定写在契约里给模型看，错了会让每个倾斜件都摆错。
"""
import math

import pytest
from conftest import needs_freecad

pytestmark = needs_freecad

# 路径画在 XZ 平面里的 J 形曲线（耳挂的轮廓）
HOOK = [(0, 0, 0), (0, 0, 20), (8, 0, 34), (24, 0, 38), (38, 0, 30), (42, 0, 12), (40, 0, -4)]


def pts(path):
    return [{"x": x, "y": y, "z": z} for x, y, z in path]


# ---------------------------------------------------------------- 旋转方向


@pytest.mark.parametrize(
    "rotation, direction",
    [
        ({"x": 90}, (0, -1, 0)),
        ({"x": -90}, (0, 1, 0)),
        ({"y": 90}, (1, 0, 0)),
        ({"y": -90}, (-1, 0, 0)),
        ({"z": 90}, (0, 0, 1)),  # 绕自己的轴转，轴线不动
        ({"x": 180}, (0, 0, -1)),
    ],
)
def test_圆柱的rotation把轴线转到契约写的方向(fc, rotation, direction):
    """契约和提示词都写了：圆柱默认指向 +Z，{x:90} 指向 -Y，{y:90} 指向 +X。用包围盒的伸展方向验证。"""
    fc.ok("cad_create_document", document="R")
    r = fc.ok("cad_create_primitive", document="R", component_name="C", primitive_type="cylinder",
              parameters={"radius": 2, "height": 30}, position={"x": 10, "y": 20, "z": 30}, rotation=rotation)
    assert r["valid"] and r["solids"] == 1
    assert r["volume_mm3"] == pytest.approx(math.pi * 4 * 30, rel=1e-4)
    # 沿轴线方向伸展 30，另外两个方向是直径 4
    size = r["bbox_mm"]
    for axis, component in zip("xyz", direction):
        expected = 30 if component else 4
        assert size[axis] == pytest.approx(expected, abs=0.01), (axis, size)


def test_倾斜的圆柱_底面中心在position_另一端沿指向方向(fc):
    """旋转中心是 position：底面中心不动，圆柱沿新的轴线伸出去。{x: 90} 指向 -Y，所以 y 范围是 [20-30, 20]。"""
    fc.ok("cad_create_document", document="R")
    fc.ok("cad_create_primitive", document="R", component_name="C", primitive_type="cylinder",
          parameters={"radius": 2, "height": 30}, position={"x": 10, "y": 20, "z": 30}, rotation={"x": 90})
    out = fc.ok("cad_rotate_component", document="R", component_names=["C"], rotation={"z": 90}, pivot={"x": 10, "y": 20, "z": 30})
    # 绕底面中心再转 Z 90：-Y 方向转到 +X 方向。圆柱从 (10,20,30) 沿 +X 伸出 30
    after = out["rotated"][0]["bbox_after"]
    assert after["x"] == pytest.approx([10, 40], abs=0.01)
    assert after["y"] == pytest.approx([18, 22], abs=0.01)
    assert after["z"] == pytest.approx([28, 32], abs=0.01)


def test_长方体带rotation_按先X后Y再Z的外旋顺序(fc):
    """X 90 再 Y 90：先让 +Z 指向 -Y，再绕世界 Y 转 90 不影响 -Y 方向的轴线。与 Z、Y、X 顺序的转法不同，用来锁定顺序。"""
    fc.ok("cad_create_document", document="R")
    r = fc.ok("cad_create_primitive", document="R", component_name="B", primitive_type="box",
              parameters={"length": 10, "width": 4, "height": 20}, rotation={"x": 90, "y": 90})
    # 长方体的 height 轴（+Z）：X90 -> -Y，之后绕 Y 转不动它。所以 Y 方向伸展 20
    assert r["bbox_mm"]["y"] == pytest.approx(20, abs=0.01)
    # length 轴（+X）：X90 不动，Y90 转到 -Z。所以 Z 方向伸展 10
    assert r["bbox_mm"]["z"] == pytest.approx(10, abs=0.01)
    assert r["bbox_mm"]["x"] == pytest.approx(4, abs=0.01)
    assert r["volume_mm3"] == pytest.approx(10 * 4 * 20, rel=1e-6)


def test_镜像规则_x取反时rotation写成_x_负y_负z(fc):
    """提示词教模型这样做左右镜像。两只耳塞套轴线向外倾斜，镜像后应关于 x=0 对称。"""
    fc.ok("cad_create_document", document="M")
    fc.ok("cad_create_primitive", document="M", component_name="Right", primitive_type="cone",
          parameters={"radius1": 8, "radius2": 4, "height": 12}, position={"x": 30, "y": 0, "z": 10}, rotation={"x": 90, "y": 20})
    fc.ok("cad_create_primitive", document="M", component_name="Left", primitive_type="cone",
          parameters={"radius1": 8, "radius2": 4, "height": 12}, position={"x": -30, "y": 0, "z": 10}, rotation={"x": 90, "y": -20})
    # 各自绕 position 转 0 度没有意义，借 cad_rotate_component 读回范围：绕 pivot=自己的 position 转 Z 360 太绕，改用微小旋转读 bbox_before
    a = fc.ok("cad_rotate_component", document="M", component_names=["Right"], rotation={"z": 0.001}, pivot={"x": 30, "z": 10})
    b = fc.ok("cad_rotate_component", document="M", component_names=["Left"], rotation={"z": 0.001}, pivot={"x": -30, "z": 10})
    right, left = a["rotated"][0]["bbox_before"], b["rotated"][0]["bbox_before"]
    assert left["x"] == pytest.approx([-right["x"][1], -right["x"][0]], abs=0.01)
    assert left["y"] == pytest.approx(right["y"], abs=0.01)
    assert left["z"] == pytest.approx(right["z"], abs=0.01)


# ---------------------------------------------------------------- cad_rotate_component


def test_旋转以pivot为中心_pivot本身不动_体积不变(fc):
    fc.ok("cad_create_document", document="R")
    fc.ok("cad_create_primitive", document="R", component_name="B", primitive_type="box",
          parameters={"length": 10, "width": 10, "height": 10}, position={"x": 0, "y": 0, "z": 0})
    out = fc.ok("cad_rotate_component", document="R", component_names=["B"], rotation={"z": 90}, pivot={"x": 0, "y": 0, "z": 0})
    # 立方体 [0,10]^3 绕原点转 Z 90：x -> -y, y -> x，所以 x∈[-10,0], y∈[0,10]
    after = out["rotated"][0]["bbox_after"]
    assert after["x"] == pytest.approx([-10, 0], abs=0.01) and after["y"] == pytest.approx([0, 10], abs=0.01)
    assert out["volume_mm3"] == pytest.approx(1000, rel=1e-6)

    # pivot 取立方体中心：包围盒不变
    out = fc.ok("cad_rotate_component", document="R", component_names=["B"], rotation={"z": 90}, pivot={"x": -5, "y": 5, "z": 5})
    after = out["rotated"][0]["bbox_after"]
    assert after["x"] == pytest.approx([-10, 0], abs=0.01) and after["y"] == pytest.approx([0, 10], abs=0.01)


def test_旋转叠加在已有朝向上_转两次90等于转一次180(fc):
    fc.ok("cad_create_document", document="R")
    fc.ok("cad_create_primitive", document="R", component_name="C", primitive_type="cylinder", parameters={"radius": 1, "height": 10})
    fc.ok("cad_rotate_component", document="R", component_names=["C"], rotation={"x": 90})
    out = fc.ok("cad_rotate_component", document="R", component_names=["C"], rotation={"x": 90})
    after = out["rotated"][0]["bbox_after"]
    assert after["z"] == pytest.approx([-10, 0], abs=0.01)  # +Z 转两次 X90 指向 -Z


def test_旋转一个组件和它依赖的组件会被拒绝_避免转两次(fc):
    fc.ok("cad_create_document", document="R")
    fc.ok("cad_create_primitive", document="R", component_name="A", primitive_type="cylinder", parameters={"radius": 1, "height": 10})
    fc.ok("cad_create_primitive", document="R", component_name="B", primitive_type="cylinder", parameters={"radius": 1, "height": 10}, position={"x": 20})
    fc.ok("cad_assemble", document="R", assembly_name="Asm", components=["A", "B"], mode="compound")
    got = fc.run("cad_rotate_component", document="R", component_names=["Asm", "A"], rotation={"z": 30})
    assert got["state"] == "FAILED" and "转两次" in got["error"]
    # 只转装配体：两个部件一起转
    out = fc.ok("cad_rotate_component", document="R", component_names=["Asm"], rotation={"z": 90})
    assert out["rotated"][0]["bbox_after"]["y"][1] > 15  # 原来沿 +X 摆开的两个圆柱现在沿 +Y 摆开


def test_旋转后校验_导出_预览都能处理倾斜件(fc):
    fc.ok("cad_create_document", document="E")
    fc.ok("cad_create_primitive", document="E", component_name="Body", primitive_type="box", parameters={"length": 20, "width": 8, "height": 30})
    fc.ok("cad_create_primitive", document="E", component_name="Tip", primitive_type="cone",
          parameters={"radius1": 6, "radius2": 3, "height": 10}, position={"x": 10, "y": 0, "z": 15}, rotation={"x": 90, "y": 25})
    fc.ok("cad_assemble", document="E", assembly_name="Asm", components=["Body", "Tip"], mode="compound")
    assert fc.ok("cad_validate", document="E", expect_solids=2)["passed"] is True
    fc.ok("cad_render_preview", document="E")
    out = fc.ok("cad_export", document="E", formats=["FCStd", "STEP", "STL", "GLB"])
    files = {f["format"]: f for f in out["files"]}
    assert files["STEP"]["reimport_solids"] == 2 and files["STEP"]["reimport_valid"]
    assert files["STL"]["reimport_closed"]


# ---------------------------------------------------------------- 扫掠：形状


def test_扫掠建出单个有效实体_椭圆截面体积和截面积乘弧长一致(fc):
    fc.ok("cad_create_document", document="S")
    r = fc.ok("cad_create_sweep", document="S", component_name="Hook", path=pts(HOOK), width=8, thickness=5)
    assert r["valid"] and r["solids"] == 1
    # 等截面椭圆，体积 = 面积 × 弧长。弧长取折线长度的下界、样条长度更大一点，所以只比量级
    area = math.pi * 8 * 5 / 4
    assert r["volume_mm3"] > area * r["path_length_mm"] * 0.95
    assert r["volume_mm3"] < area * r["path_length_mm"] * 1.15
    # 路径在 XZ 平面里、厚度沿 Y：Y 方向伸展就是厚度
    assert r["bbox_mm"]["y"] == pytest.approx(5, abs=0.05)


def test_扫掠的宽厚渐变_起点宽终点窄_矩形圆角体积正确(fc):
    fc.ok("cad_create_document", document="S")
    straight = [(0, 0, 0), (0, 0, 30)]
    r = fc.ok("cad_create_sweep", document="S", component_name="Bar", path=pts(straight), profile="rect",
              width=8, thickness=5, corner_radius=1.2)
    expected = (8 * 5 - (4 - math.pi) * 1.2**2) * 30
    assert r["volume_mm3"] == pytest.approx(expected, rel=1e-4)
    # 路径沿 Z、厚度方向取默认的 Y：厚在 Y，宽在 X
    assert r["bbox_mm"]["y"] == pytest.approx(5, abs=0.01)
    assert r["bbox_mm"]["x"] == pytest.approx(8, abs=0.01)

    tapered = fc.ok("cad_create_sweep", document="S", component_name="Tapered", path=pts(straight), profile="rect",
                    width=10, thickness=6, end_width=4, end_thickness=2)
    # 线性渐变的矩形截面：面积是 (10-6s)(6-4s)... 对 s 积分，不是两端面积的平均
    expected = 30 * sum((10 + (4 - 10) * (i + 0.5) / 1000) * (6 + (2 - 6) * (i + 0.5) / 1000) for i in range(1000)) / 1000
    assert tapered["volume_mm3"] == pytest.approx(expected, rel=2e-3)


def test_扫掠两个点是直线_三个点以上是光滑样条(fc):
    fc.ok("cad_create_document", document="S")
    line = fc.ok("cad_create_sweep", document="S", component_name="L", path=pts([(0, 0, 0), (30, 0, 40)]), width=4, thickness=4)
    assert line["bbox_mm"]["x"] > 30 and line["bbox_mm"]["z"] > 40  # 斜向直线，端面倾斜，包围盒略大于路径


# ---------------------------------------------------------------- 扫掠：失败要说清楚


@pytest.mark.parametrize(
    "path, kwargs, fragment",
    [
        ([(0, 0, 0), (0, 20, 0)], {}, "平行于 thickness_direction"),
        ([(0, 0, 0), (0, 0, 0.001), (0, 0, 10)], {}, "几乎重合"),
        ([(0, 0, 0), (0, 0, 10), (3, 0, 13), (6, 0, 10)], {"width": 12, "thickness": 12}, "曲率半径"),
        ([(0, 0, 0), (20, 0, 0), (20, 0, 20), (0, 0, 20), (0, 0, -5)], {"width": 6, "thickness": 4}, "路径折回后扫掠体会和自己重叠"),
    ],
)
def test_扫掠失败给出具体位置和改法_不留下半成品(fc, path, kwargs, fragment):
    fc.ok("cad_create_document", document="S")
    args = {"width": 4, "thickness": 4, **kwargs}
    got = fc.run("cad_create_sweep", document="S", component_name="Bad", path=pts(path), **args)
    assert got["state"] == "FAILED"
    assert fragment in got["error"], got["error"]
    # 失败没有写入文档：同名组件可以再建
    assert fc.run("cad_create_sweep", document="S", component_name="Bad", path=pts([(0, 0, 0), (0, 0, 10)]), width=2, thickness=2)["state"] == "COMPLETED"


def test_扫掠可以用thickness_direction改换厚度方向(fc):
    """路径画在 XY 平面里时，厚度要沿 Z。默认的 Y 与路径平行会失败，改用 Z 就行。"""
    fc.ok("cad_create_document", document="S")
    flat = [(0, 0, 0), (20, 0, 0), (30, 15, 0), (30, 35, 0)]
    r = fc.ok("cad_create_sweep", document="S", component_name="Flat", path=pts(flat), width=6, thickness=3,
              thickness_direction={"x": 0, "y": 0, "z": 1})
    assert r["valid"] and r["bbox_mm"]["z"] == pytest.approx(3, abs=0.05)


# ---------------------------------------------------------------- 扫掠件的下游：装配、校验、导出


def test_扫掠件能和基本体融合成一个实体_导出后重新导入(fc):
    fc.ok("cad_create_document", document="F")
    fc.ok("cad_create_sweep", document="F", component_name="Hook", path=pts(HOOK), width=8, thickness=5)
    fc.ok("cad_create_primitive", document="F", component_name="Pod", primitive_type="cylinder",
          parameters={"radius": 7, "height": 10}, position={"x": 0, "y": 0, "z": -6})
    fc.ok("cad_assemble", document="F", assembly_name="Earphone", components=["Hook", "Pod"], mode="fuse")
    assert fc.ok("cad_validate", document="F", expect_solids=1)["passed"] is True
    fc.ok("cad_render_preview", document="F")
    out = fc.ok("cad_export", document="F", formats=["FCStd", "STEP", "STL", "GLB"])
    files = {f["format"]: f for f in out["files"]}
    assert files["STEP"]["reimport_solids"] == 1 and files["STEP"]["reimport_valid"]
    assert files["STL"]["reimport_closed"]


def test_扫掠件在复合装配里按部件导出GLB(fc):
    fc.ok("cad_create_document", document="G")
    fc.ok("cad_create_sweep", document="G", component_name="Hook", path=pts(HOOK), width=8, thickness=5)
    fc.ok("cad_create_primitive", document="G", component_name="Pod", primitive_type="sphere", parameters={"radius": 6}, position={"x": 0, "y": 0, "z": -10})
    fc.ok("cad_assemble", document="G", assembly_name="Asm", components=["Hook", "Pod"], mode="compound")
    out = fc.ok("cad_export", document="G", formats=["GLB"])
    glb = next(f for f in out["files"] if f["format"] == "GLB")
    assert glb["bytes"] > 0
    assert sorted(part["name"] for part in glb["parts"]) == ["Hook", "Pod"]
