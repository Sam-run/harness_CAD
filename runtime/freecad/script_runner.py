"""在 FreeCAD 进程里执行一份模型写的建模代码，把零件表、导出文件和预览图写到 <workdir>/<document>/。

由 ops.HANDLERS 里的 cad_run_script 调用，任务参数：code、document、views、ref_mask_png（可选，base64）。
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


def _connectivity(H) -> dict:
    """零件之间的连接事实：实体最短距离不超过 0.5 mm 算连在一起。返回连通组和悬空零件。只陈述，不判断对错。"""
    names = list(H.PARTS)
    parent = {n: n for n in names}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    boxes = {n: H.PARTS[n][0].BoundBox for n in names}
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            ba, bb = boxes[a], boxes[b]
            # 包围盒外扩 0.5 仍不相交，距离一定大于 0.5，省掉昂贵的精确距离
            if (ba.XMax + 0.5 < bb.XMin or bb.XMax + 0.5 < ba.XMin or ba.YMax + 0.5 < bb.YMin or bb.YMax + 0.5 < ba.YMin
                    or ba.ZMax + 0.5 < bb.ZMin or bb.ZMax + 0.5 < ba.ZMin):
                continue
            try:
                gap = H.PARTS[a][0].distToShape(H.PARTS[b][0])[0]
            except Exception:  # noqa: BLE001  距离算不出来就当作没连上，不拿它报错
                continue
            if gap <= 0.5:
                parent[find(a)] = find(b)
    groups: dict[str, list[str]] = {}
    for n in names:
        groups.setdefault(find(n), []).append(n)
    ordered = sorted(groups.values(), key=lambda g: -len(g))
    return {"groups": ordered, "isolated": [g[0] for g in ordered if len(g) == 1]}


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
        return {"ok": found == len(H.PARTS), "bytes": path.stat().st_size, "objects": found}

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
def _previews(H, out: Path, views, result: dict, ref_mask: Path | None = None) -> None:
    import Part
    import ops

    try:
        import matplotlib

        matplotlib.use("Agg")
        compound = Part.makeCompound([s for s, _ in H.PARTS.values()])
        vertices, facets = ops._preview_mesh(compound)
        triangles = vertices[facets]
        out.mkdir(parents=True, exist_ok=True)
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
        import FreeCAD
        import Part
        import fc_helpers as H
        from FreeCAD import Matrix, Placement, Rotation, Vector

        H.PARTS.clear()
        H.NOTICES.clear()
        namespace = {n: getattr(H, n) for n in H.PUBLIC}
        namespace.update(
            FreeCAD=FreeCAD, Part=Part, Vector=Vector, Matrix=Matrix, Placement=Placement, Rotation=Rotation, math=math,
            __name__="model_code", __builtins__=safe_builtins(),
        )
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
        _previews(H, out, views, result, ref_mask)
        progress.begin("完成")
    except ScriptRejected as exc:
        result["error"] = {"type": "ScriptRejected", "message": str(exc), "where": {"line": exc.line, "source": (source.splitlines()[exc.line - 1].strip() if exc.line and exc.line <= len(source.splitlines()) else "")} if exc.line else None}
    except BaseException as exc:  # noqa: BLE001  包括 SystemExit，任何失败都要变成结构化结果
        result["stdout"] = buf.getvalue()[-STDOUT_LIMIT:]
        result["error"] = _model_error(exc, source)
        if result["error"]["where"] is None:
            result["error"]["trace_tail"] = traceback.format_exc()[-800:]
    result["elapsed_s"] = round(time.time() - started, 2)
    result["document"] = document
    _write(out, result)
    return result
