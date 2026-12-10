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


def _explain_occ(exc: BaseException, source: str) -> str | None:
    """OCC 的底层报错很短，给模型一个能动手的提示。只覆盖已经见过的几类，其余原样返回。"""
    text = str(exc)
    if "identical points" in text:
        return "OCC 报“Line through identical points”：几何里有两点重合。常见原因：截面圆角半径等于或超过截面最小边的一半、路径里有重复或几乎重合的点、布尔运算后留下零长度的边。"
    if "no suitable edges" in text:
        return "fillet 没有选到能倒圆角的棱：select 条件选空了，或棱太短、半径太大。减小半径，或不传 select 让所有棱都倒（形状复杂时改用更简单的形状再倒）。"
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
    return {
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



# FreeCAD 标准等轴测视图的相机朝向（x, y, z, w），取自 View3DInventorViewer::viewIsometric
ISO_ORIENTATION = (0.424253, 0.17592, 0.339851, 0.820473)


def _gui_document_xml(H) -> str | None:
    """生成 GuiDocument.xml：只带一个把所有零件框进视口的等轴测相机，没有零件时返回 None。

    脚本在无界面的 freecadcmd 里导出，saveAs 写不出 GuiDocument.xml。GUI 打开没有相机的文件时视野停在默认的几毫米，
    户型这种十几米的模型会整屏空白。这里手工补一份，视图提供者（颜色、显隐）不写，让 GUI 按默认值创建。
    """
    import FreeCAD
    import Part

    shapes = [shape for shape, _ in H.PARTS.values()]
    if not shapes:
        return None
    box = Part.makeCompound(shapes).BoundBox
    # 正交相机的 height 取包围盒对角线再放大一点：任何朝向、任何窗口宽高比下整个模型都放得进去
    diagonal = max(box.DiagonalLength, 1.0)
    rotation = FreeCAD.Rotation(*ISO_ORIENTATION)
    back = rotation.multVec(FreeCAD.Vector(0, 0, 1))  # 相机沿自身 -Z 看，后方向就是 +Z 在世界里的方向
    center = box.Center
    position = center + back * diagonal
    settings = (
        "OrthographicCamera {\n"
        "  viewportMapping ADJUST_CAMERA\n"
        f"  position {position.x:.6g} {position.y:.6g} {position.z:.6g}\n"
        f"  orientation {ISO_ORIENTATION[0]:.8g} {ISO_ORIENTATION[1]:.8g} {ISO_ORIENTATION[2]:.8g}  {ISO_ORIENTATION[3]:.8g}\n"
        f"  nearDistance {-diagonal:.6g}\n"
        f"  farDistance {2 * diagonal:.6g}\n"
        "  aspectRatio 1\n"
        f"  focalDistance {diagonal:.6g}\n"
        f"  height {diagonal * 1.1:.6g}\n"
        "\n}\n"
    )
    escaped = settings.replace("\n", "&#10;")
    return (
        "<?xml version='1.0' encoding='utf-8'?>\n"
        '<Document SchemaVersion="1">\n'
        '    <ViewProviderData Count="0">\n'
        "    </ViewProviderData>\n"
        f'    <Camera settings="{escaped}"/>\n'
        "</Document>\n"
    )


def _add_gui_document(path: Path, H) -> bool:
    """往已保存的 FCStd（zip）里追加 GuiDocument.xml。返回是否写入。"""
    import zipfile

    xml = _gui_document_xml(H)
    if xml is None:
        return False
    with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as z:
        if "GuiDocument.xml" in z.namelist():
            return False
        z.writestr("GuiDocument.xml", xml)
    return True


def _export_all(H, out: Path, result: dict) -> None:
    """导出 FCStd、STEP、STL、GLB 四种格式，并各自读回核对。单个格式失败只记录，不影响其他格式和建模结果。"""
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
        # 补相机：失败只记录，不让整个 FCStd 导出算失败，文件本身仍然完整可用
        try:
            info["camera"] = _add_gui_document(path, H)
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

    guarded("FCStd", do_fcstd)
    guarded("STEP", do_step)
    guarded("STL", do_stl)
    guarded("GLB", do_glb)
    FreeCAD.closeDocument(doc.Name)
    result["exports"] = report
    result["files"] = [f for f in ("model.FCStd", "model.step", "model.stl", "model.glb") if (out / f).exists() and (out / f).stat().st_size > 0]


# 和原图对齐的视角：相机在 -Y 一侧看向 +Y，屏幕向右是 +X，向上是 +Z。原图是正视线稿，所以和 front 一致。
# 其余视角沿用线上的定义。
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
        if H.NOTICES:
            result["notices"] = list(dict.fromkeys(H.NOTICES))  # 自动调整过的地方，去重后交给模型

        progress.begin("导出四种格式")
        _export_all(H, out, result)
        progress.begin("渲染预览")
        _previews(H, out, views, result, ref_mask, bool(a.get("profile")))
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
