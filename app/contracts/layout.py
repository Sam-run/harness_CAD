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

from dataclasses import dataclass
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
    """一个已建组件的估算范围。box 里某个方向为 None 表示取不到，该方向不参与比较。"""

    name: str
    box: dict[str, tuple[float, float] | None]
    inner_radius: float | None = None
    unknown: bool = False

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


def _primitive(args: dict[str, Any]) -> _Part | None:
    """cad_create_primitive 的估算范围。参数缺失或不是正数时返回 None，这类错误由 check_plan 报告。"""
    name, kind = args.get("component_name"), args.get("primitive_type")
    params = args.get("parameters")
    if not isinstance(name, str) or not isinstance(params, dict):
        return None
    ox, oy, oz = _origin(args)
    if kind in ("cylinder", "cone", "tube"):
        height = _positive(params, "height")
        if kind == "cylinder":
            radius = _positive(params, "radius")
        elif kind == "tube":
            radius = _positive(params, "outer_radius")
        else:
            radius = max(_number(params.get("radius1")), _number(params.get("radius2"))) or None
        if height is None or radius is None:
            return None
        inner = _positive(params, "inner_radius") if kind == "tube" else None
        return _Part(
            name,
            {"X": (ox - radius, ox + radius), "Y": (oy - radius, oy + radius), "Z": (oz, oz + height)},
            inner_radius=inner,
        )
    if kind == "box":
        length, width, height = _positive(params, "length"), _positive(params, "width"), _positive(params, "height")
        if length is None or width is None or height is None:
            return None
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
    )


def _estimate_parts(steps: list[dict[str, Any]]) -> dict[str, _Part]:
    """按步骤顺序估算每个组件的范围。后面的步骤只能引用前面已有的组件。"""
    parts: dict[str, _Part] = {}
    for step in steps:
        tool, args = step.get("tool"), step.get("arguments")
        if not isinstance(args, dict):
            continue
        if tool in ("cad_create_primitive", "cad_create_blade"):
            part = _primitive(args) if tool == "cad_create_primitive" else _blade(args)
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
    containers = [parts[name] for name in container_names if name in parts and not parts[name].unknown]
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
        if part is None or part.unknown:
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
