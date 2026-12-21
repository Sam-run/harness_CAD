"""模型写的 FreeCAD 代码可以直接用的几何辅助函数。在 FreeCAD 进程里运行。

约定：单位 mm，角度用度，X 向右，Y 向里，Z 向上。所有函数返回新的 Part.Shape，不修改入参。
"""

from __future__ import annotations

import re

import FreeCAD
import Part
from FreeCAD import Matrix, Vector

import sweep as _sweep  # runtime/freecad/geometry/sweep.py，和线上 cad_create_sweep 同一份实现

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
PARTS: dict[str, tuple[Part.Shape, str]] = {}
NOTICES = _sweep.NOTICES  # 自动调整记录（比如扫掠截面被缩小），由脚本运行器清空和读取

_AXES = {"x": Vector(1, 0, 0), "y": Vector(0, 1, 0), "z": Vector(0, 0, 1)}
_PLANE_NORMAL = {"yz": Vector(1, 0, 0), "xz": Vector(0, 1, 0), "xy": Vector(0, 0, 1)}


def _axis(axis):
    if isinstance(axis, str):
        if axis.lower() not in _AXES:
            raise ValueError(f"axis 只能是 'x'、'y'、'z' 或三元组，收到 {axis!r}")
        return Vector(_AXES[axis.lower()])
    v = Vector(*axis)
    if v.Length < 1e-9:
        raise ValueError("axis 不能是零向量")
    v.normalize()
    return v


def box(lx, ly, lz, center=(0, 0, 0)):
    """长方体，三个边长分别沿 X、Y、Z，center 是中心点。"""
    cx, cy, cz = center
    return Part.makeBox(lx, ly, lz, Vector(cx - lx / 2, cy - ly / 2, cz - lz / 2))


def cylinder(radius, height, center=(0, 0, 0), axis="z"):
    """圆柱，沿 axis 方向，center 是几何中心（不是底面圆心）。"""
    d = _axis(axis)
    base = Vector(*center) - d * (height / 2)
    return Part.makeCylinder(radius, height, base, d)


def cone(radius1, radius2, height, center=(0, 0, 0), axis="z"):
    """圆台或圆锥。radius1 在负方向一端，radius2 在正方向一端，center 是轴向中点。"""
    d = _axis(axis)
    base = Vector(*center) - d * (height / 2)
    return Part.makeCone(radius1, radius2, height, base, d)


def sphere(radius, center=(0, 0, 0)):
    return Part.makeSphere(radius, Vector(*center))


def ellipsoid(rx, ry, rz, center=(0, 0, 0)):
    """椭球。rx、ry、rz 是沿 X、Y、Z 的三个半轴（半径，不是直径）。"""
    m = Matrix()
    m.scale(rx, ry, rz)
    shape = Part.makeSphere(1.0).transformGeometry(m)
    shape.translate(Vector(*center))
    return shape


def tube(outer_radius, inner_radius, height, center=(0, 0, 0), axis="z"):
    """圆管（空心圆柱）。"""
    if inner_radius >= outer_radius:
        raise ValueError(f"tube 的 inner_radius={inner_radius:g} 必须小于 outer_radius={outer_radius:g}")
    return cut(cylinder(outer_radius, height, center, axis), cylinder(inner_radius, height + 2, center, axis))


def sweep(path, width, thickness, end_width=None, end_thickness=None, profile="ellipse", corner_radius=0.0, thickness_direction=(0, 1, 0)):
    """沿光滑路径扫掠出一个实体（弯曲的耳挂、拱形把手、弯管）。

    path 是依次经过的 (x, y, z) 点列表，2 个点是直线，3 个及以上是光滑样条。截面垂直于路径：
    width 在路径转弯所在的平面内，thickness 垂直于它（thickness_direction，默认 Y，路径画在 XZ 平面时用默认值）。
    end_width、end_thickness 让截面从起点到终点线性渐变。profile 是 'ellipse' 或 'rect'，rect 可用 corner_radius 倒圆角。
    """
    pts = [tuple(float(c) for c in p) for p in path]
    if len(pts) < 2:
        raise ValueError("sweep 的 path 至少要 2 个点")
    if corner_radius and profile != "rect":
        raise ValueError("corner_radius 只用于 profile='rect'，椭圆截面不要写它")
    if corner_radius:
        smallest = min(width, thickness, end_width if end_width is not None else width, end_thickness if end_thickness is not None else thickness)
        if corner_radius >= smallest / 2:
            raise ValueError(f"corner_radius={corner_radius:g} 必须小于截面最小边 {smallest:g} 的一半（即小于 {smallest / 2:g}），等于一半时截面的直线段会退化")
    return _sweep.make_sweep_shape(
        pts,
        profile,
        float(width),
        float(thickness),
        float(end_width if end_width is not None else width),
        float(end_thickness if end_thickness is not None else thickness),
        float(corner_radius),
        tuple(float(c) for c in thickness_direction),
    )


def fuse(*shapes):
    """合并成一个实体。"""
    shapes = [s for s in shapes if s is not None]
    if not shapes:
        raise ValueError("fuse 至少要一个形状")
    if len(shapes) == 1:
        return shapes[0].copy()
    result = shapes[0].fuse(list(shapes[1:]))
    return result.removeSplitter()


def cut(base, *tools):
    """从 base 里减去 tools。"""
    if not tools:
        return base.copy()
    return base.cut(list(tools)).removeSplitter()


def common(a, b):
    """两个形状的交集。"""
    return a.common(b)


def move(shape, dx=0, dy=0, dz=0):
    s = shape.copy()
    s.translate(Vector(dx, dy, dz))
    return s


def rotate(shape, axis, angle_deg, pivot=(0, 0, 0)):
    """绕过 pivot、方向为 axis 的轴旋转 angle_deg 度（右手定则）。"""
    s = shape.copy()
    s.rotate(Vector(*pivot), _axis(axis), angle_deg)
    return s


def mirror(shape, plane="yz", offset=0.0):
    """关于平面镜像。plane 是 'yz'（X 取反）、'xz'（Y 取反）、'xy'（Z 取反），offset 是平面沿法向的位置。"""
    if plane not in _PLANE_NORMAL:
        raise ValueError(f"plane 只能是 'yz'、'xz'、'xy'，收到 {plane!r}")
    normal = _PLANE_NORMAL[plane]
    return shape.mirror(normal * offset, normal)


# fillet 的保护。FreeCAD 的倒圆角在棱很多、很短时会直接段错误（进程崩溃，没有任何结果），Python 里捕获不到，只能在调用前拦。
# 实测：折线拉伸出来的轮廓体（每个折点一条棱）有 1392 条棱、最短 0.04 mm 时，半径 1.2 和 0.4 都崩；
# 480 段折线（1440 条棱、最短 0.2 mm）半径 1.2 已经算出无效实体；150 段以内的都正常。
FILLET_MAX_EDGES = 300
FILLET_MIN_EDGE_RATIO = 0.5  # 最短的被选棱不能比半径的一半还短


def fillet(shape, radius, select=None):
    """给棱倒圆角。select 是一个函数，接收 Edge 返回 True 的才倒角，不给就是所有棱。

    选中的棱太多或太短时直接报错（原因见上面的常量），请只选需要倒角的几条棱，或者不倒角。
    """
    if not isinstance(radius, (int, float)) or radius <= 0:
        raise ValueError(f"fillet 的半径必须大于 0，收到 {radius!r}")
    edges = [e for e in shape.Edges if select is None or select(e)]
    if not edges:
        raise ValueError("fillet 没有选中任何棱")
    if len(edges) > FILLET_MAX_EDGES:
        message = (
            f"fillet 选中了 {len(edges)} 条棱，超过上限 {FILLET_MAX_EDGES}，这么多棱会让 FreeCAD 崩溃。"
            "这通常是用很多个点的折线拉伸出轮廓造成的（每个折点一条棱）：用 select 只选需要倒角的几条棱，或者不倒角"
        )
        _refuse_fillet(message)
    shortest = min(e.Length for e in edges)
    if shortest < FILLET_MIN_EDGE_RATIO * radius:
        message = (
            f"fillet 选中的最短一条棱只有 {shortest:.3g} mm，比半径 {radius:g} 的一半还短，倒圆角会失败甚至让 FreeCAD 崩溃。"
            "缩小半径，或者用 select 避开这些短棱，或者不倒角"
        )
        _refuse_fillet(message)
    return shape.makeFillet(radius, edges)


def _refuse_fillet(message):
    """拒绝倒圆角：记进 NOTICES 再抛错。模型代码常把 fillet 包在 try/except 里吞掉异常，只抛错的话它不知道倒角其实没做。"""
    NOTICES.append(f"倒圆角没有执行：{message}")
    raise ValueError(message)


def _has_open_shell(solid) -> bool:
    """实体里有没有没闭合的壳。轮廓没闭合就拉伸得到的就是这种。"""
    try:
        return any(not shell.isClosed() for shell in solid.Shells)
    except Exception:  # noqa: BLE001  检查本身出错时按普通无效处理，不能盖住原来的报错
        return False


def part(name, shape, note=""):
    """登记一个最终零件。每个零件必须是一个有效的实体，名字以字母开头，只含字母数字和下划线。允许由几块组成。"""
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValueError(f"零件名 {name!r} 不合法：以字母开头，只含字母数字和下划线，最长 64")
    if name in PARTS:
        raise ValueError(f"零件名 {name} 已经登记过")
    if shape is None or shape.isNull():
        raise ValueError(f"零件 {name} 的形状是空的")
    solids = shape.Solids
    if not solids:
        raise ValueError(f"零件 {name} 里没有实体（只有面或线）。检查布尔运算的结果，或扫掠、倒角有没有真的生成实体")
    for solid in solids:
        if not solid.isValid():
            if _has_open_shell(solid):
                # 最常见的来源是手写轮廓拉伸时，轮廓的边没有首尾相接，拉出来的壳是开放的。按布尔运算共面去排查会白费次数
                raise ValueError(
                    f"零件 {name} 的几何无效：实体的壳没有闭合（体积 {solid.Volume:.1f} mm³）。"
                    "最常见的原因是拉伸前的轮廓没有闭合：Part.Wire 里相邻两条边的终点和起点要重合，最后一条边要回到第一条边的起点。"
                    "逐条检查相邻边的端点坐标，不要凭眼睛看"
                )
            raise ValueError(
                f"零件 {name} 的几何无效（isValid 为 False）。常见原因：布尔运算的两个形状刚好共面或相切（把其中一个错开 0.01 mm 再试），"
                "或旋转、镜像后和别的形状贴在同一个面上，或扫掠路径自交"
            )
    # 一个零件可以由几块组成（例如一对按键），不强制合成一个实体；块数会在结果里报告
    PARTS[name] = (shape if len(solids) > 1 else solids[0], str(note))


PUBLIC = ["box", "cylinder", "cone", "sphere", "ellipsoid", "tube", "sweep", "fuse", "cut", "common", "move", "rotate", "mirror", "fillet", "part"]
