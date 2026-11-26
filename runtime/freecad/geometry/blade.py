"""扭转叶片的参数化几何生成器（在 FreeCAD 自带 Python 里运行，不依赖 Agent 的 Python 环境）。

坐标系：Z 轴是旋转轴；叶片沿 +X 方向伸出，截面位于以 X=r 为中心的 YZ 平面，
弦向沿 Z（轴向），厚度沿 Y（周向）。叶片中心线在 z=0 附近。
"""

from __future__ import annotations

import math

import Part
from FreeCAD import Vector

# 翼型每侧的点数。越大越光滑，放样越慢
POINTS_PER_SIDE = 14


def _thickness(x: float, t: float) -> float:
    """NACA 00xx 厚度分布的半厚度（尾缘系数取闭合形式）。"""
    return 5 * t * (0.2969 * math.sqrt(x) - 0.1260 * x - 0.3516 * x**2 + 0.2843 * x**3 - 0.1036 * x**4)


def airfoil_wire(chord: float, thickness_ratio: float, radius: float, twist_deg: float) -> Part.Wire:
    n = POINTS_PER_SIDE
    xs = [(1 - math.cos(math.pi * i / n)) / 2 for i in range(n + 1)]  # 前缘处点更密
    upper = [(x, _thickness(x, thickness_ratio)) for x in xs]
    lower = [(x, -_thickness(x, thickness_ratio)) for x in reversed(xs[1:-1])]
    angle = math.radians(twist_deg)
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    points = []
    for x, y in upper + lower:
        along_chord = (x - 0.5) * chord  # 以半弦为中心，扭转绕截面中心
        across = y * chord
        points.append(Vector(radius, across * cos_a - along_chord * sin_a, across * sin_a + along_chord * cos_a))
    points.append(points[0])
    return Part.makePolygon(points)


def make_blade_shape(
    hub_radius: float,
    tip_radius: float,
    root_chord: float,
    tip_chord: float,
    thickness_ratio: float,
    twist_deg: float,
    sections: int = 5,
    overlap_into_hub: float = 5.0,
) -> Part.Shape:
    """多个翼型截面沿径向放样。叶根向轮毂内多延伸 overlap_into_hub，保证与轮毂融合后是同一个实体。"""
    if sections < 2:
        raise ValueError("sections 至少为 2")
    if tip_radius <= hub_radius:
        raise ValueError("tip_radius 必须大于 hub_radius")
    start = hub_radius - overlap_into_hub
    wires = []
    for i in range(sections):
        f = i / (sections - 1)
        radius = start + f * (tip_radius - start)
        chord = root_chord + f * (tip_chord - root_chord)
        # 扭转量按"从叶根到叶尖"的比例分布，叶根（含重叠段起点）为 0
        wires.append(airfoil_wire(chord, thickness_ratio, radius, twist_deg * f))
    shape = Part.makeLoft(wires, True, False, False)
    if not shape.isValid() or len(shape.Solids) != 1 or shape.Volume <= 0:
        raise ValueError("叶片放样结果无效，请检查弦长、厚度比和扭转角")
    return shape
