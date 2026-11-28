"""同轴细长模型的预览视角。只用标准库，不依赖 FreeCAD，可以在普通 Python 里单测。

发动机、涡轮机匣这类模型沿 Z 轴细长（Z 向长度不小于外径的 AXIAL_RATIO 倍），参考图里转轴是水平的、进气端在左。
这类模型按下面的约定出图：
- 转轴水平：Z 小端（进气端）在左，Z 大端（尾锥）在右。
- 相机在 -Y 一侧。开窗的管体窗口朝 -Y，所以窗口正对观察者，内部结构看得见。
- 屏幕朝上的方向取 -X。相机在 -Y 侧、Z 向右时，朝上只能是 -X：取 +X 会让进气端跑到右边。
- 等轴测相机在进气端一侧（Z 小的一侧），所以进气锥正对观察者；计划里的进气锥都放在 Z 小端。

扁平的模型（风扇转子）不走这里，仍然是 Z 轴向上，视角表在 ops.py 的 PREVIEW_VIEWS。
浏览器端的查看器用同样的约定（client-src/views.js），tests/js/views.test.js 会逐项核对两边一致。
"""

from __future__ import annotations

import math

# Z 向长度不小于 max(X 向, Y 向) 的这么多倍，才算同轴细长模型
AXIAL_RATIO = 1.5
# 等轴测视角：从屏幕朝上方向抬高的角度，和从 -Y 正视方向朝进气端转开的角度（度）
AXIAL_ISO_ELEVATION = 16.0
AXIAL_ISO_AZIMUTH = 24.0
AXIAL_UP = (-1.0, 0.0, 0.0)
# 侧视的相机在 +X 侧，和屏幕朝上方向（-X）反向平行，朝向会退化。沿 -Y 偏一点：偏向 -Y 时 Z 仍向右、屏幕朝上是 -Y，
# 正好是正视图绕转轴转 90° 的结果；偏向 +Y 会把 Z 翻到左边。查看器里 top 视角也用同样的办法避开极点
AXIAL_SIDE_NUDGE = 0.001


def is_axial(size) -> bool:
    """size 是包围盒的 (X 向, Y 向, Z 向) 尺寸。"""
    x, y, z = size
    return z > 0 and z >= AXIAL_RATIO * max(x, y)


def _unit(v):
    length = math.sqrt(sum(c * c for c in v))
    return tuple(c / length for c in v)


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def axial_toward(view: str):
    """从目标指向相机的单位向量。"""
    e, a = math.radians(AXIAL_ISO_ELEVATION), math.radians(AXIAL_ISO_AZIMUTH)
    towards = {
        "iso": (-math.sin(e), -math.cos(e) * math.cos(a), -math.cos(e) * math.sin(a)),
        "front": (0.0, -1.0, 0.0),
        "side": (1.0, -AXIAL_SIDE_NUDGE, 0.0),
        "top": (0.0, 0.0, 1.0),
    }
    return _unit(towards[view])


def axial_basis(view: str):
    """正交相机的 (右向量, 上向量, 指向相机的单位向量)。"""
    toward = axial_toward(view)
    forward = tuple(-c for c in toward)
    right = _unit(_cross(forward, AXIAL_UP))
    up = _cross(right, forward)
    return right, up, toward
