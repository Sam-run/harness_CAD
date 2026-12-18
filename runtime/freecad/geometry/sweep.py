"""沿路径扫掠：弯曲的条带、杆、拱形件。

只做几何，不碰文档，也不依赖 ops.py（ops.py 依赖本模块）。失败抛 ValueError，消息直接给用户看。

约定：
- 路径是依次穿过各点的光滑样条（2 个点是直线）。
- 截面垂直于路径，沿路径推进。厚度方向取 thickness_direction 在截面平面里的投影，宽度方向是切线叉乘厚度方向。
  例如路径画在 XZ 平面里、thickness_direction 为 Y 时，宽度在 XZ 平面内（弯曲平面内），厚度垂直于它。
- 截面尺寸从起点到终点沿弧长线性渐变。
"""

from __future__ import annotations

import math
from itertools import pairwise

import Part
from FreeCAD import Matrix, Placement, Vector

# 相邻路径点的最小间距（mm），太近的点会让样条插值失败
MIN_SEGMENT_MM = 0.01
# 路径切线与厚度方向的夹角太小（点积绝对值超过它，约 11°）时，截面朝向没有定义
PARALLEL_LIMIT = 0.98
# 沿路径检查曲率和朝向的采样数
SAMPLES = 64
# 扫掠体积与"截面积沿路径积分"相差超过这个比例，说明扫掠结果不对
VOLUME_TOLERANCE = 0.05
# 本次运行里自动调整过什么，给调用方（脚本运行器）收集后告诉模型。每次运行开始前由调用方清空
NOTICES: list[str] = []
# 路径比截面弯得急时，等比缩小截面到刚好通过，缩小幅度的下限（0.75 即最多缩小 25%）；再小就报错，让模型改路径
MIN_SHRINK = 0.75
# 缩到刚好通过会让内侧几乎贴边，再留一点余量
SHRINK_MARGIN = 0.97
# 缩小截面最多尝试几轮（缩小会改变渐变截面的各处半宽，一轮不一定够）
SHRINK_ROUNDS = 3


def _unit(v: Vector) -> Vector:
    out = Vector(v)
    out.normalize()
    return out


def _frame(tangent: Vector, hint: Vector) -> tuple[Vector, Vector, Vector]:
    """路径某点的截面坐标系 (t 切线, b 厚度方向, w 宽度方向)。b 是 hint 去掉沿 t 的分量后单位化。"""
    t = _unit(tangent)
    b = Vector(hint) - t * Vector(hint).dot(t)
    if b.Length < 1e-9:
        raise ValueError("路径方向与 thickness_direction 平行，截面朝向没有定义，换一个 thickness_direction")
    b = _unit(b)
    return t, b, t.cross(b)


def _local_to_world(center: Vector, t: Vector, b: Vector, w: Vector) -> Placement:
    """局部坐标 (x, y, z) = (厚度方向, 宽度方向, 切线)。b × w = t，是右手系。"""
    return Placement(Matrix(
        b.x, w.x, t.x, center.x,
        b.y, w.y, t.y, center.y,
        b.z, w.z, t.z, center.z,
        0, 0, 0, 1,
    ))


def _section(profile: str, width: float, thickness: float, corner: float, center: Vector, t: Vector, b: Vector, w: Vector):
    """一个截面的闭合线框，放在 center，垂直于 t。局部 x 是厚度，y 是宽度。

    两端的截面用同一套构造，起点和边的数量一致，放样时才不会错位扭转。
    """
    half_w, half_t = width / 2.0, thickness / 2.0
    if profile == "ellipse":
        # 单位圆按 (厚度, 宽度) 非均匀缩放：两端起点都在局部 +x，宽扁和窄高的椭圆之间渐变也不会错位
        edge = Part.makeCircle(1.0, Vector(0, 0, 0), Vector(0, 0, 1))
        edge = edge.transformGeometry(Matrix(half_t, 0, 0, 0, 0, half_w, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1))
        wire = Part.Wire(edge)
    else:
        def p(x: float, y: float) -> Vector:
            return Vector(x, y, 0)

        if corner <= 0:
            pts = [p(-half_t, -half_w), p(half_t, -half_w), p(half_t, half_w), p(-half_t, half_w)]
            wire = Part.makePolygon([*pts, pts[0]])
        else:
            r = corner

            def arc(cx: float, cy: float, start_deg: float):
                def at(deg: float) -> Vector:
                    return p(cx + r * math.cos(math.radians(deg)), cy + r * math.sin(math.radians(deg)))

                return Part.Arc(at(start_deg), at(start_deg + 45), at(start_deg + 90)).toShape()

            line = Part.makeLine
            wire = Part.Wire([
                line(p(-half_t + r, -half_w), p(half_t - r, -half_w)), arc(half_t - r, -half_w + r, -90),
                line(p(half_t, -half_w + r), p(half_t, half_w - r)), arc(half_t - r, half_w - r, 0),
                line(p(half_t - r, half_w), p(-half_t + r, half_w)), arc(-half_t + r, half_w - r, 90),
                line(p(-half_t, half_w - r), p(-half_t, -half_w + r)), arc(-half_t + r, -half_w + r, 180),
            ])
    wire.Placement = _local_to_world(center, t, b, w)
    return wire


def _area(profile: str, width: float, thickness: float, corner: float) -> float:
    if profile == "ellipse":
        return math.pi * width * thickness / 4.0
    return width * thickness - (4.0 - math.pi) * corner * corner


# 自重叠检查的采样数：路径上取这么多个点，两两比较沿弧长相隔够远的那些
OVERLAP_SAMPLES = 120


def _check_no_self_overlap(curve, total: float, first: float, last: float, section_size, profile: str) -> None:
    """路径折回来靠近自己时，两段扫掠体会互相穿过，OpenCascade 却不一定报错（isValid 和体积都正常）。

    沿弧长相隔够远的两点（远到不是同一处转弯的两侧），脊线间距小于两处截面最大半宽之和时，两段的实体必然重叠，直接拒绝。
    截面半宽取宽、厚中较大者，偏保守：宽扁的截面在厚度方向没有那么宽，但转弯平面里它就是宽的，路径折回也多发生在这个平面里。
    """
    samples = []
    for i in range(OVERLAP_SAMPLES + 1):
        u = first + (last - first) * i / OVERLAP_SAMPLES
        fraction = curve.length(first, u) / total
        w, t = section_size(fraction)
        samples.append((curve.value(u), curve.length(first, u), max(w, t) / 2.0))
    for i in range(len(samples)):
        for j in range(i + 1, len(samples)):
            (p, s_p, r_p), (q, s_q, r_q) = samples[i], samples[j]
            # 弧长相隔小于两处截面的直径之和，是同一处转弯的两侧，本来就近
            if s_q - s_p < 2.0 * (r_p + r_q) + 1e-9:
                continue
            gap = (p - q).Length
            if gap < r_p + r_q - 1e-9:
                raise ValueError(
                    f"路径在 ({p.x:g}, {p.y:g}, {p.z:g}) 和 ({q.x:g}, {q.y:g}, {q.z:g}) 两处相距只有 {gap:.3g} mm，"
                    f"小于两处截面半宽之和 {r_p + r_q:.3g} mm，路径折回后扫掠体会和自己重叠。去掉折回的点，或缩小截面"
                )


def _scan_path(curve, tangent_at, first, last, total, hint, profile, width, thickness, end_width, end_thickness, corner_radius, pts, scale):
    """沿路径采样检查截面朝向和曲率。返回 (第一处过急的 (曲率半径, 截面半宽, 位置) 或 None, 截面积沿路径的积分体积)。

    scale 是截面整体缩放系数，用于缩小后复查。朝向退化直接抛错（缩小截面也救不了）。
    """
    w0, t0, w1, t1 = width * scale, thickness * scale, end_width * scale, end_thickness * scale
    corner = corner_radius * scale
    integral = 0.0
    previous_fraction = 0.0
    problem = None
    for i in range(SAMPLES + 1):
        s = i / SAMPLES
        if curve is None:
            u, tangent, fraction = None, tangent_at(s), s
        else:
            u = first + (last - first) * s
            tangent = tangent_at(u)
            fraction = curve.length(first, u) / total
        t = _unit(tangent)
        if abs(t.dot(hint)) > PARALLEL_LIMIT:
            where = pts[0] if curve is None else curve.value(u)
            raise ValueError(
                f"路径在 ({where.x:g}, {where.y:g}, {where.z:g}) 附近几乎平行于 thickness_direction，"
                "截面朝向会翻转，换一个与弯曲平面垂直的 thickness_direction（例如路径画在 XZ 平面时用 Y）"
            )
        w_now, t_now = w0 + (w1 - w0) * fraction, t0 + (t1 - t0) * fraction
        if curve is not None and problem is None:
            curvature = curve.curvature(u)
            if curvature > 1e-9:
                _, b, w = _frame(tangent, hint)
                normal = _unit(curve.normal(u))
                # 截面在弯曲方向（主法线）上的半宽：椭圆取支撑函数，矩形取边长投影之和（圆角会略小，按矩形偏保守）
                nb, nw = abs(normal.dot(b)), abs(normal.dot(w))
                reach = math.hypot(t_now / 2 * nb, w_now / 2 * nw) if profile == "ellipse" else t_now / 2 * nb + w_now / 2 * nw
                if 1.0 / curvature < reach:
                    problem = (1.0 / curvature, reach, curve.value(u))
        if i > 0:
            integral += _area(profile, w_now, t_now, corner) * (fraction - previous_fraction)
        previous_fraction = fraction
    return problem, integral * total


def make_sweep_shape(
    points: list[tuple[float, float, float]],
    profile: str,
    width: float,
    thickness: float,
    end_width: float,
    end_thickness: float,
    corner_radius: float,
    thickness_direction: tuple[float, float, float],
):
    """沿 points 扫掠出一个实体。返回 Part.Shape（单个 Solid）。不合格时抛 ValueError。"""
    pts = [Vector(*p) for p in points]
    for i, (a, b) in enumerate(pairwise(pts), start=1):
        if (b - a).Length < MIN_SEGMENT_MM:
            raise ValueError(f"路径第 {i} 个点和第 {i + 1} 个点几乎重合（相距 {(b - a).Length:g} mm），去掉多余的点")
    hint = Vector(*thickness_direction)
    if hint.Length < 1e-9:
        raise ValueError("thickness_direction 不能是零向量")
    hint = _unit(hint)

    curve = None
    if len(pts) == 2:
        spine = Part.Wire(Part.makeLine(pts[0], pts[1]))
        total = (pts[1] - pts[0]).Length
        first = last = None

        def tangent_at(_: float) -> Vector:
            return pts[1] - pts[0]
    else:
        try:
            curve = Part.BSplineCurve()
            curve.interpolate(pts)
        except Exception as exc:  # noqa: BLE001  OCC 的插值错误类型不固定
            raise ValueError(f"路径点无法插值成光滑曲线（{exc}），检查点是否重复、顺序是否合理") from None
        spine = Part.Wire(curve.toShape())
        first, last = curve.FirstParameter, curve.LastParameter
        total = curve.length(first, last)

        def tangent_at(u: float) -> Vector:
            return curve.tangent(u)[0]

    # 沿路径采样：截面朝向不能退化，路径不能比截面弯得更急（否则内侧自相交，OpenCascade 不一定报错）。
    # 弯得太急时，把截面等比缩小到刚好通过（最多缩小 25%），并记下缩了多少，由调用方告诉模型。
    scale = 1.0
    worst: tuple[float, Vector] | None = None  # 缩小前最急的一处：(曲率半径, 位置)
    for _ in range(SHRINK_ROUNDS + 1):
        problem, expected_volume = _scan_path(
            curve, tangent_at, first, last, total, hint, profile, width, thickness, end_width, end_thickness, corner_radius, pts, scale
        )
        if problem is None:
            break
        radius, reach, at = problem
        if worst is None:
            worst = (radius, at)
        factor = scale * radius / reach * SHRINK_MARGIN
        if factor < MIN_SHRINK or _ == SHRINK_ROUNDS:
            raise ValueError(
                f"路径在 ({at.x:g}, {at.y:g}, {at.z:g}) 附近曲率半径只有 {radius:.3g} mm，小于截面在弯曲方向的半宽 "
                f"{reach:.3g} mm，扫掠会自相交（截面最多只能自动缩小 {round((1 - MIN_SHRINK) * 100)}%，这里不够）。"
                "放缓这段弯曲（拉开路径点或去掉折回的点），或缩小截面"
            )
        scale = factor
    if scale < 1.0 and worst is not None:
        NOTICES.append(
            f"扫掠的路径在 ({worst[1].x:g}, {worst[1].y:g}, {worst[1].z:g}) 附近弯得比截面急（曲率半径 {worst[0]:.3g} mm），"
            f"截面已自动等比缩小到 {scale * 100:.0f}%（宽 {width:g}→{width * scale:.3g}，厚 {thickness:g}→{thickness * scale:.3g}）。"
            "要保持原来的粗细，请放缓这段弯曲"
        )
    width, thickness, end_width, end_thickness = width * scale, thickness * scale, end_width * scale, end_thickness * scale
    corner_radius = corner_radius * scale

    def section_size(fraction: float) -> tuple[float, float]:
        return width + (end_width - width) * fraction, thickness + (end_thickness - thickness) * fraction

    if curve is not None:
        _check_no_self_overlap(curve, total, first, last, section_size, profile)

    start_tangent = tangent_at(first if curve is not None else 0.0)
    end_tangent = tangent_at(last if curve is not None else 1.0)
    sections = []
    for center, tangent, w_i, t_i in ((pts[0], start_tangent, width, thickness), (pts[-1], end_tangent, end_width, end_thickness)):
        t, b, w = _frame(tangent, hint)
        sections.append(_section(profile, w_i, t_i, corner_radius, center, t, b, w))

    try:
        shape = _build_pipe(spine, sections, hint, frenet=False)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"扫掠失败（{exc}）。检查路径是否过于曲折，截面是否比路径的弯曲半径大") from None

    if shape.isNull() or not shape.isValid() or len(shape.Solids) != 1:
        raise ValueError(
            "扫掠结果不是有效的单个实体，路径可能自交或弯得太急。放缓弯曲、去掉折回的点，或缩小截面"
        )
    if not _volume_ok(shape, expected_volume):
        # 固定副法线的扫掠在路径离开 thickness_direction 的垂直平面（走成三维曲线）后，截面不再垂直于路径，体积会偏小。
        # 圆截面没有朝向，可以换成跟随路径曲率的 Frenet 模式重做一次，结果仍要过同一道体积检查。
        retry = _retry_round_with_frenet(spine, curve, tangent_at, pts, profile, width, thickness, end_width, end_thickness, expected_volume)
        if retry is None:
            raise ValueError(
                f"扫掠体积 {shape.Volume:.1f} mm³ 与截面沿路径积分的 {expected_volume:.1f} mm³ 相差过大，"
                "结果不可信。放缓弯曲，或缩小截面"
            )
        shape = retry
    return shape


def _build_pipe(spine, sections, hint: Vector, *, frenet: bool):
    """沿 spine 放样各截面，返回实体。frenet 为真时截面朝向跟随路径曲率，否则固定副法线为 hint。"""
    pipe = Part.BRepOffsetAPI.MakePipeShell(spine)
    if frenet:
        pipe.setFrenetMode(True)
    else:
        pipe.setBiNormalMode(hint)
    for wire in sections:
        pipe.add(wire)
    pipe.build()
    pipe.makeSolid()
    return pipe.shape()


def _volume_ok(shape, expected: float) -> bool:
    return abs(shape.Volume - expected) <= VOLUME_TOLERANCE * expected


def _retry_round_with_frenet(spine, curve, tangent_at, pts, profile, width, thickness, end_width, end_thickness, expected_volume):
    """圆截面的扫掠在固定副法线下体积不对时，用 Frenet 模式重做。不适用或结果仍不合格时返回 None。

    只对宽等于厚的圆截面重试：截面有朝向（椭圆、矩形）时，Frenet 会让它随路径扭转，朝向不再由 thickness_direction 决定。
    截面用 Part.makeCircle 直接生成。固定副法线用的那种截面（单位圆经非均匀缩放得到）放进 Frenet 模式，放样出来的体积是 0（实测）。
    直线路径（curve 为 None）没有曲率，Frenet 帧没有定义，不重试。成功时在 NOTICES 里记一句，让调用方（和模型）知道放样方式换过。
    """
    round_section = profile == "ellipse" and math.isclose(width, thickness, rel_tol=1e-9) and math.isclose(end_width, end_thickness, rel_tol=1e-9)
    if not round_section or curve is None:
        return None
    try:
        circles = []
        for center, tangent, diameter in ((pts[0], tangent_at(curve.FirstParameter), width), (pts[-1], tangent_at(curve.LastParameter), end_width)):
            circles.append(Part.Wire(Part.makeCircle(diameter / 2.0, center, _unit(tangent))))
        shape = _build_pipe(spine, circles, Vector(0, 0, 1), frenet=True)
    except Exception:  # noqa: BLE001  重试失败就回到原来的报错
        return None
    if shape.isNull() or not shape.isValid() or len(shape.Solids) != 1 or not _volume_ok(shape, expected_volume):
        return None
    NOTICES.append("这根圆截面的扫掠路径不在 thickness_direction 的垂直平面内，已改用跟随路径的方式放样，体积和截面积乘路径长一致。圆截面没有朝向，外形不受影响")
    return shape
