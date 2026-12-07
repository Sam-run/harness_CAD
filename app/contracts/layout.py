"""规划完成后、建模前的布局预检：按计划里的基础件参数估算包围盒，找出放不进容器的部件。

只读计划，不改计划，不调用 FreeCAD。比较对象是 validation.expect_within 的容器和部件，
口径与节点上 cad_validate 的包含检查（runtime/freecad/geometry/ops.py 的 _within_failures）一致：
容器有同轴内壁（管体）时比轴向和径向，没有内壁（实心体、方盒）时比包围盒的三个方向。

这是估算，原则是宁可漏报，不误报：
- 开窗管体按整圆估算外形，内壁不受开窗影响，所以不会多报。
- 叶片的轴向范围随弦长和扭转变化，取不到，叶片和叶片阵列只比径向。
- cad_modify_component 会改几何，被它改过的部件整体不参与比较。
- 容器由多段内孔半径不同的管体组成时（阶梯形机匣），不做径向比较，只比轴向。
- 只处理对已建组件的平移（cad_move_component）。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from app.contracts.jsfmt import coalesce

# 默认容差比例，与 cad_validate 的 bbox_tolerance_ratio 默认值一致。
DEFAULT_TOLERANCE_RATIO = 0.02
# 径向不放宽，只留一个数值误差（mm），与 ops.py 的 RADIAL_SLACK_MM 一致。
RADIAL_SLACK_MM = 0.01
# 最多报告的冲突条数，避免大阵列把页面刷满。
MAX_CONFLICTS = 8

_AXES = ("X", "Y", "Z")


@dataclass
class _Part:
    """一个已建组件的估算范围。box 里某个方向为 None 表示取不到，该方向不参与比较。

    loose 为真表示 box 是偏大的上界（扫掠件：路径点的包围盒外扩截面半宽，样条和圆角让真实范围略小）。
    上界用来判断“有没有连上”不会多报，但拿它比“放不放得进容器”或“尺寸对不对”会多报，所以这两项跳过 loose 的部件。

    rotated 为真表示 box 是旋转之后的真实范围（圆柱、圆锥取圆盘的精确值，长方体取八个角）。它比容器、比相邻部件都是对的，
    但 Scene 里的尺寸（直径、高度）是旋转之前的，沿各自的轴向，拿旋转后的包围盒去比会差几十个百分点，所以尺寸对账跳过它。
    """

    name: str
    box: dict[str, tuple[float, float] | None]
    inner_radius: float | None = None
    unknown: bool = False
    loose: bool = False
    rotated: bool = False

    def shift(self, delta: tuple[float, float, float]) -> None:
        for axis, amount in zip(_AXES, delta):
            span = self.box.get(axis)
            if span is not None:
                self.box[axis] = (span[0] + amount, span[1] + amount)

    def reach(self) -> float:
        """到 Z 轴的最大径向距离。X、Y 都取不到时为 0。"""
        value = 0.0
        for axis in ("X", "Y"):
            span = self.box.get(axis)
            if span is not None:
                value = max(value, abs(span[0]), abs(span[1]))
        return value


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number(value: Any) -> float:
    return float(value) if _is_number(value) else 0.0


def _positive(params: dict[str, Any], key: str) -> float | None:
    value = params.get(key)
    return float(value) if _is_number(value) and value > 0 else None


def _origin(args: dict[str, Any]) -> tuple[float, float, float]:
    position = args.get("position")
    if not isinstance(position, dict):
        return 0.0, 0.0, 0.0
    return _number(position.get("x")), _number(position.get("y")), _number(position.get("z"))


def _rotation(args: dict[str, Any]) -> Callable[[tuple[float, float, float]], tuple[float, float, float]] | None:
    """rotation 对应的旋转函数：先绕世界 X、再 Y、最后 Z（度）。没写、不是对象或全为 0 时返回 None。"""
    spec = args.get("rotation")
    if not isinstance(spec, dict):
        return None
    ax, ay, az = (math.radians(_number(spec.get(key))) for key in ("x", "y", "z"))
    if not (ax or ay or az):
        return None
    cx, sx, cy, sy, cz, sz = math.cos(ax), math.sin(ax), math.cos(ay), math.sin(ay), math.cos(az), math.sin(az)

    def rotate(v: tuple[float, float, float]) -> tuple[float, float, float]:
        x, y, z = v
        y, z = y * cx - z * sx, y * sx + z * cx  # 绕 X
        x, z = x * cy + z * sy, -x * sy + z * cy  # 绕 Y
        x, y = x * cz - y * sz, x * sz + y * cz  # 绕 Z
        return x, y, z

    return rotate


def _rotated_disc_box(
    centers_radii: list[tuple[tuple[float, float, float], float]], axis: tuple[float, float, float]
) -> dict[str, tuple[float, float] | None]:
    """若干个圆盘（圆心、半径，法线都是 axis）的并集包围盒。圆盘在世界轴 i 上的半径方向范围是 r·√(1 - a_i²)，这是精确值。"""
    box: dict[str, tuple[float, float] | None] = {}
    for name, index in zip(_AXES, range(3)):
        half = math.sqrt(max(0.0, 1.0 - axis[index] ** 2))
        lows = [center[index] - radius * half for center, radius in centers_radii]
        highs = [center[index] + radius * half for center, radius in centers_radii]
        box[name] = (min(lows), max(highs))
    return box


def _primitive(args: dict[str, Any]) -> _Part | None:
    """cad_create_primitive 的估算范围，rotation 按旋转后的真实范围算（圆柱、圆锥、管取圆盘的精确范围，长方体取八个角）。

    参数缺失或不是正数时返回 None，这类错误由 check_plan 报告。
    """
    name, kind = args.get("component_name"), args.get("primitive_type")
    params = args.get("parameters")
    if not isinstance(name, str) or not isinstance(params, dict):
        return None
    ox, oy, oz = _origin(args)
    rotate = _rotation(args)
    if kind in ("cylinder", "cone", "tube"):
        height = _positive(params, "height")
        if kind == "cylinder":
            base = top = _positive(params, "radius")
        elif kind == "tube":
            base = top = _positive(params, "outer_radius")
        else:
            base, top = _number(params.get("radius1")), _number(params.get("radius2"))
            if not (base or top):
                return None
        radius = max(base or 0.0, top or 0.0)
        if height is None or base is None or top is None or not radius:
            return None
        inner = _positive(params, "inner_radius") if kind == "tube" else None
        if rotate is not None:
            # 倾斜后内孔不再沿 Z，内孔半径和轴向范围的比较都不适用，只留下包围盒
            axis = rotate((0.0, 0.0, 1.0))
            end = rotate((0.0, 0.0, height))
            box = _rotated_disc_box([((ox, oy, oz), base), ((ox + end[0], oy + end[1], oz + end[2]), top)], axis)
            return _Part(name, box, rotated=True)
        return _Part(
            name,
            {"X": (ox - radius, ox + radius), "Y": (oy - radius, oy + radius), "Z": (oz, oz + height)},
            inner_radius=inner,
        )
    if kind == "box":
        length, width, height = _positive(params, "length"), _positive(params, "width"), _positive(params, "height")
        if length is None or width is None or height is None:
            return None
        if rotate is not None:
            corners = [rotate((dx, dy, dz)) for dx in (0.0, length) for dy in (0.0, width) for dz in (0.0, height)]
            return _Part(
                name,
                {axis: (o + min(c[i] for c in corners), o + max(c[i] for c in corners)) for i, (axis, o) in enumerate(zip(_AXES, (ox, oy, oz)))},
                rotated=True,
            )
        return _Part(name, {"X": (ox, ox + length), "Y": (oy, oy + width), "Z": (oz, oz + height)})
    if kind == "sphere":
        radius = _positive(params, "radius")
        if radius is None:
            return None
        return _Part(
            name,
            {"X": (ox - radius, ox + radius), "Y": (oy - radius, oy + radius), "Z": (oz - radius, oz + radius)},
        )
    return None


def _sweep(args: dict[str, Any]) -> _Part | None:
    """cad_create_sweep 的估算范围：路径各点的包围盒，向外扩截面最大半宽。

    这是偏大的上界（loose）：样条不会超出各点太多，但截面是椭圆或圆角矩形、又只在转弯平面里朝外，真实范围略小。
    路径缺点或坐标不是数时返回 None，这类错误由 check_plan 报告。
    """
    name, path = args.get("component_name"), args.get("path")
    if not isinstance(name, str) or not isinstance(path, list) or len(path) < 2:
        return None
    points = []
    for point in path:
        if not isinstance(point, dict) or not all(_is_number(point.get(axis)) for axis in ("x", "y", "z")):
            return None
        points.append((float(point["x"]), float(point["y"]), float(point["z"])))
    sizes = [_positive(args, key) for key in ("width", "thickness", "end_width", "end_thickness")]
    sizes = [size for size in sizes if size is not None]
    if not sizes:
        return None
    reach = max(sizes) / 2.0
    box = {axis: (min(p[i] for p in points) - reach, max(p[i] for p in points) + reach) for i, axis in enumerate(_AXES)}
    return _Part(name, box, loose=True)


def _blade(args: dict[str, Any]) -> _Part | None:
    name, tip = args.get("component_name"), args.get("tip_radius")
    if not isinstance(name, str) or not _is_number(tip) or tip <= 0:
        return None
    # 叶片沿 +X 伸出，截面的弦向在 Z，周向厚度在 Y。弦长和扭转决定的轴向范围取不到，所以 Z 不比较。
    return _Part(name, {"X": (0.0, float(tip)), "Y": (-float(tip), float(tip)), "Z": None})


def _circular_pattern(source: _Part, name: str) -> _Part:
    """绕 Z 轴的圆周阵列：径向范围取源件到轴的最大距离，轴向同源件。"""
    reach = source.reach()
    return _Part(
        name,
        {"X": (-reach, reach), "Y": (-reach, reach), "Z": source.box.get("Z")},
        inner_radius=source.inner_radius,
        unknown=source.unknown,
        loose=source.loose,
        rotated=source.rotated,
    )


def _linear_pattern(source: _Part, name: str, count: int, spacing: float) -> _Part:
    z_span = source.box.get("Z")
    merged: tuple[float, float] | None = None
    if z_span is not None:
        last = spacing * (count - 1)
        merged = (min(z_span[0], z_span[0] + last), max(z_span[1], z_span[1] + last))
    return _Part(
        name,
        {"X": source.box.get("X"), "Y": source.box.get("Y"), "Z": merged},
        inner_radius=source.inner_radius,
        unknown=source.unknown,
        loose=source.loose,
        rotated=source.rotated,
    )


def _estimate_parts(steps: list[dict[str, Any]]) -> dict[str, _Part]:
    """按步骤顺序估算每个组件的范围。后面的步骤只能引用前面已有的组件。"""
    parts: dict[str, _Part] = {}
    for step in steps:
        tool, args = step.get("tool"), step.get("arguments")
        if not isinstance(args, dict):
            continue
        if tool in ("cad_create_primitive", "cad_create_blade", "cad_create_sweep"):
            part = {"cad_create_primitive": _primitive, "cad_create_blade": _blade, "cad_create_sweep": _sweep}[tool](args)
            if part is not None:
                parts[part.name] = part
        elif tool in ("cad_create_pattern", "cad_create_linear_pattern"):
            source = parts.get(args.get("source_component"))
            suffix = "_Pattern" if tool == "cad_create_pattern" else "_LinearPattern"
            name = coalesce(args.get("component_name"), f"{args.get('source_component')}{suffix}")
            if source is None or not isinstance(name, str):
                continue
            if tool == "cad_create_pattern":
                parts[name] = _circular_pattern(source, name)
                continue
            count, spacing = args.get("count"), args.get("spacing_mm")
            if isinstance(count, int) and not isinstance(count, bool) and _is_number(spacing):
                parts[name] = _linear_pattern(source, name, count, float(spacing))
        elif tool == "cad_move_component":
            offset, names = args.get("offset"), args.get("component_names")
            if not isinstance(offset, dict) or not isinstance(names, list):
                continue
            delta = (_number(offset.get("x")), _number(offset.get("y")), _number(offset.get("z")))
            for target in names:
                if target in parts:
                    parts[target].shift(delta)
        elif tool == "cad_modify_component":
            target = args.get("component_name")
            if target in parts:
                parts[target].unknown = True
        elif tool == "cad_rotate_component":
            # 绕任意中心旋转后的范围要看形状才能算准（圆柱不是它的包围盒），取不到就不参与比较
            names = args.get("component_names")
            for target in names if isinstance(names, list) else []:
                if target in parts:
                    parts[target].unknown = True
    return parts


def _tolerance(plan: dict[str, Any], validate_args: dict[str, Any]) -> float:
    """容差比例：校验步骤自己写的优先，其次是计划级的 validation，最后是默认值。"""
    for source in (validate_args, plan.get("validation")):
        ratio = source.get("bbox_tolerance_ratio") if isinstance(source, dict) else None
        if _is_number(ratio) and ratio >= 0:
            return float(ratio)
    return DEFAULT_TOLERANCE_RATIO


def _fmt(value: float) -> str:
    return f"{value:g}"


def layout_conflicts(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """规划里放不进容器的部件。没有包含检查、或估算不出范围时返回空列表。

    每条冲突含 kind（axial、radial、bbox）、component、container、axis、actual、allowed 和一句 message。
    """
    steps = plan.get("steps")
    if not isinstance(steps, list):
        return []
    steps = [step for step in steps if isinstance(step, dict)]
    validate_step = next((step for step in steps if step.get("tool") == "cad_validate"), None)
    validate_args = validate_step["arguments"] if validate_step and isinstance(validate_step.get("arguments"), dict) else {}
    # 校验步骤自带的期望是节点真正执行的，优先于计划级的 validation
    validation = plan.get("validation")
    within = validate_args.get("expect_within") or (validation.get("expect_within") if isinstance(validation, dict) else None)
    if not isinstance(within, dict):
        return []
    container_names, component_names = within.get("container"), within.get("components")
    if not isinstance(container_names, list) or not isinstance(component_names, list):
        return []

    parts = _estimate_parts(steps)
    containers = [parts[name] for name in container_names if name in parts and not parts[name].unknown and not parts[name].loose]
    if not containers or len(containers) != len(container_names):
        return []

    tolerance = _tolerance(plan, validate_args)
    envelope: dict[str, tuple[float, float]] = {}
    for axis in _AXES:
        spans = [container.box.get(axis) for container in containers]
        if all(span is not None for span in spans):
            envelope[axis] = (min(span[0] for span in spans), max(span[1] for span in spans))
    inner_radii = {container.inner_radius for container in containers if container.inner_radius is not None}
    has_bore = bool(inner_radii)
    bore_radius = next(iter(inner_radii)) if len(inner_radii) == 1 else None

    label = "、".join(str(name) for name in container_names)
    conflicts: list[dict[str, Any]] = []
    for name in component_names:
        part = parts.get(name)
        if part is None or part.unknown or part.loose:
            continue
        axes = ("Z",) if has_bore else _AXES
        for axis in axes:
            span, limit = part.box.get(axis), envelope.get(axis)
            if span is None or limit is None:
                continue
            slack = (limit[1] - limit[0]) * tolerance
            if span[0] < limit[0] - slack or span[1] > limit[1] + slack:
                conflicts.append(
                    {
                        "kind": "axial" if axis == "Z" else "bbox",
                        "component": name,
                        "container": label,
                        "axis": axis,
                        "actual": [round(span[0], 3), round(span[1], 3)],
                        "allowed": [round(limit[0], 3), round(limit[1], 3)],
                        "message": f"{name} 在 {label} 之外：{axis} 方向 [{_fmt(span[0])}, {_fmt(span[1])}] "
                        f"超出 [{_fmt(limit[0])}, {_fmt(limit[1])}]（单位 mm）",
                    }
                )
        if bore_radius is not None and part.reach() - bore_radius > RADIAL_SLACK_MM:
            reach = part.reach()
            conflicts.append(
                {
                    "kind": "radial",
                    "component": name,
                    "container": label,
                    "axis": "R",
                    "actual": round(reach, 3),
                    "allowed": round(bore_radius, 3),
                    "message": f"{name} 的最大半径 {_fmt(reach)} 超过 {label} 的内孔半径 {_fmt(bore_radius)}"
                    "（单位 mm），平移解决不了，要缩小部件或加大内孔",
                }
            )
    return conflicts[:MAX_CONFLICTS]


# ---------------------------------------------------------------- 连通性与按组件尺寸（复盘 P3a、P4）
#
# 两项检查都按 Scene 的组件对账：计划步骤上的 component_id 把同一组件的多个基础件归到一起，
# 它们的估算范围取并集。口径与上面一致，宁可漏报，不误报：
# - 步骤没有 component_id、范围有取不到的方向（叶片、阵列的轴向）、被 cad_modify_component 改过的，都不比较；
# - 只提示，不拦截建模，不改计划。

# 关系要求相连的两个组件，包围盒间距超过这个值才报断开（mm）。
CONNECT_SLACK_MM = 0.5
# 同一组件相邻两段的包围盒间距超过这个值就算断开（mm），只留数值误差。
SEGMENT_SLACK_MM = 1e-6
# 按组件尺寸对账的默认容差。跨坐标轴、按大小排序后比较，比 cad_validate 的包围盒容差放宽。
COMPONENT_SIZE_TOLERANCE = 0.10
# 尺寸名含这些片段的不是外形包络的一条边（内径、壁厚、间距、叶片参数等），不参与对账。
_NON_ENVELOPE_NAME_PARTS = (
    "inner", "wall", "spacing", "pitch", "offset", "clearance", "gap", "chord",
    "hub", "root", "tip", "fillet", "chamfer", "hole", "bolt", "angle", "count",
)
# 回转体的径向尺寸：一个直径对应包围盒的两条边。
_DIAMETER_SUFFIXES = ("diameter",)
_RADIUS_SUFFIXES = ("radius",)


def _created_name(step: dict[str, Any]) -> str | None:
    """这一步创建的组件名，与 _estimate_parts 的取名一致。不创建组件时返回 None。"""
    tool, args = step.get("tool"), step.get("arguments")
    if not isinstance(args, dict):
        return None
    if tool in ("cad_create_primitive", "cad_create_blade", "cad_create_sweep"):
        name = args.get("component_name")
    elif tool in ("cad_create_pattern", "cad_create_linear_pattern"):
        suffix = "_Pattern" if tool == "cad_create_pattern" else "_LinearPattern"
        name = coalesce(args.get("component_name"), f"{args.get('source_component')}{suffix}")
    else:
        return None
    return name if isinstance(name, str) else None


def _parts_by_component(steps: list[dict[str, Any]]) -> tuple[dict[str, _Part], dict[str, list[str]]]:
    """估算范围，以及每个 component_id 下按步骤顺序创建的组件名。"""
    parts = _estimate_parts(steps)
    groups: dict[str, list[str]] = {}
    for step in steps:
        component_id, name = step.get("component_id"), _created_name(step)
        if not isinstance(component_id, str) or not component_id or name is None or name not in parts:
            continue
        names = groups.setdefault(component_id, [])
        if name not in names:
            names.append(name)
    return parts, groups


def _union(parts: list[_Part]) -> dict[str, tuple[float, float]] | None:
    """几个部件范围的并集。有部件被改过几何、或任一方向取不到时返回 None。"""
    if not parts or any(part.unknown for part in parts):
        return None
    box: dict[str, tuple[float, float]] = {}
    for axis in _AXES:
        spans = [part.box.get(axis) for part in parts]
        if any(span is None for span in spans):
            return None
        box[axis] = (min(span[0] for span in spans), max(span[1] for span in spans))
    return box


def _gap(a: dict[str, tuple[float, float]], b: dict[str, tuple[float, float]]) -> float:
    """两个包围盒之间的最短距离。接触或重叠时为 0。"""
    total = 0.0
    for axis in _AXES:
        (a0, a1), (b0, b1) = a[axis], b[axis]
        apart = max(0.0, max(a0, b0) - min(a1, b1))
        total += apart * apart
    return total ** 0.5


def _repeated(scene: dict[str, Any] | None) -> set[str]:
    """count 大于 1 的组件（多级压气机、多个涡轮盘等）。

    它们的各份本来就分开摆放，Scene 的尺寸也是单份的，所以不做分段连通和按组件尺寸对账。
    """
    if not isinstance(scene, dict):
        return set()
    repeated = {
        c["id"]
        for c in scene.get("components") or []
        if isinstance(c, dict) and isinstance(c.get("id"), str) and _is_number(c.get("count")) and c["count"] > 1
    }
    # 没写 count、但有计数尺寸（stage_count、count 等，单位 count）大于 1 的组件，同样是多份。
    for dim in scene.get("dimensions") or []:
        if isinstance(dim, dict) and dim.get("unit") == "count" and _is_number(dim.get("value")) and dim["value"] > 1:
            repeated.add(dim.get("component_id"))
    return repeated


def _component_names(scene: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(scene, dict):
        return {}
    return {
        c["id"]: str(c.get("name") or c["id"])
        for c in scene.get("components") or []
        if isinstance(c, dict) and isinstance(c.get("id"), str)
    }


def connectivity_conflicts(plan: dict[str, Any], scene: dict[str, Any] | None) -> list[dict[str, Any]]:
    """计划里该连着却分开的部件（复盘 P3a）。

    两类：
    - segment：同一组件的相邻两段（例如耳挂的三段方棒）包围盒不接触。count 大于 1 的组件不查；
    - disconnected：Scene 里 connected 或 contains 关系的两个组件，包围盒间距超过 CONNECT_SLACK_MM。
    每条含 kind、component、other（组件名或 FreeCAD 组件名）、gap（mm）和一句 message。
    """
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list):
        return []
    parts, groups = _parts_by_component([step for step in steps if isinstance(step, dict)])
    labels = _component_names(scene)
    repeated = _repeated(scene)
    conflicts: list[dict[str, Any]] = []

    for component_id, names in groups.items():
        if component_id in repeated:
            continue
        label = labels.get(component_id, component_id)
        for first, second in pairwise(names):
            a, b = _union([parts[first]]), _union([parts[second]])
            if a is None or b is None:
                continue
            gap = _gap(a, b)
            if gap > SEGMENT_SLACK_MM:
                conflicts.append({
                    "kind": "segment",
                    "component": first,
                    "other": second,
                    "gap": round(gap, 3),
                    "message": f"{label} 的 {first} 与 {second} 相距 {_fmt(round(gap, 3))} mm，没有连在一起",
                })

    relations = scene.get("relations") if isinstance(scene, dict) else None
    for relation in relations or []:
        if not isinstance(relation, dict) or relation.get("type") not in ("connected", "contains"):
            continue
        source, target = relation.get("from"), relation.get("to")
        if source == target or source not in groups or target not in groups:
            continue
        a = _union([parts[name] for name in groups[source]])
        b = _union([parts[name] for name in groups[target]])
        if a is None or b is None:
            continue
        gap = _gap(a, b)
        if gap > CONNECT_SLACK_MM:
            word = "相连" if relation["type"] == "connected" else "包含"
            conflicts.append({
                "kind": "disconnected",
                "component": labels.get(source, source),
                "other": labels.get(target, target),
                "gap": round(gap, 3),
                "message": f"{labels.get(source, source)} 与 {labels.get(target, target)} 相距 {_fmt(round(gap, 3))} mm，"
                f"Scene 里它们是{word}关系",
            })
    return conflicts[:MAX_CONFLICTS]


def _envelope_values(dims: list[dict[str, Any]]) -> list[float] | None:
    """组件外形包络的三条边（按 Scene 尺寸推出）。推不出恰好三条时返回 None，不比较。"""
    values: list[float] = []
    for dim in dims:
        name = str(dim.get("name", "")).lower()
        if any(part in name for part in _NON_ENVELOPE_NAME_PARTS):
            continue
        value = dim.get("value")
        if not _is_number(value) or value <= 0:
            continue
        if name.endswith(_DIAMETER_SUFFIXES):
            values += [float(value), float(value)]
        elif name.endswith(_RADIUS_SUFFIXES):
            values += [2.0 * float(value), 2.0 * float(value)]
        else:
            values.append(float(value))
    return values if len(values) == 3 else None


def component_size_conflicts(
    plan: dict[str, Any],
    scene: dict[str, Any] | None,
    tolerance: float = COMPONENT_SIZE_TOLERANCE,
) -> list[dict[str, Any]]:
    """计划里组件的外形与 Scene 尺寸对不上的地方（复盘 P4）。

    每个组件：计划里同一 component_id 的部件范围取并集，三条边按大小排序；Scene 里该组件的 mm 尺寸
    推出三条边（直径、半径各算两条），也按大小排序，逐条比较。排序后比较绕开了朝向：规划可以决定
    哪个尺寸落在哪个轴上。偏差超过 tolerance 报 kind 为 component_size。
    推不出恰好三条边（尺寸缺项、多出内径壁厚之类）的组件、count 大于 1 的组件不比较。
    """
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not isinstance(scene, dict):
        return []
    parts, groups = _parts_by_component([step for step in steps if isinstance(step, dict)])
    labels = _component_names(scene)
    by_component: dict[str, list[dict[str, Any]]] = {}
    for dim in scene.get("dimensions") or []:
        if isinstance(dim, dict) and dim.get("unit") == "mm":
            by_component.setdefault(dim.get("component_id"), []).append(dim)

    repeated = _repeated(scene)
    conflicts: list[dict[str, Any]] = []
    for component_id, names in groups.items():
        if component_id in repeated:
            continue
        expected = _envelope_values(by_component.get(component_id, []))
        box = _union([parts[name] for name in names])
        if expected is None or box is None or any(parts[name].loose or parts[name].rotated for name in names):
            continue
        actual = sorted((box[axis][1] - box[axis][0] for axis in _AXES), reverse=True)
        expected = sorted(expected, reverse=True)
        worst = max(range(3), key=lambda i: abs(actual[i] - expected[i]) / expected[i])
        deviation = (actual[worst] - expected[worst]) / expected[worst]
        if abs(deviation) <= tolerance:
            continue
        label = labels.get(component_id, component_id)
        conflicts.append({
            "kind": "component_size",
            "component": label,
            "actual": [round(v, 3) for v in actual],
            "expected": [round(v, 3) for v in expected],
            "deviation": round(deviation, 3),
            "message": f"{label} 建出来是 {' × '.join(_fmt(round(v, 3)) for v in actual)} mm，"
            f"Scene 里是 {' × '.join(_fmt(v) for v in expected)} mm，"
            f"相差 {deviation:+.0%}（三边按大小排序后比较）",
        })
    return conflicts[:MAX_CONFLICTS]
