"""在 FreeCAD 进程里执行一份模型写的建模代码，把零件表、导出文件和预览图写到 <workdir>/<document>/。

由 ops.HANDLERS 里的 cad_run_script 调用，任务参数：code、document、views、ref_mask_png（可选，base64）、profile（可选，真则结果里带模型正视剪影的逐行轮廓 profile）。
模型代码的失败不算任务失败：返回 ok=False 的结果字典，由 Web 端把错误交还给模型。
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import math
import os
import re
import sys
import time
import traceback
from collections import Counter
from pathlib import Path

from script_guard import ScriptRejected, check_source, safe_builtins

STDOUT_LIMIT = 2000
PROGRESS_FILE = "progress.json"  # 进度记录：进程被超时终止时没有机会写 result.json，执行器靠它告诉模型卡在哪一步
SLOW_PART_TOP = 3  # 零件报告阶段记录最慢的几个零件


class _Progress:
    """记录当前阶段和各阶段已用时，每次切换阶段都落盘。落盘失败不影响建模。

    阶段依次是：运行代码、零件报告、连通性检查、导出、预览。进程在某个阶段被杀时，文件里最后一条就是它在做什么、已经做了多久。
    """

    def __init__(self, out: Path) -> None:
        self.path = out / PROGRESS_FILE
        self.started = time.time()
        self.stage = ""
        self.stage_started = self.started
        self.done: dict[str, float] = {}
        self.slow_parts: list[tuple[float, str]] = []  # 零件报告阶段耗时最长的零件 (秒, 名字)
        self.parts_total = 0
        self.parts_done = 0
        self.current_part = ""

    def begin(self, stage: str) -> None:
        now = time.time()
        if self.stage:
            self.done[self.stage] = round(now - self.stage_started, 2)
        self.stage, self.stage_started = stage, now
        self.save()

    def part_start(self, name: str) -> None:
        self.current_part = name
        self.save()

    def part_done(self, name: str, seconds: float) -> None:
        self.parts_done += 1
        self.current_part = ""
        self.slow_parts = sorted(self.slow_parts + [(round(seconds, 2), name)], reverse=True)[:SLOW_PART_TOP]

    def snapshot(self) -> dict:
        now = time.time()
        return {
            "stage": self.stage, "stage_elapsed_s": round(now - self.stage_started, 2), "total_elapsed_s": round(now - self.started, 2),
            "done": dict(self.done), "parts_total": self.parts_total, "parts_done": self.parts_done, "current_part": self.current_part,
            "slow_parts": [{"name": n, "seconds": t} for t, n in self.slow_parts],
        }

    def save(self) -> None:
        try:
            tmp = self.path.with_name(f".{PROGRESS_FILE}.tmp")
            tmp.write_text(json.dumps(self.snapshot(), ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass


def _write(out: Path, data: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / ".result.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, out / "result.json")


def _model_error(exc: BaseException, source: str) -> dict:
    """只保留和模型代码有关的信息：错误类型、消息、出错的行号和源码行。"""
    lines = source.splitlines()
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == "model.py"]
    where = None
    if frames:
        last = frames[-1]
        text = lines[last.lineno - 1].strip() if 0 < last.lineno <= len(lines) else ""
        where = {"line": last.lineno, "source": text}
    err = {"type": type(exc).__name__, "message": str(exc)[:600], "where": where}
    hint = _explain_occ(exc, source)
    if hint:
        err["hint"] = hint
    return err


def _oriented_size(shape):
    """沿惯性主轴量出的三边，从大到小。倾斜的圆柱、长方体要用它才能和建模前的尺寸对上，轴对齐包围盒会偏大。"""
    try:
        props = shape.PrincipalProperties
        axes = [props["FirstAxisOfInertia"], props["SecondAxisOfInertia"], props["ThirdAxisOfInertia"]]
        center = shape.CenterOfMass
        vertices, _ = shape.tessellate(0.1)
        if not vertices:
            return None
        spans = []
        for axis in axes:
            values = [(v - center).dot(axis) for v in vertices]
            spans.append(max(values) - min(values))
        return sorted((round(s, 3) for s in spans), reverse=True)
    except Exception:  # noqa: BLE001  取不到就不给，调用方退回轴对齐包围盒
        return None


CONTACT_MM = 0.5  # 实体最短距离不超过它算连在一起
# 连通性检查的总时间预算。超过后剩下的零件对不再算，相关零件标为"未检查"，不报悬空。
# 单次 distToShape 不能中途打断，所以实际用时可能超出一次调用的时间。
CONNECTIVITY_BUDGET_S = 60.0
VERTEX_SAMPLE = 64  # 快速判定时，每个零件最多取多少个顶点去试
INSIDE_TOL_MM = 0.01  # 快速判定里"顶点在零件表面上"的容差，远小于 CONTACT_MM，判为相接时距离一定在 CONTACT_MM 以内


def _boxes_near(ba, bb, gap: float) -> bool:
    """两个包围盒外扩 gap 后是否相交。不相交时两个零件的距离一定大于 gap。"""
    return not (ba.XMax + gap < bb.XMin or bb.XMax + gap < ba.XMin or ba.YMax + gap < bb.YMin or bb.YMax + gap < ba.YMin
                or ba.ZMax + gap < bb.ZMin or bb.ZMax + gap < ba.ZMin)


def _sample(items: list, limit: int) -> list:
    if len(items) <= limit:
        return items
    step = len(items) / limit
    return [items[int(i * step)] for i in range(limit)]


def _in_box(p, bb, tol: float) -> bool:
    return bb.XMin - tol <= p.x <= bb.XMax + tol and bb.YMin - tol <= p.y <= bb.YMax + tol and bb.ZMin - tol <= p.z <= bb.ZMax + tol


def _touch_by_vertex(a, b) -> bool:
    """快速判定相接：一个零件的某个顶点落在另一个零件里面或表面上。

    只用来提前确认相接。判不出来不代表不相接（例如两根十字交叉的杆，顶点都不在对方里面），由调用方再算精确距离。
    放在地板上的分缝条、贴在墙上的踢脚线这类零件，顶点就在对方表面上，这一步就能判出来，
    省掉 distToShape（面多的零件之间一次要几十秒）。
    """
    # 先拿面多的零件的顶点去试面少的零件：点在实体内的判定，开销随被试零件的面数增长
    few, many = sorted((a, b), key=lambda s: len(s.Faces))
    for points, container in ((many.Vertexes, few), (few.Vertexes, many)):
        for solid in container.Solids:
            bb = solid.BoundBox
            for v in _sample(points, VERTEX_SAMPLE):
                p = v.Point
                # 包围盒之外的点一定不在实体里，先用包围盒筛掉，少调 isInside
                if _in_box(p, bb, INSIDE_TOL_MM) and solid.isInside(p, INSIDE_TOL_MM, True):
                    return True
    return False


def _connectivity(H, *, budget_s: float = CONNECTIVITY_BUDGET_S, clock=time.monotonic) -> dict:
    """零件之间的连接事实：实体最短距离不超过 CONTACT_MM 算连在一起。返回连通组、悬空零件和未检查的零件。只陈述，不判断对错。

    零件多、单个零件面多时，逐对算精确距离会很慢（户型模型 124 个零件曾经要 150 到 270 秒，拖到整次运行超时）。
    这里按三步减少开销。结果与逐对精确计算相同，只有一处不同：一个零件整个嵌在多实体零件（例如 fuse 出来的整面墙）里时，
    对复合体整体算 distToShape 得到的是表面间距（曾经把嵌在墙里的窗框算成相距 45 mm），快速判定会正确地算作相接。
    1. 包围盒外扩后不相交的零件对直接跳过；
    2. 剩下的零件对按开销（两个零件面数的乘积）从小到大算，两端已经连通的跳过；
    3. 每一对先用顶点做快速判定，判不出来再算精确距离。
    超过 budget_s 后剩下的零件对不再算，其中两端不连通的零件记入 unchecked，不算悬空。
    """
    names = list(H.PARTS)
    shapes = {n: H.PARTS[n][0] for n in names}
    parent = {n: n for n in names}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    boxes = {n: shapes[n].BoundBox for n in names}
    faces = {n: max(1, len(shapes[n].Faces)) for n in names}
    pairs = sorted(
        ((faces[a] * faces[b], i, j) for i, a in enumerate(names) for j, b in enumerate(names[i + 1:], i + 1) if _boxes_near(boxes[a], boxes[b], CONTACT_MM)),
    )
    started = clock()
    remaining: list[tuple[int, int, int]] = []  # 超出预算时还没算的零件对
    for index, (_, i, j) in enumerate(pairs):
        a, b = names[i], names[j]
        if find(a) == find(b):
            continue
        if clock() - started > budget_s:
            remaining = pairs[index:]
            break
        try:
            touching = _touch_by_vertex(shapes[a], shapes[b]) or shapes[a].distToShape(shapes[b])[0] <= CONTACT_MM
        except Exception:  # noqa: BLE001  距离算不出来就当作没连上，不拿它报错
            continue
        if touching:
            parent[find(a)] = find(b)
    groups: dict[str, list[str]] = {}
    for n in names:
        groups.setdefault(find(n), []).append(n)
    ordered = sorted(groups.values(), key=lambda g: -len(g))
    # 没来得及算的零件对里，两端已经经别的零件连通的不算未检查
    unchecked = {names[k] for _, i, j in remaining if find(names[i]) != find(names[j]) for k in (i, j)}
    return {
        "groups": ordered,
        "isolated": [g[0] for g in ordered if len(g) == 1 and g[0] not in unchecked],
        "unchecked": [n for n in names if n in unchecked],
    }


OVERLAP_MIN_FRACTION = 0.10  # 重叠体积占较小零件体积的比例达到它才报：嵌进去几毫米的连接不报，一块板压在另一块板上、两个家具互相穿插会报
OVERLAP_MAX_REPORTED = 5  # 最多写几对，取占比最大的几对，其余只报个数
OVERLAP_BUDGET_S = 15.0  # 重叠检查的总时间预算。超过后剩下的零件对不再算，单次布尔运算不能中途打断，所以实际用时可能略超


def _bbox_overlap_volume(ba, bb) -> float:
    """两个包围盒的相交体积。某个方向上相交不到 CONTACT_MM（只是相贴）时为 0。它是两个零件真实重叠体积的上界。"""
    dx = min(ba.XMax, bb.XMax) - max(ba.XMin, bb.XMin)
    dy = min(ba.YMax, bb.YMax) - max(ba.YMin, bb.YMin)
    dz = min(ba.ZMax, bb.ZMax) - max(ba.ZMin, bb.ZMin)
    if dx <= CONTACT_MM or dy <= CONTACT_MM or dz <= CONTACT_MM:
        return 0.0
    return dx * dy * dz


def _overlaps(H, *, budget_s: float = OVERLAP_BUDGET_S, clock=time.monotonic) -> list[dict]:
    """不同零件之间的体积重叠：重叠体积占较小零件体积的比例达到 OVERLAP_MIN_FRACTION 的零件对，按占比从大到小。

    连通性检查只看“有没有碰到”，看不出两个零件是不是互相穿进去了（两块地板叠在一起、冰箱压进中岛）。
    只陈述事实，不判断对错：螺钉嵌进孔、水槽嵌进台面这类有意的嵌入也会被列出，由模型自己判断。
    调用方只对扁平模型（户型、底板，见 _is_flat）调它：系统提示词要求零件之间“接触或重叠，不能悬空”，立式产品里嵌入是常态，
    在耳机的三份样例上，按键嵌进机身（占 56%）、出声孔嵌进喷嘴（占 19%）全被报出来，全是误报。扁平的布局类模型里，房间、家具并排放置，
    叠在一起多半是位置写错（只有一份户型样例：5 对里 4 对是真问题，1 对是水槽嵌进台面）。
    先用包围盒的相交体积筛（它是真实重叠体积的上界，小于阈值的一定不用算），剩下的按开销（两个零件面数的乘积）从小到大做布尔交集，
    超过 budget_s 后剩下的不再算。单个零件对算不出来就跳过，不让它拖垮整次运行。
    """
    names = list(H.PARTS)
    shapes = {n: H.PARTS[n][0] for n in names}
    boxes = {n: shapes[n].BoundBox for n in names}
    volumes = {n: float(shapes[n].Volume) for n in names}
    faces = {n: max(1, len(shapes[n].Faces)) for n in names}
    candidates = []
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            smaller = min(volumes[a], volumes[b])
            if smaller > 0 and _bbox_overlap_volume(boxes[a], boxes[b]) >= OVERLAP_MIN_FRACTION * smaller:
                candidates.append((faces[a] * faces[b], a, b))
    candidates.sort()
    started = clock()
    found: list[dict] = []
    for _, a, b in candidates:
        if clock() - started > budget_s:
            break
        small = a if volumes[a] <= volumes[b] else b
        try:
            common = shapes[a].common(shapes[b])
            volume = float(common.Volume)
            if volume / volumes[small] < OVERLAP_MIN_FRACTION:
                continue
            center = common.BoundBox.Center
        except Exception:  # noqa: BLE001  交集算不出来就当作没有重叠，不拿它报错
            continue
        found.append({
            "a": a, "b": b, "smaller": small, "volume_mm3": round(volume, 3), "fraction": round(volume / volumes[small], 4),
            "center": [round(center.x, 1), round(center.y, 1), round(center.z, 1)],
        })
    found.sort(key=lambda o: (-o["fraction"], o["a"], o["b"]))
    return found


def _overlap_notices(found: list[dict]) -> list[str]:
    """把重叠写成给模型看的话：哪两个零件、重叠多大、在哪。有意嵌入的可以忽略，所以明说。"""
    if not found:
        return []
    lines = []
    for o in found[:OVERLAP_MAX_REPORTED]:
        x, y, z = (round(v) for v in o["center"])
        lines.append(f"{o['a']} 和 {o['b']}：重叠 {o['volume_mm3']:,.0f} mm³，占较小的 {o['smaller']} 的 {o['fraction'] * 100:.0f}%，重叠部分中心在 ({x}, {y}, {z})")
    if len(found) > OVERLAP_MAX_REPORTED:
        lines.append(f"另有 {len(found) - OVERLAP_MAX_REPORTED} 对占比更小，没有列出")
    return [
        "这些零件对互相穿插（体积重叠）：" + "；".join(lines) + "。"
        "螺钉嵌进孔、水槽嵌进台面这类有意的嵌入可以忽略；否则把其中一个移开，或把重叠的部分裁掉（两块地板、两件家具叠在一起通常是位置写错了）。"
    ]


def _explain_occ(exc: BaseException, source: str) -> str | None:
    """OCC 的底层报错很短，给模型一个能动手的提示。只覆盖已经见过的几类，其余原样返回。"""
    text = str(exc)
    if "identical points" in text:
        return "OCC 报“Line through identical points”：几何里有两点重合。常见原因：截面圆角半径等于或超过截面最小边的一半、路径里有重复或几乎重合的点、布尔运算后留下零长度的边。"
    if "no suitable edges" in text:
        return "fillet 没有选到能倒圆角的棱：select 条件选空了，或棱太短、半径太大。减小半径，或不传 select 让所有棱都倒（形状复杂时改用更简单的形状再倒）。"
    if "Failed to create face from wire" in text:
        return (
            "Part.Face 建不出面：给它的线框不是一个平面上的闭合轮廓。最常见的是多边形的点不在同一个平面里（比如各点的 z 不同又不共面），"
            "或线框没有首尾闭合。非平面的多边形先拆成三角形，每个三角形（3 个点加回到第一个点）单独建面再拼成体；"
            "轮廓本来就该在一个平面上时，检查每个点是不是都落在这个平面上（XZ 平面的轮廓 y 要全部相同）。"
        )
    if "Null shape" in text:
        return "上一步布尔运算或扫掠得到了空形状：fuse/cut/common 的两个形状没有交集或一个是空的。先单独把每个输入形状 part() 登记出来看是否有效。"
    if "BRep_API" in text or "NotDone" in text or "Standard_" in text:
        return f"OCC 内核异常（{text[:120]}）：多半是布尔运算的两个形状刚好共面或相切，把其中一个移开 0.01 mm 或略微放大再试；若是 fillet，减小半径。"
    return None


def _attach_environment_hint(error: dict) -> None:
    """给错误加上环境说明。说明本身出任何问题都不能盖住原来的错误。"""
    try:
        import fc_helpers as H

        hint = _environment_hint(H)
    except Exception:  # noqa: BLE001
        return
    error["hint"] = f"{error['hint']}\n{hint}" if error.get("hint") else hint


def _namespace(H) -> dict:
    """模型代码的全局名字：fc_helpers 的公开函数，加上 FreeCAD 的几个基本类。执行和"环境说明"都从这里取，两边不会脱节。"""
    import FreeCAD
    import Part
    from FreeCAD import Matrix, Placement, Rotation, Vector

    namespace = {n: getattr(H, n) for n in H.PUBLIC}
    namespace.update(FreeCAD=FreeCAD, Part=Part, Vector=Vector, Matrix=Matrix, Placement=Placement, Rotation=Rotation, math=math)
    return namespace


def _environment_hint(H) -> str:
    """告诉模型执行环境里有什么、没有什么。代码被拒绝或用到不存在的名字时附在报错里，让模型一次改对，不用靠猜。"""
    import inspect

    functions = "、".join(f"{n}{inspect.signature(getattr(H, n))}" for n in H.PUBLIC)
    others = "、".join(n for n in _namespace(H) if n not in H.PUBLIC)
    return (
        f"执行环境里直接可用的函数：{functions}。另有 {others}。"
        "除此之外的名字都不存在：不能 import 其他模块（FreeCADGui、Draft、Mesh 等都不行），"
        "没有 doc 或 ActiveDocument 之类的文档对象，也不用设置颜色和显示属性。"
        "每个零件都是一个 Part.Shape，用 part(name, shape) 登记，只有登记过的才会出现在结果里。"
    )


SOLID_GAPS_MAX_SOLIDS = 40  # 实体块数超过它就不算块间距离（一排杆这类本来就是很多块），距离计算量与块数的平方成正比
SOLID_GAPS_MAX_REPORTED = 3  # 最多报几块，取离最大一块最近的几块，最近的最可能是“本该连上却留了缝”


def _solid_gaps(shape) -> list[dict] | None:
    """一个零件由多块实体组成时，各小块到体积最大那块的最短距离。只陈述事实，不判断这样对不对。

    “块数从 1 变成 2”只说明断开了，模型还得猜是哪一块、差多少。这里补上位置：每项是
    {"volume_pct": 这块体积占零件总体积的百分比, "gap_mm": 到最大一块的最短距离, "center": [x, y, z]}。
    gap_mm 接近 0 说明几乎贴着（留了缝或只是点接触），大得多说明是真的分开了。
    块数太多（一排杆）、只有一块、体积为 0 或任何一步算不出来时返回 None，调用方不带这个字段。
    """
    try:
        solids = shape.Solids
        if len(solids) < 2 or len(solids) > SOLID_GAPS_MAX_SOLIDS:
            return None
        total = sum(s.Volume for s in solids)
        if total <= 0:
            return None
        main = max(solids, key=lambda s: s.Volume)
        rest = [s for s in solids if s is not main]
        gaps = []
        for s in rest:
            distance = main.distToShape(s)[0]
            c = s.CenterOfMass
            gaps.append({"volume_pct": round(s.Volume / total * 100, 2), "gap_mm": round(distance, 2), "center": [round(c.x, 1), round(c.y, 1), round(c.z, 1)]})
        gaps.sort(key=lambda g: g["gap_mm"])
        return gaps[:SOLID_GAPS_MAX_REPORTED]
    except Exception:  # noqa: BLE001  距离算不出来就不给，不拿它报错
        return None


def _part_report(shape, tight_bbox) -> dict:
    bb = tight_bbox(shape)
    cylinders: dict[float, list] = {}
    kinds: Counter = Counter()
    for face in shape.Faces:
        kind = type(face.Surface).__name__
        kinds[kind] += 1
        if kind == "Cylinder":
            entry = cylinders.setdefault(round(face.Surface.Radius, 3), [0, 0.0])
            entry[0] += 1
            entry[1] += face.Area
    report = {
        "valid": bool(shape.isValid()),
        "solids": len(shape.Solids),
        "volume_mm3": round(shape.Volume, 3),
        "min": [round(bb.XMin, 3), round(bb.YMin, 3), round(bb.ZMin, 3)],
        "max": [round(bb.XMax, 3), round(bb.YMax, 3), round(bb.ZMax, 3)],
        "size": [round(bb.XLength, 3), round(bb.YLength, 3), round(bb.ZLength, 3)],
        "oriented_size": _oriented_size(shape),
        "faces": dict(kinds),
        "cylinders": [{"radius": r, "faces": n, "area": round(a, 3)} for r, (n, a) in sorted(cylinders.items())],
    }
    gaps = _solid_gaps(shape)
    if gaps:
        report["solid_gaps"] = gaps
    return report



# 网页查看器的配色，和 client-src/model.js 的 PALETTE 保持一致（tests/py/test_gui_document.py 会核对）。
# 网页里每个零件各自成组，第 i 个零件取 PALETTE[i % 10]。轮廓线颜色取自 client-src/viewer.js 的 edgesFor。
PALETTE = ("#6f95c4", "#d99a5e", "#6dbb94", "#b78ccb", "#cdb85c", "#5eb7c9", "#cc7487", "#92a56b", "#7f88d1", "#c99a76")
EDGE_COLOR = "#0f1b2e"
# 网页默认等轴测视角里，非同轴细长模型从目标指向相机的方向，取自 client-src/views.js 的 UPRIGHT_TOWARD.iso
UPRIGHT_ISO_TOWARD = (1.0, -1.15, 0.62)

_GUI_DOCUMENT = """<?xml version='1.0' encoding='utf-8'?>
<Document SchemaVersion="1" HasExpansion="1">
    <Expand />
    <ViewProviderData Count="{count}">
{providers}    </ViewProviderData>
    <Camera settings="{camera}"/>
</Document>
"""

# 一个零件的视图属性：形状颜色、轮廓线颜色、可见。其余属性不写，GUI 按默认值创建。
_VIEW_PROVIDER = """        <ViewProvider name="{name}" expanded="0" treeRank="-1" Extensions="True">
            <Extensions Count="1">
                <Extension type="Gui::ViewProviderFaceTexture" name="ViewProviderFaceTexture">
                </Extension>
            </Extensions>
            <Properties Count="4" TransientCount="0">
                <Property name="LineColor" type="App::PropertyColor" status="1">
                    <PropertyColor value="{line}"/>
                </Property>
                <Property name="LineMaterial" type="App::PropertyMaterial" status="1">
                    <PropertyMaterial ambientColor="858993663" diffuseColor="{line}" specularColor="255" emissiveColor="255" shininess="1.0000000000000000" transparency="0.0000000000000000" image="" imagePath="" uuid=""/>
                </Property>
                <Property name="ShapeAppearance" type="App::PropertyMaterialList" status="1">
                    <MaterialList file="{file}" version="3"/>
                </Property>
                <Property name="Visibility" type="App::PropertyBool" status="1">
                    <Bool value="true"/>
                </Property>
            </Properties>
        </ViewProvider>
"""


def _packed(color: str) -> int:
    """'#rrggbb' 转成 FreeCAD 存颜色用的 0xRRGGBBAA。"""
    return (int(color[1:], 16) << 8) | 0xFF


def _shape_appearance(color: str) -> bytes:
    """ShapeAppearance 属性的二进制文件：一个材质，只改漫反射色，其余沿用 FreeCAD 的默认值。布局取自 FreeCAD 1.1 自己保存的文件。"""
    import struct

    return struct.pack("<I4I", 1, 0x555555FF, _packed(color), 0x888888FF, 0x000000FF) + struct.pack("<f", 0.9) + bytes(16)


def _iso_view(box):
    """网页查看器默认的等轴测视角：返回（从目标指向相机的方向，屏幕朝上的方向）。同轴细长模型和其余模型的约定不同，和 client-src/views.js 一致。"""
    import views

    if views.is_axial((box.XLength, box.YLength, box.ZLength)):
        return views.axial_toward("iso"), views.AXIAL_UP
    return UPRIGHT_ISO_TOWARD, (0.0, 0.0, 1.0)


def _camera_settings(box) -> str:
    """把所有零件框进视口的正交相机，朝向和网页默认的等轴测一致，格式是 Coin 的相机文本。

    Coin 的 orientation 写的是“轴 x y z 加角度”，不是四元数。相机沿自身 -Z 看、+Y 朝上、+X 朝右，所以旋转矩阵的三列依次是右、上、指向相机的方向。
    """
    import FreeCAD

    toward_dir, up_dir = _iso_view(box)
    toward = FreeCAD.Vector(*toward_dir)
    toward.normalize()
    right = FreeCAD.Vector(*toward_dir).multiply(-1).cross(FreeCAD.Vector(*up_dir))
    right.normalize()
    up = right.cross(FreeCAD.Vector(*toward_dir).multiply(-1))
    rotation = FreeCAD.Rotation(FreeCAD.Matrix(right.x, up.x, toward.x, 0, right.y, up.y, toward.y, 0, right.z, up.z, toward.z, 0, 0, 0, 0, 1))
    axis, angle = rotation.Axis, rotation.Angle
    # 正交相机的 height 取包围盒对角线再放大一点：任何朝向下整个模型都放得进去
    diagonal = max(box.DiagonalLength, 1.0)
    position = box.Center + toward * diagonal
    settings = (
        "OrthographicCamera {\n"
        "  viewportMapping ADJUST_CAMERA\n"
        f"  position {position.x:.6g} {position.y:.6g} {position.z:.6g}\n"
        f"  orientation {axis.x:.8g} {axis.y:.8g} {axis.z:.8g}  {angle:.8g}\n"
        f"  nearDistance {-diagonal:.6g}\n"
        f"  farDistance {2 * diagonal:.6g}\n"
        "  aspectRatio 1\n"
        f"  focalDistance {diagonal:.6g}\n"
        f"  height {diagonal * 1.1:.6g}\n"
        "\n}\n"
    )
    return settings.replace("\n", "&#10;")


def _gui_document_files(H, objs) -> dict[str, str | bytes] | None:
    """生成要追加进 FCStd 的界面文件：GuiDocument.xml（每个零件的颜色、轮廓线色、相机）和各零件的 ShapeAppearance 数据。没有零件时返回 None。

    脚本在无界面的 freecadcmd 里导出，saveAs 写不出这些。缺了以后 GUI 打开时视野停在默认的几毫米，十几米的模型整屏空白，
    零件也都是统一的灰色，和网页预览不一致。这里按网页查看器的配色和视角手工补一份，打开就是网页上看到的样子。
    objs 是和 H.PARTS 同序的文档对象，视图属性要按对象的内部名（obj.Name）写，它可能和零件名不同。
    """
    import html

    import Part

    if not objs:
        return None
    files: dict[str, str | bytes] = {}
    providers = []
    for i, obj in enumerate(objs):
        file = f"ShapeAppearance{i}"
        files[file] = _shape_appearance(PALETTE[i % len(PALETTE)])
        providers.append(_VIEW_PROVIDER.format(name=html.escape(obj.Name, quote=True), line=_packed(EDGE_COLOR), file=file))
    box = Part.makeCompound([shape for shape, _ in H.PARTS.values()]).BoundBox
    files["GuiDocument.xml"] = _GUI_DOCUMENT.format(count=len(providers), providers="".join(providers), camera=_camera_settings(box))
    return files


def _add_gui_document(path: Path, H, objs) -> bool:
    """往已保存的 FCStd（zip）里追加界面文件。返回是否写入。"""
    import zipfile

    files = _gui_document_files(H, objs)
    if files is None:
        return False
    with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as z:
        if "GuiDocument.xml" in z.namelist():
            return False
        # FreeCAD 按压缩包里的顺序读条目：GuiDocument.xml 必须排在它引用的 ShapeAppearance* 之前，
        # 否则先到的数据文件没人认领被丢掉，颜色回到默认灰（已用 GUI 版 FreeCAD 验证）
        z.writestr("GuiDocument.xml", files.pop("GuiDocument.xml"))
        for name, content in files.items():
            z.writestr(name, content)
    return True


DXF_FILE = "model.dxf"
DXF_CUT_HEIGHT = 1200.0  # 平面图的水平截面离楼面的高度（毫米）。建筑制图的惯例：窗洞、门洞都在这个高度内，过梁和吊顶在它上面
DXF_EDGE_MARGIN = 1.0  # 切高离零件顶面、底面不到这么多（毫米），当作没有穿过这个零件
DXF_NATIVE_CURVES = ("Line", "Circle", "Ellipse", "BSplineCurve")  # FreeCAD 的 DXF 写出器能写的曲线，其余的先转成样条，否则整条边被丢掉
DXF_UNITS_MM = "4"  # DXF 头部 $INSUNITS 的取值：4 是毫米


def _plan_cut_z(zmin: float, zmax: float) -> float:
    """平面图的切高。楼面取 Z=0（模型包含 Z=0 时，地板通常在它下面或刚好在它上面），否则取模型的最低处。"""
    floor = 0.0 if zmin <= 0.0 <= zmax else zmin
    return floor + DXF_CUT_HEIGHT


def _section_height(zmin: float, zmax: float, cut_z: float) -> float:
    """一个零件在哪个高度取截面。

    切高穿过这个零件时就用切高：墙在门洞、窗洞处被切开，柱子是它的截面。
    没穿过的（地板、床这类比切高矮的，吊柜这类比切高高的）取零件自己的中间高度，画出它的轮廓，平面图里才看得到它。
    带腿的桌子这类中间有镂空的零件，中间高度切出来是几个腿的截面，不是桌面轮廓：户型里的家具多是实心块，不为它们另做处理。
    """
    if zmin + DXF_EDGE_MARGIN < cut_z < zmax - DXF_EDGE_MARGIN:
        return cut_z
    return (zmin + zmax) / 2


def _dxf_entities(path: Path) -> dict:
    """读回 DXF（文本格式），返回 {"entities": {实体类型: 个数}, "layers": {实体用到的图层}, "units": $INSUNITS 的值或 None}。

    DXF 是一行组码、一行值交替排列。只认 ENTITIES 段里每个实体开头的 0 组码和 8 组码（图层）。
    """
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    pairs = [(lines[i].strip(), lines[i + 1].strip()) for i in range(0, len(lines) - 1, 2)]
    kinds: Counter = Counter()
    layers: set[str] = set()
    units = None
    in_entities = False
    for i, (code, value) in enumerate(pairs):
        if code == "0" and value == "SECTION" and i + 1 < len(pairs):
            in_entities = pairs[i + 1] == ("2", "ENTITIES")
        elif code == "0" and value == "ENDSEC":
            in_entities = False
        elif code == "9" and value == "$INSUNITS" and i + 1 < len(pairs):
            units = pairs[i + 1][1]
        elif in_entities and code == "0":
            kinds[value] += 1
        elif in_entities and code == "8":
            layers.add(value)
    return {"entities": dict(kinds), "layers": layers, "units": units}


def _export_all(H, out: Path, result: dict) -> None:
    """导出 FCStd、STEP、STL、GLB 四种格式（扁平的建筑模型再加一份平面 DXF），并各自读回核对。单个格式失败只记录，不影响其他格式和建模结果。"""
    import FreeCAD
    import Part
    import MeshPart
    import ops
    import glb

    out.mkdir(parents=True, exist_ok=True)
    report: dict[str, dict] = {}

    def guarded(fmt: str, fn) -> None:
        try:
            report[fmt] = fn()
        except Exception as exc:  # noqa: BLE001
            report[fmt] = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    doc = FreeCAD.newDocument("Model")
    objs = []
    for name, (shape, _) in H.PARTS.items():
        obj = doc.addObject("Part::Feature", name)
        obj.Shape = shape
        objs.append(obj)
    doc.recompute()

    def do_fcstd():
        # 不用 openDocument 读回：它会在用户缓存目录建文件，沙箱里写不了，进程会直接崩溃。FCStd 是 zip，查结构就够。
        import zipfile

        path = out / "model.FCStd"
        doc.saveAs(str(path))
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            xml = z.read("Document.xml").decode("utf-8", "replace") if "Document.xml" in names else ""
        found = sum(1 for n in H.PARTS if f'name="{n}"' in xml)
        info = {"ok": found == len(H.PARTS), "bytes": 0, "objects": found}
        # 补颜色和相机：失败只记录，不让整个 FCStd 导出算失败，文件本身仍然完整可用。camera 字段沿用上一版的名字
        try:
            info["camera"] = _add_gui_document(path, H, objs)
        except Exception as exc:  # noqa: BLE001
            info["camera"] = False
            info["camera_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        info["bytes"] = path.stat().st_size
        return info

    def do_step():
        path = out / "model.step"
        Part.export(objs, str(path))
        back = Part.read(str(path))
        expected = sum(len(shape.Solids) for shape, _ in H.PARTS.values())  # 一个零件可由几块组成，按实体总数核对
        return {"ok": len(back.Solids) == expected and back.isValid(), "bytes": path.stat().st_size, "solids": len(back.Solids), "expected_solids": expected}

    def do_stl():
        import Mesh
        path = out / "model.stl"
        parts = []
        for name, (shape, _) in H.PARTS.items():
            m = MeshPart.meshFromShape(Shape=shape, LinearDeflection=ops.MESH_LINEAR_DEFLECTION, AngularDeflection=ops.MESH_ANGULAR_DEFLECTION)
            parts.append(m)
        merged = Mesh.Mesh()
        for m in parts:
            merged.addMesh(m)
        merged.write(str(path))
        back = Mesh.Mesh(str(path))
        return {"ok": back.CountFacets > 0, "bytes": path.stat().st_size, "facets": back.CountFacets, "closed": bool(back.isSolid())}

    def do_glb():
        path = out / "model.glb"
        payload, expected = [], []
        for name, (shape, _) in H.PARTS.items():
            m = MeshPart.meshFromShape(Shape=shape, LinearDeflection=ops.MESH_LINEAR_DEFLECTION, AngularDeflection=ops.MESH_ANGULAR_DEFLECTION)
            points, facets = m.Topology
            payload.append({"name": name, "vertices": [(p.x, p.y, p.z) for p in points], "faces": [tuple(f) for f in facets]})
            expected.append((name, len(facets), shape.Volume))
        glb.write_glb(path, payload, root_name="model")
        back = glb.read_glb(path)["parts"]
        ok = [p["name"] for p in back] == [e[0] for e in expected] and all(len(p["faces"]) == e[1] for p, e in zip(back, expected))
        bad = [e[0] for p, e in zip(back, expected) if e[2] > 0 and not 0.5 <= glb.signed_volume(p["vertices"], p["faces"]) / e[2] <= 1.5]
        return {"ok": ok and not bad, "bytes": path.stat().st_size, "parts": len(back), "bad_volume_parts": bad}

    def do_dxf():
        # 平面图：每个零件在切高处的截面，压平到 z=0，一个零件一个图层（图层名就是零件名）。
        # 不用顶视投影：投影会被过梁挡住门洞，截面才是建筑平面图里“墙在 1200 处被切开”的样子。
        import Import

        zmin, zmax = result["overall"]["min"][2], result["overall"]["max"][2]
        cut_z = _plan_cut_z(zmin, zmax)
        plan = FreeCAD.newDocument("Plan")
        try:
            plan_objs, edge_count, skipped_edges, no_section = [], 0, 0, []
            for name, (shape, _) in H.PARTS.items():
                box = shape.BoundBox
                z = _section_height(box.ZMin, box.ZMax, cut_z)
                down = FreeCAD.Vector(0, 0, -z)
                edges = []
                for wire in shape.slice(FreeCAD.Vector(0, 0, 1), z):
                    for edge in wire.Edges:
                        if type(edge.Curve).__name__ in DXF_NATIVE_CURVES:
                            edges.append(edge.translated(down))
                            continue
                        try:
                            edges.extend(e.translated(down) for e in edge.toNurbs().Edges)
                        except Exception:  # noqa: BLE001
                            skipped_edges += 1
                if not edges:
                    no_section.append(name)
                    continue
                obj = plan.addObject("Part::Feature", name)
                obj.Shape = Part.makeCompound(edges)
                plan_objs.append(obj)
                edge_count += len(edges)
            if not plan_objs:
                raise ValueError("所有零件在平面图高度都没有截面")
            plan.recompute()
            path = out / DXF_FILE
            Import.writeDXFObject(plan_objs, str(path))
            back = _dxf_entities(path)
            entities = sum(back["entities"].values())
            ok = entities == edge_count and back["layers"] == {o.Name for o in plan_objs} and back["units"] == DXF_UNITS_MM
            info = {"ok": ok, "bytes": path.stat().st_size, "entities": entities, "layers": len(back["layers"]), "cut_z": round(cut_z, 3)}
            if no_section:
                info["no_section"] = no_section
            if skipped_edges:
                info["skipped_edges"] = skipped_edges
            if not ok:
                info["expected_entities"] = edge_count
                info["units"] = back["units"]
            return info
        finally:
            FreeCAD.closeDocument(plan.Name)

    guarded("FCStd", do_fcstd)
    guarded("STEP", do_step)
    guarded("STL", do_stl)
    guarded("GLB", do_glb)
    if _is_flat(result["overall"]["size"]):  # 只有扁平的建筑类模型才有平面图可画：立式产品在固定高度切一刀没有意义
        guarded("DXF", do_dxf)
    FreeCAD.closeDocument(doc.Name)
    result["exports"] = report
    result["files"] = [f for f in ("model.FCStd", "model.step", "model.stl", "model.glb", DXF_FILE) if (out / f).exists() and (out / f).stat().st_size > 0]


FLAT_RATIO = 0.25  # Z 向尺寸不超过 X、Y 向较大者的这么多倍，算扁平模型（户型、底板、垫片）
# 建筑尺度：X、Y 两个方向都不小于 3 米（单位毫米）且高度不超过较短的一边。带 2800 高墙的户型 Z 向占比一般大于 0.25
# （11000 × 9900 × 2820 是 0.256，6000 × 4050 × 2820 是 0.47），和耳机（0.39 到 1.25）按占比分不开，所以另加这一条。
# 车（4500 × 1800）、家具（不到 3 米）两个方向不会同时达到 3 米，不受影响。
BUILDING_MIN_SIDE = 3000.0


def _is_flat(size) -> bool:
    """size 是整体包围盒的 (X 向, Y 向, Z 向) 尺寸。"""
    x, y, z = size
    if z <= 0:
        return False
    return z <= FLAT_RATIO * max(x, y) or (min(x, y) >= BUILDING_MIN_SIDE and z <= min(x, y))


def _preview_views(views, size) -> list:
    """扁平的模型正视图只是一条细带，看不出布局，自动多出一张俯视图 top（放在最前）。已经要了 top 的不重复。

    调用方（web 或节点工具）据此判断：结果里有 top 预览，就是扁平模型，给模型看 top 和 iso，不看 front。
    top 只在扁平时才加：又细又高的薄板（围栏、玻璃）从上面看是一条线，渲染会因为覆盖率太低报“空白图”，不能对所有模型都出。
    """
    if "top" in views or not _is_flat(size):
        return list(views)
    return ["top", *views]


# 和原图对齐的视角：相机在 -Y 一侧看向 +Y，屏幕向右是 +X，向上是 +Z。原图是正视线稿，所以和 front 一致。
# top 是从上往下看：屏幕向右是 +X，向上是 +Y，原图是俯视的平面图（户型图）时和原图的上下左右一致。其余视角沿用线上的定义。
def _previews(H, out: Path, views, result: dict, ref_mask: Path | None = None, want_profile: bool = False) -> None:
    import Part
    import ops

    try:
        import matplotlib

        matplotlib.use("Agg")
        compound = Part.makeCompound([s for s, _ in H.PARTS.values()])
        vertices, facets = ops._preview_mesh(compound)
        triangles = vertices[facets]
        out.mkdir(parents=True, exist_ok=True)
        if want_profile:
            # 模型正视剪影的逐行轮廓，交给 web 侧和原图的轮廓比较。放在出图之前：出图失败不该让它丢掉。
            # 单独 try：量不出来只是少一份反馈，不算预览失败
            try:
                import image_measure

                result["profile"] = image_measure.profile_of(_model_mask(triangles))
            except Exception as exc:  # noqa: BLE001
                result["profile_error"] = f"{type(exc).__name__}: {exc}"
        for view in views:
            ops._render_view(triangles, ops._shade(triangles, view, False), view, out / f"preview_{view}.png", False)
        result["silhouette"] = _silhouette_match(triangles, out, ref_mask)
    except Exception as exc:  # noqa: BLE001
        result["preview_error"] = f"{type(exc).__name__}: {exc}"


CANVAS_W, CANVAS_H = 600, 400


def _fit(mask):
    """把二值图裁到内容范围，再等比缩放放进 CANVAS_W×CANVAS_H（留 5% 边距，居中）。比的是形状和比例，不是绝对大小。"""
    import numpy as np
    from PIL import Image

    ys, xs = np.where(mask)
    sub = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    h, w = sub.shape
    scale = min(CANVAS_W * 0.95 / w, CANVAS_H * 0.95 / h)
    img = Image.fromarray((sub * 255).astype(np.uint8)).resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.BILINEAR)
    canvas = Image.new("L", (CANVAS_W, CANVAS_H), 0)
    canvas.paste(img, ((CANVAS_W - img.width) // 2, (CANVAS_H - img.height) // 2))
    return np.array(canvas) > 127


def _model_mask(triangles):
    """正视剪影：相机在 -Y，屏幕向右是 +X，向上是 +Z（和 front 预览一致）。先画到高分辨率再裁剪缩放。"""
    import numpy as np
    from PIL import Image, ImageDraw

    pts = triangles[:, :, [0, 2]]
    low, high = pts.reshape(-1, 2).min(axis=0), pts.reshape(-1, 2).max(axis=0)
    span = np.maximum(high - low, 1e-6)
    scale = 1500.0 / span.max()
    w, h = int(span[0] * scale) + 2, int(span[1] * scale) + 2
    img = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(img)
    for tri in pts:
        draw.polygon([((p[0] - low[0]) * scale, h - 1 - (p[1] - low[1]) * scale) for p in tri], fill=255)
    return np.array(img) > 0


def _silhouette_match(triangles, out: Path, ref_mask: Path | None) -> dict:
    """模型正视剪影与原图剪影的整图比对：IoU，并输出叠图 overlay.png。仅供评估诊断，不返回给模型。

    原图是线稿，剪影取“线条加被线条围住的区域”，两边都按各自内容范围等比缩放进同一画布，所以比的是形状和比例。
    叠图：蓝只有原图有，红只有模型有，紫是重合。没有原图剪影时跳过。
    """
    import numpy as np
    from PIL import Image

    if ref_mask is None or not ref_mask.exists():
        return {"skipped": "没有原图轮廓"}
    ref = _fit(np.array(Image.open(ref_mask)) > 127)
    model = _fit(_model_mask(triangles))
    inter, union = np.logical_and(ref, model).sum(), np.logical_or(ref, model).sum()
    rgb = np.full((CANVAS_H, CANVAS_W, 3), 255, np.uint8)
    rgb[ref & ~model] = (60, 110, 230)
    rgb[model & ~ref] = (235, 80, 70)
    rgb[ref & model] = (170, 120, 200)
    Image.fromarray(rgb).save(out / "overlay.png")
    return {"iou": round(float(inter / union), 3)}


DOCUMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
MAX_CODE_BYTES = 200_000
MAX_REF_MASK_BYTES = 2_000_000


def run_script(workdir: Path, a: dict) -> dict:
    """cad_run_script 的入口。返回结果字典；ok 为 False 时 error 里是给模型看的信息。"""
    document = a.get("document", "")
    if not DOCUMENT_RE.match(document):
        raise ValueError(f"文档目录名 {document!r} 不合法")
    out = (Path(workdir) / document).resolve()
    if Path(workdir).resolve() not in out.parents:
        raise ValueError("文档目录越界")
    source = a.get("code")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("code 不能为空")
    if len(source.encode("utf-8")) > MAX_CODE_BYTES:
        raise ValueError("code 太长")
    views = [v for v in (a.get("views") or ["front", "iso"]) if v in ("iso", "front", "side", "top")]
    ref_mask: Path | None = None
    if a.get("ref_mask_png"):
        raw = base64.b64decode(a["ref_mask_png"], validate=True)
        if len(raw) > MAX_REF_MASK_BYTES:
            raise ValueError("ref_mask_png 太大")
        out.mkdir(parents=True, exist_ok=True)
        ref_mask = out / "ref_mask.png"
        ref_mask.write_bytes(raw)

    result: dict = {"ok": False, "error": None, "stdout": "", "parts": {}, "overall": None, "files": [], "preview_error": None}
    started = time.time()
    buf = io.StringIO()
    out.mkdir(parents=True, exist_ok=True)
    (out / PROGRESS_FILE).unlink(missing_ok=True)  # 同一个目录被重用时，不读到上一次的进度
    progress = _Progress(out)
    try:
        check_source(source)
        import fc_helpers as H

        H.PARTS.clear()
        H.NOTICES.clear()
        namespace = _namespace(H)
        namespace.update(__name__="model_code", __builtins__=safe_builtins())
        progress.begin("运行代码")
        with contextlib.redirect_stdout(buf):
            exec(compile(source, "model.py", "exec"), namespace)  # noqa: S102  已过 AST 检查，环境受限，见 script_guard
        result["stdout"] = buf.getvalue()[-STDOUT_LIMIT:]
        if not H.PARTS:
            raise ValueError("代码运行成功，但没有调用 part(name, shape) 登记任何零件")

        import ops  # 线上同一份包围盒与预览实现

        progress.begin("零件报告")
        progress.parts_total = len(H.PARTS)
        for name, (shape, note) in H.PARTS.items():
            progress.part_start(name)  # 先落盘再算：进程卡在这个零件里时，进度里能看到是哪一个
            part_started = time.time()
            report = _part_report(shape, ops.tight_bbox)
            progress.part_done(name, time.time() - part_started)
            if note:
                report["note"] = note
            result["parts"][name] = report
        mins = [min(p["min"][i] for p in result["parts"].values()) for i in range(3)]
        maxs = [max(p["max"][i] for p in result["parts"].values()) for i in range(3)]
        result["overall"] = {"min": mins, "max": maxs, "size": [round(maxs[i] - mins[i], 3) for i in range(3)]}
        bad = [n for n, p in result["parts"].items() if not p["valid"] or p["solids"] < 1 or p["volume_mm3"] <= 0]
        if bad:
            raise ValueError(f"这些零件几何无效或体积为 0：{'、'.join(bad)}")
        result["ok"] = True
        progress.begin("连通性检查")
        result["connectivity"] = _connectivity(H)
        overlap_notices: list[str] = []
        if _is_flat(result["overall"]["size"]):  # 只查扁平模型，原因见 _overlaps
            try:
                overlap_notices = _overlap_notices(_overlaps(H))  # 和连通性检查同一个阶段：它只是多给模型一条事实，失败了不能让这次运行失败
            except Exception:  # noqa: BLE001
                overlap_notices = []
        notices = list(H.NOTICES) + overlap_notices
        if notices:
            result["notices"] = list(dict.fromkeys(notices))  # 自动调整过的地方和零件穿插，去重后交给模型

        progress.begin("导出四种格式")
        _export_all(H, out, result)
        progress.begin("渲染预览")
        _previews(H, out, _preview_views(views, result["overall"]["size"]), result, ref_mask, bool(a.get("profile")))
        progress.begin("完成")
    except ScriptRejected as exc:
        result["error"] = {"type": "ScriptRejected", "message": str(exc), "where": {"line": exc.line, "source": (source.splitlines()[exc.line - 1].strip() if exc.line and exc.line <= len(source.splitlines()) else "")} if exc.line else None}
        if exc.explain_environment:
            _attach_environment_hint(result["error"])
    except BaseException as exc:  # noqa: BLE001  包括 SystemExit，任何失败都要变成结构化结果
        result["stdout"] = buf.getvalue()[-STDOUT_LIMIT:]
        result["error"] = _model_error(exc, source)
        if result["error"]["where"] is None:
            result["error"]["trace_tail"] = traceback.format_exc()[-800:]
        if isinstance(exc, NameError):
            _attach_environment_hint(result["error"])  # 多半是用了环境里没有的名字（doc、App 等）
    result["elapsed_s"] = round(time.time() - started, 2)
    result["document"] = document
    _write(out, result)
    return result
