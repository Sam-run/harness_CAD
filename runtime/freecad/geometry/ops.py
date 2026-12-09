"""CAD 操作的实现：每个函数对应一个 MCP 工具，在 FreeCAD 自带 Python 里运行。

约定：
- 文档保存在 <workdir>/<document>.FCStd，每个操作都是"打开 -> 修改 -> 重算 -> 保存"，状态全在文件里。
- 参数全部来自 Pydantic 校验过的 JSON，这里不执行任何传入的代码。
- 任何失败都抛 CadError，消息直接给用户看；成功返回可 JSON 序列化的字典。
- 单位 mm，角度度，Z 为旋转轴。
"""

from __future__ import annotations

import math
import os
import re
import struct
import sys
import tempfile
from collections import Counter
from itertools import pairwise
from pathlib import Path
from typing import Any

import FreeCAD
import Part
from FreeCAD import Placement, Rotation, Vector

sys.path.insert(0, str(Path(__file__).parent))
from blade import make_blade_shape  # noqa: E402
import glb  # noqa: E402
from sweep import make_sweep_shape
from views import axial_basis, is_axial  # noqa: E402

PARAMS_SHEET = "Params"
FINAL_PROPERTY = "AiCadFinal"  # 记录"最终组件"的文档属性，导出和校验默认用它
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


class CadError(Exception):
    """可以直接展示给用户的错误。"""


# ---------------------------------------------------------------- 文档读写

def doc_path(workdir: Path, document: str) -> Path:
    if not NAME_RE.match(document):
        raise CadError(f"文档名 {document!r} 不合法")
    path = (workdir / f"{document}.FCStd").resolve()
    if workdir.resolve() not in path.parents:
        raise CadError("文档路径越界")
    return path


def open_doc(workdir: Path, document: str):
    path = doc_path(workdir, document)
    if not path.exists():
        raise CadError(f"文档 {document} 不存在，请先创建")
    return FreeCAD.openDocument(str(path))


def save_doc(doc, workdir: Path, document: str) -> Path:
    path = doc_path(workdir, document)
    doc.saveAs(str(path))
    FreeCAD.closeDocument(doc.Name)
    return path


def recompute_checked(doc) -> None:
    """重算并检查对象状态，任何对象出错都算失败，避免"提交成功被当成建模成功"。"""
    doc.recompute()
    bad = [f"{o.Label}: {', '.join(s for s in o.State if s != 'Touched')}" for o in doc.Objects
           if any(s in ("Invalid",) or s.startswith("Error") for s in o.State)]
    if bad:
        raise CadError("重新计算失败：" + "；".join(bad))


def get_obj(doc, name: str):
    """先按内部名找，找不到再按标签找。Draft 阵列这类对象的内部名由 FreeCAD 决定，标签才是我们起的名字。"""
    obj = doc.getObject(name)
    if obj is None:
        matches = doc.getObjectsByLabel(name)
        obj = matches[0] if matches else None
    if obj is None:
        raise CadError(f"组件 {name} 不存在")
    return obj


def ensure_new_name(doc, name: str) -> None:
    if doc.getObject(name) is not None or doc.getObjectsByLabel(name):
        raise CadError(f"组件 {name} 已存在")


# 包围盒需要收紧的曲面类型：OpenCascade 对 B 样条类曲面给的 BoundBox 是保守的，比真实范围大几个百分点。
# 扫掠体的侧面就是这类曲面，不收紧的话 Y 向厚度 5 mm 的耳挂会被报成 5.14 mm，包含检查和尺寸对账都会差一点。
# 圆柱、长方体、球、圆锥、圆环的包围盒本来就是精确的，不动它们，现有行为和耗时都不变。
LOOSE_BBOX_SURFACES = ("BSplineSurface", "BezierSurface", "SurfaceOfExtrusion", "SurfaceOfRevolution", "OffsetSurface")
# 剖分精度（mm）：包围盒因此高估的量不会超过它，远小于校验的容差。
# 精度随形状大小走：取包围盒对角线的万分之一，夹在下限和上限之间。固定 0.01 对毫米级的小零件合适，
# 但对 300 到 400 mm 的椭球要剖出几十万个三角形，单个零件 20 到 50 秒（户型模型里的洗手盆和坐便器曾因此超时）。
# 实测（椭球半轴 250/300/90，对角线 1294 mm）：精度 0.1 的耗时 0.8 秒、误差 0.004 mm；0.01 要 20 秒以上。
TIGHT_BBOX_DEFLECTION_MIN = 0.01
TIGHT_BBOX_DEFLECTION_MAX = 0.2
TIGHT_BBOX_DEFLECTION_RATIO = 1e-4


def tight_bbox_deflection(diagonal: float) -> float:
    """按包围盒对角线（mm）给出收紧包围盒用的剖分精度。"""
    return min(TIGHT_BBOX_DEFLECTION_MAX, max(TIGHT_BBOX_DEFLECTION_MIN, diagonal * TIGHT_BBOX_DEFLECTION_RATIO))


def tight_bbox(shape):
    """形状的包围盒。含 B 样条类曲面时按网格顶点收紧，其余直接用 BoundBox。

    顶点都在曲面上，所以收紧后的范围只会比真实范围略小（不超过剖分精度），不会把合格的部件报成越界。
    """
    bb = shape.BoundBox
    if not any(type(face.Surface).__name__ in LOOSE_BBOX_SURFACES for face in shape.Faces):
        return bb
    vertices, _ = shape.tessellate(tight_bbox_deflection(bb.DiagonalLength))
    if not vertices:
        return bb
    tight = FreeCAD.BoundBox()
    for v in vertices:
        tight.add(v)
    # 不会比 BoundBox 更大：收紧只能往里收
    return FreeCAD.BoundBox(max(bb.XMin, tight.XMin), max(bb.YMin, tight.YMin), max(bb.ZMin, tight.ZMin),
                            min(bb.XMax, tight.XMax), min(bb.YMax, tight.YMax), min(bb.ZMax, tight.ZMax))


def shape_summary(shape) -> dict[str, Any]:
    bb = tight_bbox(shape)
    return {
        "valid": bool(shape.isValid()),
        "solids": len(shape.Solids),
        "volume_mm3": round(shape.Volume, 3),
        "bbox_mm": {"x": round(bb.XLength, 3), "y": round(bb.YLength, 3), "z": round(bb.ZLength, 3)},
    }


def final_component(doc, requested: str | None = None):
    if requested:
        return get_obj(doc, requested)
    name = getattr(doc, FINAL_PROPERTY, None) if FINAL_PROPERTY in doc.PropertiesList else None
    if name:
        return get_obj(doc, name)
    shapes = [o for o in doc.Objects if hasattr(o, "Shape") and o.TypeId != "Spreadsheet::Sheet"]
    if not shapes:
        raise CadError("文档里还没有任何几何组件")
    return shapes[-1]


def set_final(doc, obj) -> None:
    if FINAL_PROPERTY not in doc.PropertiesList:
        doc.addProperty("App::PropertyString", FINAL_PROPERTY, "AiCad", "最终组件")
    setattr(doc, FINAL_PROPERTY, obj.Label)


# ---------------------------------------------------------------- 工具实现

def create_document(workdir: Path, a: dict) -> dict:
    path = doc_path(workdir, a["document"])
    if path.exists() and not a.get("overwrite"):
        raise CadError(f"文件 {path.name} 已存在。覆盖需要用户确认，确认后带 overwrite=true 重新调用")
    doc = FreeCAD.newDocument(a["document"])
    sheet = doc.addObject("Spreadsheet::Sheet", PARAMS_SHEET)
    for row, (key, value) in enumerate((a.get("parameters") or {}).items(), start=1):
        sheet.set(f"A{row}", key)
        sheet.set(f"B{row}", repr(float(value)))
        sheet.setAlias(f"B{row}", key)
    recompute_checked(doc)
    save_doc(doc, workdir, a["document"])
    return {"document": a["document"], "path": str(path), "parameters": a.get("parameters") or {}}


def _bind(obj, prop: str, alias: str, params: dict) -> None:
    """属性绑定到 Params 表格的同名参数，改参数后可重算。"""
    if alias in params:
        obj.setExpression(prop, f"{PARAMS_SHEET}.{alias}")


def _tube_shape(outer: float, inner: float, height: float, open_angle_deg: float | None):
    """管体。open_angle_deg 不为空时沿轴向开一个扇形窗口，窗口中心朝 -Y（正视和等轴测都正对它），露出里面的部件。"""
    if not open_angle_deg:
        from BasicShapes.Shapes import makeTube
        return makeTube(outer, inner, height)
    wall = 360.0 - open_angle_deg
    axis, origin = Vector(0, 0, 1), Vector(0, 0, 0)
    sector = Part.makeCylinder(outer, height, origin, axis, wall).cut(Part.makeCylinder(inner, height, origin, axis, wall))
    # 扇形从 +X 起逆时针 wall 度。窗口居中在 270°（-Y），管壁从 270° + 窗口半角 开始
    sector.rotate(origin, axis, 270.0 + open_angle_deg / 2.0)
    return sector


def world_rotation(spec: dict | None) -> Rotation:
    """{x, y, z} 度 -> 先绕固定的世界 X 轴、再绕 Y、最后绕 Z 的旋转。没写的轴为 0。

    FreeCAD 的 Rotation(yaw, pitch, roll) 里 yaw 绕 Z、pitch 绕 Y、roll 绕 X，并且正是这个“先 X 再 Y 后 Z”的外旋顺序，
    所以直接按 (z, y, x) 传入。契约里的文字说明和 tests/py/test_rotation.py 都依赖这一点。
    """
    spec = spec or {}
    return Rotation(spec.get("z", 0.0), spec.get("y", 0.0), spec.get("x", 0.0))


def create_primitive(workdir: Path, a: dict) -> dict:
    doc = open_doc(workdir, a["document"])
    ensure_new_name(doc, a["component_name"])
    p = a["parameters"]
    kind = a["primitive_type"]
    if kind == "tube":
        # FreeCAD 没有 Part::Tube 文档对象类型，BasicShapes 里的 makeTube 只返回 Shape，
        # 所以用 Part::Feature 承载。这样创建出来的管体不能事后改尺寸，需要改就重新创建。
        obj = doc.addObject("Part::Feature", a["component_name"])
        obj.Shape = _tube_shape(p["outer_radius"], p["inner_radius"], p["height"], p.get("open_angle_deg"))
    else:
        type_id = {"cylinder": "Part::Cylinder", "box": "Part::Box", "sphere": "Part::Sphere", "cone": "Part::Cone"}[kind]
        obj = doc.addObject(type_id, a["component_name"])
    if kind == "cylinder":
        obj.Radius, obj.Height = p["radius"], p["height"]
    elif kind == "box":
        obj.Length, obj.Width, obj.Height = p["length"], p["width"], p["height"]
    elif kind == "sphere":
        obj.Radius = p["radius"]
    elif kind == "cone":
        obj.Radius1, obj.Radius2, obj.Height = p["radius1"], p["radius2"], p["height"]
    pos = a.get("position") or {}
    obj.Placement = Placement(Vector(pos.get("x", 0), pos.get("y", 0), pos.get("z", 0)), world_rotation(a.get("rotation")))
    recompute_checked(doc)
    summary = shape_summary(obj.Shape)
    if not summary["valid"] or summary["solids"] != 1:
        raise CadError(f"{a['component_name']} 几何无效：{summary}")
    set_final(doc, obj)
    save_doc(doc, workdir, a["document"])
    return {"component": a["component_name"], "type": kind, **summary}


def create_sweep(workdir: Path, a: dict) -> dict:
    """沿路径扫掠出一个实体，用 Part::Feature 承载（和管体一样，建出来之后不能改尺寸，要改就重新创建）。"""
    doc = open_doc(workdir, a["document"])
    ensure_new_name(doc, a["component_name"])
    direction = a.get("thickness_direction") or {"x": 0.0, "y": 1.0, "z": 0.0}
    try:
        shape = make_sweep_shape(
            [(p["x"], p["y"], p["z"]) for p in a["path"]],
            a.get("profile", "ellipse"),
            a["width"],
            a["thickness"],
            a.get("end_width", a["width"]),
            a.get("end_thickness", a["thickness"]),
            a.get("corner_radius", 0.0),
            (direction.get("x", 0.0), direction.get("y", 0.0), direction.get("z", 0.0)),
        )
    except ValueError as exc:
        FreeCAD.closeDocument(doc.Name)
        raise CadError(f"{a['component_name']} 扫掠失败：{exc}") from None
    obj = doc.addObject("Part::Feature", a["component_name"])
    obj.Shape = shape
    recompute_checked(doc)
    summary = shape_summary(obj.Shape)
    if not summary["valid"] or summary["solids"] != 1 or summary["volume_mm3"] <= 0:
        raise CadError(f"{a['component_name']} 几何无效：{summary}")
    set_final(doc, obj)
    save_doc(doc, workdir, a["document"])
    return {"component": a["component_name"], "type": "sweep", "path_length_mm": round(_path_length(a["path"]), 3), **summary}


def _path_length(path: list[dict]) -> float:
    """路径折线长度，只用来在返回值里给个量级，不是样条的精确弧长。"""
    return sum(math.dist((p["x"], p["y"], p["z"]), (q["x"], q["y"], q["z"])) for p, q in pairwise(path))


def rotate_component(workdir: Path, a: dict) -> dict:
    """把组件整体旋转，叠加在已有朝向上。旋转中心是 pivot（默认世界原点）。

    和 cad_move_component 一样，同时旋转一个组件和它依赖的组件会让旋转叠加两次，所以拒绝。
    """
    doc = open_doc(workdir, a["document"])
    for obj in doc.Objects:
        if obj.TypeId == "Part::FeaturePython" and "HubRadius" in obj.PropertiesList:
            attach_blade_proxy(obj)
    objs = [get_obj(doc, n) for n in a["component_names"]]
    named = {o.Name for o in objs}
    for o in objs:
        overlap = sorted(d.Label for d in o.OutListRecursive if d.Name in named)
        if overlap:
            raise CadError(f"{o.Label} 依赖 {', '.join(overlap)}，同时旋转会转两次。只旋转 {o.Label}，或只旋转它依赖的组件")
    for o in objs:
        if o.ExpressionEngine and any(e[0].startswith("Placement") for e in o.ExpressionEngine):
            raise CadError(f"{o.Label} 的位置由表达式驱动，不能直接旋转")
    spec = a["rotation"]
    pivot_spec = a.get("pivot") or {}
    pivot = Vector(pivot_spec.get("x", 0.0), pivot_spec.get("y", 0.0), pivot_spec.get("z", 0.0))
    delta = Placement(pivot, world_rotation(spec)).multiply(Placement(pivot * -1, Rotation()))  # 以 pivot 为中心旋转
    before = {o.Label: _bbox_list(o) for o in objs}
    for o in objs:
        o.Placement = delta.multiply(o.Placement)
    recompute_checked(doc)
    final = final_component(doc)
    summary = shape_summary(final.Shape)
    if not summary["valid"]:
        raise CadError(f"旋转后几何无效：{summary}，原文件未被覆盖")
    rotated = [{"component": o.Label, "bbox_before": before[o.Label], "bbox_after": _bbox_list(o)} for o in objs]
    final_name = final.Label
    save_doc(doc, workdir, a["document"])
    return {"rotated": rotated, "rotation": {k: spec.get(k, 0.0) for k in ("x", "y", "z")}, "pivot": {"x": pivot.x, "y": pivot.y, "z": pivot.z}, "final_component": final_name, **summary}


def _bbox_list(obj) -> dict[str, list[float]]:
    bb = tight_bbox(obj.Shape)
    return {"x": [round(bb.XMin, 3), round(bb.XMax, 3)], "y": [round(bb.YMin, 3), round(bb.YMax, 3)], "z": [round(bb.ZMin, 3), round(bb.ZMax, 3)]}


class BladeProxy:
    """叶片是 FeaturePython：几何由属性生成，重算时读取 Params，改参数后自动更新。"""

    def __init__(self, obj):
        obj.Proxy = self
        for name, default in (("HubRadius", 250.0), ("TipRadius", 900.0), ("RootChord", 100.0), ("TipChord", 80.0),
                              ("ThicknessRatio", 0.12), ("TwistDeg", 25.0), ("OverlapIntoHub", 5.0)):
            obj.addProperty("App::PropertyFloat", name, "Blade", name)
            setattr(obj, name, default)
        obj.addProperty("App::PropertyInteger", "Sections", "Blade", "Sections")
        obj.Sections = 5

    def execute(self, obj):
        obj.Shape = make_blade_shape(obj.HubRadius, obj.TipRadius, obj.RootChord, obj.TipChord,
                                     obj.ThicknessRatio, obj.TwistDeg, obj.Sections, obj.OverlapIntoHub)

    def dumps(self):
        return None

    def loads(self, state):
        return None


def attach_blade_proxy(obj) -> None:
    """重新打开 FCStd 后，FeaturePython 的 Proxy 需要重新挂上才能重算。"""
    if getattr(obj, "Proxy", None) is None or not hasattr(obj.Proxy, "execute"):
        obj.Proxy = BladeProxy.__new__(BladeProxy)


def create_blade(workdir: Path, a: dict) -> dict:
    doc = open_doc(workdir, a["document"])
    ensure_new_name(doc, a["component_name"])
    obj = doc.addObject("Part::FeaturePython", a["component_name"])
    BladeProxy(obj)
    obj.HubRadius, obj.TipRadius = a["hub_radius"], a["tip_radius"]
    obj.RootChord, obj.TipChord = a["root_chord"], a["tip_chord"]
    obj.ThicknessRatio, obj.TwistDeg = a["thickness_ratio"], a["twist_deg"]
    obj.Sections = a.get("sections", 5)
    obj.OverlapIntoHub = a.get("overlap_into_hub", 5.0)
    params = _params(doc)
    # 与全局参数同名时自动绑定：叶尖半径 = 风扇直径/2，叶根半径 = 轮毂直径/2，扭转角 = twist
    if "fan_diameter" in params and abs(params["fan_diameter"] / 2 - a["tip_radius"]) < 1e-6:
        obj.setExpression("TipRadius", f"{PARAMS_SHEET}.fan_diameter / 2")
    if "hub_diameter" in params and abs(params["hub_diameter"] / 2 - a["hub_radius"]) < 1e-6:
        obj.setExpression("HubRadius", f"{PARAMS_SHEET}.hub_diameter / 2")
    if "twist" in params and abs(params["twist"] - a["twist_deg"]) < 1e-6:
        obj.setExpression("TwistDeg", f"{PARAMS_SHEET}.twist")
    recompute_checked(doc)
    summary = shape_summary(obj.Shape)
    if not summary["valid"] or summary["solids"] != 1 or summary["volume_mm3"] <= 0:
        raise CadError(f"叶片几何无效：{summary}")
    set_final(doc, obj)
    bound = sorted(e[0] for e in obj.ExpressionEngine)  # save_doc 会关闭文档，对象随之销毁，所以先取值
    save_doc(doc, workdir, a["document"])
    return {"component": a["component_name"], "bound_to_params": bound, **summary}


def _sheet_rows(doc) -> dict[str, int]:
    """参数名 -> 行号。字符串单元格的内容带一个前导单引号（FreeCAD 的文本标记），读取时要去掉。"""
    sheet = doc.getObject(PARAMS_SHEET)
    rows: dict[str, int] = {}
    if sheet is None:
        return rows
    row = 1
    while True:
        key = sheet.getContents(f"A{row}").lstrip("'")
        if not key:
            break
        rows[key] = row
        row += 1
    return rows


def _params(doc) -> dict[str, float]:
    sheet = doc.getObject(PARAMS_SHEET)
    out: dict[str, float] = {}
    for key, row in _sheet_rows(doc).items():
        try:
            out[key] = float(sheet.getContents(f"B{row}"))
        except ValueError:
            pass
    return out


def create_pattern(workdir: Path, a: dict) -> dict:
    import Draft

    doc = open_doc(workdir, a["document"])
    source = get_obj(doc, a["source_component"])
    name = a.get("component_name") or f"{a['source_component']}_Pattern"
    ensure_new_name(doc, name)
    array = Draft.make_polar_array(source, number=a["count"], angle=a.get("angle_deg", 360.0), use_link=False)
    array.Label = name
    array.Fuse = False
    # 阵列数量与 Params.blade_count 同值时绑定，之后改参数即可重算
    params = _params(doc)
    if "blade_count" in params and int(params["blade_count"]) == a["count"]:
        array.setExpression("NumberPolar", f"{PARAMS_SHEET}.blade_count")
    recompute_checked(doc)
    summary = shape_summary(array.Shape)
    if not summary["valid"] or summary["solids"] != a["count"] and a.get("angle_deg", 360.0) == 360.0:
        raise CadError(f"阵列结果与期望不符：期望 {a['count']} 个实体，实际 {summary['solids']}，valid={summary['valid']}")
    set_final(doc, array)
    save_doc(doc, workdir, a["document"])
    return {"component": name, "count": a["count"], **summary}


# 线性阵列的拷贝互相重叠的容差（mm）：首尾相接（间距等于长度）不算重叠
OVERLAP_TOLERANCE_MM = 1e-3


def create_linear_pattern(workdir: Path, a: dict) -> dict:
    import Draft

    doc = open_doc(workdir, a["document"])
    source = get_obj(doc, a["source_component"])
    name = a.get("component_name") or f"{a['source_component']}_LinearPattern"
    ensure_new_name(doc, name)
    spacing, count = float(a["spacing_mm"]), a["count"]
    length = tight_bbox(source.Shape).ZLength
    if abs(spacing) + OVERLAP_TOLERANCE_MM < length:
        raise CadError(f"间距 {abs(spacing):g} mm 小于 {a['source_component']} 的轴向长度 {length:g} mm，拷贝会互相重叠。间距是起点到起点，不是空隙")
    array = Draft.make_ortho_array(source, v_x=Vector(10, 0, 0), v_y=Vector(0, 10, 0), v_z=Vector(0, 0, spacing),
                                   n_x=1, n_y=1, n_z=count, use_link=False)
    array.Label = name
    array.Fuse = False
    recompute_checked(doc)
    summary = shape_summary(array.Shape)
    if not summary["valid"] or summary["solids"] != count * len(source.Shape.Solids):
        raise CadError(f"线性阵列结果与期望不符：期望 {count * len(source.Shape.Solids)} 个实体，实际 {summary['solids']}，valid={summary['valid']}")
    set_final(doc, array)
    save_doc(doc, workdir, a["document"])
    return {"component": name, "count": count, "spacing_mm": spacing, **summary}


def _z_range(obj) -> list[float]:
    bb = tight_bbox(obj.Shape)
    return [round(bb.ZMin, 3), round(bb.ZMax, 3)]


def move_component(workdir: Path, a: dict) -> dict:
    """把组件整体平移。装配体（复合体、融合）会跟着依赖的组件自动更新。"""
    doc = open_doc(workdir, a["document"])
    for obj in doc.Objects:
        if obj.TypeId == "Part::FeaturePython" and "HubRadius" in obj.PropertiesList:
            attach_blade_proxy(obj)
    objs = [get_obj(doc, n) for n in a["component_names"]]
    # 同时移动一个组件和它依赖的组件（阵列和它的源、装配和它的部件）会让位移叠加两次
    named = {o.Name for o in objs}
    for o in objs:
        overlap = sorted(d.Label for d in o.OutListRecursive if d.Name in named)
        if overlap:
            raise CadError(f"{o.Label} 依赖 {', '.join(overlap)}，同时移动会位移两次。只移动 {o.Label}，或只移动它依赖的组件")
    off = a["offset"]
    delta = Vector(off.get("x", 0.0), off.get("y", 0.0), off.get("z", 0.0))
    before = {o.Label: _z_range(o) for o in objs}
    for o in objs:
        if o.ExpressionEngine and any(e[0].startswith("Placement") for e in o.ExpressionEngine):
            raise CadError(f"{o.Label} 的位置由表达式驱动，不能直接移动")
        o.Placement = Placement(o.Placement.Base + delta, o.Placement.Rotation)
    recompute_checked(doc)
    final = final_component(doc)
    summary = shape_summary(final.Shape)
    if not summary["valid"]:
        raise CadError(f"移动后几何无效：{summary}，原文件未被覆盖")
    moved = [{"component": o.Label, "z_before": before[o.Label], "z_after": _z_range(o)} for o in objs]
    final_name = final.Label
    save_doc(doc, workdir, a["document"])
    return {"moved": moved, "offset": {"x": delta.x, "y": delta.y, "z": delta.z}, "final_component": final_name, **summary}


def assemble(workdir: Path, a: dict) -> dict:
    doc = open_doc(workdir, a["document"])
    ensure_new_name(doc, a["assembly_name"])
    parts = [get_obj(doc, n) for n in a["components"]]
    if a.get("mode", "fuse") == "fuse":
        obj = doc.addObject("Part::MultiFuse", a["assembly_name"])
        obj.Shapes = parts
    else:
        obj = doc.addObject("Part::Compound", a["assembly_name"])
        obj.Links = parts
    recompute_checked(doc)
    summary = shape_summary(obj.Shape)
    if not summary["valid"]:
        raise CadError(f"装配结果无效：{summary}")
    set_final(doc, obj)
    save_doc(doc, workdir, a["document"])
    return {"component": a["assembly_name"], "mode": a.get("mode", "fuse"), **summary}


# cad_modify_component 能直接写的组件属性类型：数值（含带单位的长度、角度）
NUMERIC_PROPERTY_TYPES = frozenset({
    "App::PropertyFloat", "App::PropertyInteger", "App::PropertyLength", "App::PropertyDistance",
    "App::PropertyAngle", "App::PropertyPrecision", "App::PropertyFloatConstraint", "App::PropertyIntegerConstraint",
})
# 一次最多列出几个组件的可写属性，避免装配体很大时返回值过长
MAX_LISTED_COMPONENTS = 12


def _editable_properties(obj) -> dict[str, str | None]:
    """组件上 cad_modify_component 能写的数值属性 -> 驱动它的表达式（没有表达式为 None）。

    只读（Count 这类输出）和隐藏（当前阵列类型用不到的）属性不算。
    """
    driven = {path: expr for path, expr in (getattr(obj, "ExpressionEngine", None) or [])}
    out: dict[str, str | None] = {}
    for prop in sorted(obj.PropertiesList):
        if obj.getTypeIdOfProperty(prop) not in NUMERIC_PROPERTY_TYPES:
            continue
        if {"ReadOnly", "Hidden"} & set(obj.getEditorMode(prop)):
            continue
        out[prop] = driven.get(prop)
    return out


def _property_list(editable: dict[str, str | None]) -> str:
    return "、".join(f"{p}（由 {e} 驱动）" if e else p for p, e in editable.items()) or "无"


def _unknown_property_message(doc, name: str, key: str, editable: dict[str, str | None]) -> str:
    """属性名不对时的错误：列出这个组件真正可写的属性，并在能猜到时指出正确的名字。

    常见的两种写错：用了创建工具的参数名（tip_radius 对应属性 TipRadius），
    或把 Params 里的全局参数名当成了组件属性。
    """
    message = f"组件 {name} 没有可修改的属性 {key}。可修改的属性：{_property_list(editable)}"
    squash = lambda text: text.replace("_", "").lower()  # noqa: E731
    near = [p for p in editable if squash(p) == squash(key)]
    if near:
        message += f"。{key} 对应的属性是 {near[0]}"
    if key in _sheet_rows(doc):
        refs = _expression_refs(doc, key)
        message += (
            f"。{key} 是 Params 里的全局参数，不是组件属性。"
            + (f"它驱动 {'、'.join(refs)}，要改它请把 component_name 设为 Params" if refs else "没有组件属性引用它，改它不会改变几何，要改几何请直接改上面的组件属性")
        )
    return message


def _expression_refs(doc, key: str) -> list[str]:
    """表达式里引用了全局参数 key 的组件属性，形如 FanBlade.TipRadius。"""
    pattern = re.compile(rf"\b{PARAMS_SHEET}\.{re.escape(key)}\b")
    refs = []
    for obj in doc.Objects:
        for path, expr in getattr(obj, "ExpressionEngine", None) or []:
            if pattern.search(expr):
                refs.append(f"{obj.Label}.{path}")
    return sorted(refs)


def _writable_listing(doc) -> dict[str, list[str]]:
    """有可写属性的组件 -> 属性名。全局参数没有组件引用时，用它告诉调用方该改哪里。"""
    listing: dict[str, list[str]] = {}
    for obj in doc.Objects:
        if obj.TypeId == "Spreadsheet::Sheet":
            continue
        free = [p for p, expr in _editable_properties(obj).items() if expr is None]
        if free:
            listing[obj.Label] = free
    return dict(list(listing.items())[:MAX_LISTED_COMPONENTS])


def _plain(value):
    """属性值转成可 JSON 序列化的数：带单位的取数值。"""
    value = getattr(value, "Value", value)
    return round(value, 6) if isinstance(value, float) else value


def _final_summary(doc) -> dict | None:
    try:
        return shape_summary(final_component(doc).Shape)
    except CadError:
        return None


def _geometry_changed(before: dict, after: dict) -> bool:
    """最终组件的几何在修改前后是否有变化：体积、实体数或包围盒任一不同。"""
    if before["solids"] != after["solids"] or abs(before["volume_mm3"] - after["volume_mm3"]) > 1e-3:
        return True
    return any(abs(before["bbox_mm"][ax] - after["bbox_mm"][ax]) > 1e-3 for ax in ("x", "y", "z"))


def modify_component(workdir: Path, a: dict) -> dict:
    """改全局参数（component_name 为 Params）或组件属性。

    返回值区分"值已写入"和"几何已更新"：改全局参数时给出每个参数被哪些组件属性引用（bindings），
    没有任何引用的参数只是表格里的一个数（unbound），几何不会变；geometry_changed 是修改前后最终组件的实际对比。
    改组件属性时回读属性的实际值（readback）。
    """
    doc = open_doc(workdir, a["document"])
    for obj in doc.Objects:
        if obj.TypeId == "Part::FeaturePython" and "HubRadius" in obj.PropertiesList:
            attach_blade_proxy(obj)
    name = a["component_name"]
    before = _final_summary(doc)
    changed: dict[str, float] = {}
    target = None
    if name == PARAMS_SHEET:
        sheet = get_obj(doc, PARAMS_SHEET)
        params = _params(doc)
        row_of = _sheet_rows(doc)
        for key, value in a["parameters"].items():
            if key not in row_of:
                raise CadError(f"全局参数 {key} 不存在。现有参数：{', '.join(sorted(params)) or '无'}")
            sheet.set(f"B{row_of[key]}", repr(float(value)))
            changed[key] = value
    else:
        target = get_obj(doc, name)
        editable = _editable_properties(target)
        for key, value in a["parameters"].items():
            if key not in editable:
                raise CadError(_unknown_property_message(doc, name, key, editable))
            if target.getTypeIdOfProperty(key) in ("App::PropertyInteger", "App::PropertyIntegerConstraint"):
                if int(value) != value:
                    raise CadError(f"参数 {key} 必须是整数")
                value = int(value)
            if editable[key] is not None:
                source = re.search(rf"\b{PARAMS_SHEET}\.(\w+)", editable[key])
                hint = f"{PARAMS_SHEET} 里的 {source.group(1)}" if source else f"{PARAMS_SHEET} 里对应的参数"
                raise CadError(f"{name}.{key} 由表达式 {editable[key]} 驱动，请改 {hint}")
            setattr(target, key, value)
            changed[key] = value
    recompute_checked(doc)
    final = final_component(doc)
    summary = shape_summary(final.Shape)
    if not summary["valid"]:
        raise CadError(f"修改后几何无效：{summary}，原文件未被覆盖")
    result: dict[str, Any] = {"changed": changed}
    warnings: list[str] = []
    if target is None:
        bindings = {key: _expression_refs(doc, key) for key in changed}
        unbound = [key for key, refs in bindings.items() if not refs]
        result["bindings"] = bindings
        result["unbound"] = unbound
        if unbound:
            result["writable_properties"] = _writable_listing(doc)
            warnings.append(
                f"全局参数 {'、'.join(unbound)} 的值已写入 Params 表格，但没有任何组件属性引用它，几何没有更新。"
                "要改几何，对组件调用 cad_modify_component（component_name 填组件名），可写的属性见 writable_properties"
            )
    else:
        result["readback"] = {key: _plain(getattr(target, key)) for key in changed}
    if before is not None:
        result["geometry_changed"] = _geometry_changed(before, summary)
    if warnings:
        result["warnings"] = warnings
    final_name = final.Label
    save_doc(doc, workdir, a["document"])
    return {**result, "final_component": final_name, **summary}


MAX_WITHIN_FAILURES = 8


# 径向检查的数值容差（mm）。部件顶到内壁（半径等于内半径）不算越界，穿进壁里才算
RADIAL_SLACK_MM = 0.01
# 判断"某个 Z 位置属于哪段内孔"时的轴向容差（mm），避免恰好落在两段交界处的顶点被漏掉
BORE_Z_EPS_MM = 1e-3


def _bore_profile(doc, names: list[str]) -> list[tuple[float, float, float, float, float]]:
    """容器的内孔：[(z0, z1, 内半径, 轴心 x, 轴心 y)]。

    内孔就是管体的内壁：轴线平行于 Z、法线朝向轴线的圆柱面。开窗只切掉一部分壁，不改变内壁的半径，
    所以开窗管体和整圆管体得到同样的内孔。容器里没有这样的面（实心体、方盒）时返回空列表。
    """
    bore: list[tuple[float, float, float, float, float]] = []
    for name in names:
        for face in get_obj(doc, name).Shape.Faces:
            surface = face.Surface
            if not isinstance(surface, Part.Cylinder) or abs(surface.Axis.z) < 1 - 1e-9:
                continue
            u0, u1, v0, v1 = face.ParameterRange
            point, normal = face.valueAt((u0 + u1) / 2, (v0 + v1) / 2), face.normalAt((u0 + u1) / 2, (v0 + v1) / 2)
            cx, cy = surface.Center.x, surface.Center.y
            if normal.x * (point.x - cx) + normal.y * (point.y - cy) >= 0:
                continue  # 法线朝外，是外壁
            bore.append((face.BoundBox.ZMin, face.BoundBox.ZMax, surface.Radius, cx, cy))
    return bore


def _radial_overrun(shape, bore) -> tuple[float, float, float] | None:
    """部件穿进内壁最深的位置：(部件半径, 内孔半径, Z)。都在内孔里返回 None。

    取部件网格的顶点算到轴心的距离，每个顶点只和它所在 Z 位置的内孔比（阶梯形机匣各段半径不同）。
    顶点都在曲面上，只会低估最大半径（不超过网格精度），不会把合格的部件报成越界。
    """
    deflection = max(0.01, shape.BoundBox.DiagonalLength * 1e-4)
    vertices, _ = shape.tessellate(deflection)
    worst: tuple[float, float, float, float] | None = None
    for p in vertices:
        radii = [(r, cx, cy) for z0, z1, r, cx, cy in bore if z0 - BORE_Z_EPS_MM <= p.z <= z1 + BORE_Z_EPS_MM]
        if not radii:
            continue  # 在机匣的轴向范围之外，由轴向检查报告
        r, cx, cy = min(radii)  # 同一位置有多层内孔时取最窄的
        distance = math.hypot(p.x - cx, p.y - cy)
        if distance - r > RADIAL_SLACK_MM and (worst is None or distance - r > worst[0]):
            worst = (distance - r, distance, r, p.z)
    return None if worst is None else worst[1:]


def _within_failures(doc, spec: dict, tol: float) -> list[str]:
    """包含关系：components 必须在 container 里面。

    容器是管体（有同轴的内壁）时，按装配适配核对：径向不超过内壁半径，轴向落在容器的轴向范围内，
    轴向容差是容器轴向长度乘 tol，径向不放宽。开窗会切小容器的包围盒，但不改变内壁，所以不能用包围盒判断。
    容器没有内壁（实心体、方盒）时，核对 components 的包围盒在容器合并包围盒内，每个方向的容差是容器尺寸乘 tol。

    错误信息写出实际范围和容器范围，修复方案可以直接据此算出要移动多少。
    """
    box = None
    for name in spec["container"]:
        bb = FreeCAD.BoundBox(tight_bbox(get_obj(doc, name).Shape))
        if box is None:
            box = bb
        else:
            box.add(bb)
    slack = {"X": box.XLength * tol, "Y": box.YLength * tol, "Z": box.ZLength * tol}
    lows = {"X": box.XMin, "Y": box.YMin, "Z": box.ZMin}
    highs = {"X": box.XMax, "Y": box.YMax, "Z": box.ZMax}
    container = "、".join(spec["container"])
    bore = _bore_profile(doc, spec["container"])
    failures: list[str] = []
    outside = 0
    for name in spec["components"]:
        shape = get_obj(doc, name).Shape
        bb = tight_bbox(shape)
        mins, maxs = {"X": bb.XMin, "Y": bb.YMin, "Z": bb.ZMin}, {"X": bb.XMax, "Y": bb.YMax, "Z": bb.ZMax}
        # 有内孔时只核对轴向，径向由内壁半径核对；没有内孔时三个方向都按包围盒核对
        axes = "Z" if bore else "XYZ"
        bad = [ax for ax in axes if mins[ax] < lows[ax] - slack[ax] or maxs[ax] > highs[ax] + slack[ax]]
        details = [f"{ax} 方向 [{mins[ax]:g}, {maxs[ax]:g}] 超出 [{lows[ax]:g}, {highs[ax]:g}]" for ax in bad]
        overrun = _radial_overrun(shape, bore) if bore else None
        if overrun:
            distance, radius, z = overrun
            details.append(f"径向最大半径 {distance:g} 超过内孔半径 {radius:g}（Z={z:g} 处），平移解决不了，要缩小部件或加大内孔")
        if not details:
            continue
        outside += 1
        if len(failures) < MAX_WITHIN_FAILURES:
            # 同一部件的多个方向用“，”连接：“；”是 validate 汇总各失败项的分隔，页面按它拆项
            failures.append(f"{name} 在 {container} 之外：{'，'.join(details)}（单位 mm）")
    if outside > len(failures):
        failures.append(f"另有 {outside - len(failures)} 个部件也在 {container} 之外")
    return failures


# 实体数不符时，错误里最多逐个列出这么多个有问题的部件，其余只给个数
MAX_SOLIDS_PART_ITEMS = 8


def _solids_failure(final, actual: int, expected: int, planned: dict | None) -> str:
    """实体数不符的失败项。装配体里按部件写出实际实体数和计划推算值，看得出是哪个部件多了或少了。

    planned 是 expect_part_solids（部件名 -> 计划的实体数），计划里推算不出来的部件不在里面。
    有出入的部件排在前面，一致的只给个数。写成一个失败项，不含“；”：validate 用它分隔各失败项，页面按它拆项。
    """
    head = f"实体数量 {actual}，期望 {expected}"
    parts = part_objects(final)
    if len(parts) < 2:
        return head  # 单个组件：部件明细和总数是同一个数
    planned = planned or {}
    rows = [(p.Label, len(p.Shape.Solids), planned.get(p.Label)) for p in parts]
    items = [f"{n} {a} 个（计划 {e} 个）" for n, a, e in rows if e is not None and a != e]
    items += [f"{n} {a} 个（计划推算不出来）" for n, a, e in rows if e is None]
    same = sum(1 for _, a, e in rows if e is not None and a == e)
    # 融合装配的实体数是融合之后的，部件是融合之前的：两者本来就可能不同，标明免得误读
    label = "融合前各部件实体数" if final.TypeId == "Part::MultiFuse" else "各部件实体数"
    if not items:
        return f"{head}。{label}都与计划一致（{same} 个部件）"
    text = "、".join(items[:MAX_SOLIDS_PART_ITEMS])
    if len(items) > MAX_SOLIDS_PART_ITEMS:
        text += f"，另有 {len(items) - MAX_SOLIDS_PART_ITEMS} 项未列出"
    if same:
        text += f"，其余 {same} 个与计划一致"
    return f"{head}。{label}：{text}"


def validate(workdir: Path, a: dict) -> dict:
    doc = open_doc(workdir, a["document"])
    for obj in doc.Objects:
        if obj.TypeId == "Part::FeaturePython" and "HubRadius" in obj.PropertiesList:
            attach_blade_proxy(obj)
    doc.recompute()
    obj = final_component(doc, a.get("component_name"))
    summary = shape_summary(obj.Shape)
    failures: list[str] = []
    if not summary["valid"]:
        failures.append("Shape 无效")
    if summary["volume_mm3"] <= 0:
        failures.append("体积必须大于 0")
    if a.get("expect_solids") is not None and summary["solids"] != a["expect_solids"]:
        failures.append(_solids_failure(obj, summary["solids"], a["expect_solids"], a.get("expect_part_solids")))
    if a.get("expect_bbox_diameter_mm") is not None:
        tol = a.get("bbox_tolerance_ratio") if a.get("bbox_tolerance_ratio") is not None else 0.02
        expected = a["expect_bbox_diameter_mm"]
        # 外径是垂直于旋转轴的平面里最大的那个尺寸：任何方向都不能超过它（偏心、错位的部件会撑大包围盒），
        # 最大的方向要等于它。不要求 X、Y 两个方向都等于它：管体开窗后窗口一侧被切掉，那个方向天然比外径小
        extents = {axis: summary["bbox_mm"][axis] for axis in ("x", "y")}
        for axis, actual in extents.items():
            if actual > expected * (1 + tol):
                failures.append(f"包围盒 {axis.upper()} 方向 {actual:g} mm，超过期望外径 {expected:g} mm（容差 {tol:.1%}）")
        widest = max(extents.values())
        if widest < expected * (1 - tol):
            failures.append(f"包围盒最大外径 {widest:g} mm（X {extents['x']:g}，Y {extents['y']:g}），小于期望 {expected:g} mm（容差 {tol:.1%}）")
    tol = a.get("bbox_tolerance_ratio") if a.get("bbox_tolerance_ratio") is not None else 0.02
    if a.get("expect_length_mm") is not None:
        expected, actual = a["expect_length_mm"], summary["bbox_mm"]["z"]
        if abs(actual - expected) > expected * tol:
            failures.append(f"轴向总长（Z 方向）{actual:g} mm，期望 {expected:g} mm（容差 {tol:.1%}）")
    if a.get("expect_within"):
        failures.extend(_within_failures(doc, a["expect_within"], tol))
    component_name = obj.Label  # 关闭文档后对象会被销毁，先取出名字
    FreeCAD.closeDocument(doc.Name)
    report = {"component": component_name, "passed": not failures, "failures": failures, **summary}
    if failures:
        raise CadError("几何检查未通过：" + "；".join(failures))
    return report


# STL 和 GLB 用同一组网格参数：同一个模型两种格式的几何一致，查看器里的部件和 STL 整体对得上
MESH_LINEAR_DEFLECTION = 0.5
MESH_ANGULAR_DEFLECTION = 0.3
# 逐个部件核对"读回的网格体积 / 部件实体体积"：粗网格会略小（实测 0.98 到 1.0），
# 面片朝向写反会得到负数，坐标写错会差几倍。只拦这类明显错误，不拦网格精度
GLB_VOLUME_RATIO = (0.5, 1.5)


def step_parts(obj) -> list:
    """STEP 里要拆成独立产品的部件。只有 compound 装配（至少两个子组件）才拆，其余返回空列表。

    fuse 装配的目的就是一个融合后的实体，拆开会让别的 CAD 软件里得到未融合的零件，所以仍导出融合结果。
    """
    if obj.TypeId == "Part::Compound" and len(obj.Links) >= 2:
        return list(obj.Links)
    return []


def _write_step(obj, target: Path, parts: list) -> None:
    """导出 STEP。有部件时每个部件是一个以标签命名的产品，根产品是文档名，部件之间有装配关系。

    Part.export 和把装配体对象本身传给 Import.export 都会把整个装配体压成一个产品：
    产品名是 "Open CASCADE STEP translator"（或装配体名），别的 CAD 软件里分不出机匣、风扇、涡轮。
    传部件列表才会生成装配树。几何不变：同一模型的实体数、体积、包围盒和 Part.export 的结果相同。
    """
    import Import

    Import.export(parts or [obj], str(target))


STEP_PRODUCT = re.compile(r"=\s*PRODUCT\(\s*'([^']*)'")


def _verify_step_structure(path: Path, parts: list[str]) -> int:
    """读 STEP 文本核对装配结构，返回部件数。

    不用重新导入后的对象标签核对：FreeCAD 导入时会给多实体的产品标签追加实体数（CasingSegments 变成 CasingSegments003），
    和文件里的名字对不上。别的 CAD 软件读的是文件里的产品名，所以直接核对文件。
    """
    text = path.read_text(errors="ignore")
    names = STEP_PRODUCT.findall(text)
    usages = text.count("NEXT_ASSEMBLY_USAGE_OCCURRENCE")
    if not parts:
        if len(names) != 1 or usages != 0:
            raise CadError(f"STEP 应是单个产品，读回 {len(names)} 个产品、{usages} 条装配关系")
        return 1
    # 第一个是根产品（文档名），其余是部件；顺序不作要求
    if sorted(names[1:]) != sorted(parts) or usages != len(parts):
        raise CadError(f"STEP 装配结构与导出的部件不一致：读回产品 {names[1:]}、{usages} 条装配关系，期望部件 {parts}")
    return len(parts)


def _edge_counts(facets) -> Counter:
    """每条无向边被几个面片共用，边用顶点序号表示。"""
    counts: Counter = Counter()
    for a, b, c in facets:
        for u, v in ((a, b), (b, c), (c, a)):
            counts[(u, v) if u < v else (v, u)] += 1
    return counts


def _internal_facets(facets) -> list[int]:
    """内部接触面的面片序号：顶点完全相同、朝向相反的两个面片成对出现。

    首尾相接的两个实体（三段机匣的接合面）在接触处各剖分出一组重合且方向相反的三角形，
    接合处的每条边于是被 4 个面共用，网格不是流形。这两个面片都在实体内部，成对删掉后外表面不变。
    顶点相同但朝向一致，或者同一组顶点出现的次数不是 2，不是接触面，不动。
    """
    def cyclic(f):
        k = f.index(min(f))
        return f[k:] + f[:k]

    by_vertices: dict[tuple, list[int]] = {}
    for i, f in enumerate(facets):
        by_vertices.setdefault(tuple(sorted(f)), []).append(i)
    return [i for ids in by_vertices.values() if len(ids) == 2 and cyclic(tuple(facets[ids[0]])) != cyclic(tuple(facets[ids[1]])) for i in ids]


def _stl_mesh(shape):
    """剖分成 STL 用的网格，去掉内部接触面。返回 (网格, 删掉的面片数)。"""
    import MeshPart

    mesh = MeshPart.meshFromShape(Shape=shape, LinearDeflection=MESH_LINEAR_DEFLECTION, AngularDeflection=MESH_ANGULAR_DEFLECTION)
    internal = _internal_facets(mesh.Topology[1])
    if internal:
        mesh.removeFacets(internal)
    return mesh, len(internal)


def _export_one(obj, fmt: str, target: Path, step_split: list | None = None) -> dict[str, int]:
    """写 STEP 或 STL。STL 返回 {"STL": 去掉的内部接触面片数}，其余返回空字典。"""
    if fmt == "STEP":
        _write_step(obj, target, step_split or [])
    elif fmt == "STL":
        mesh, removed = _stl_mesh(obj.Shape)
        mesh.write(str(target))
        return {"STL": removed}
    return {}


def _parts_with_edges(part_shapes: list, edges: set) -> list[str]:
    """按部件单独剖分（网格参数相同，部件内的顶点和整体剖分一致），返回网格里含有这些边的部件名。

    边用两端的坐标表示。STL 里的坐标是 32 位浮点数，部件网格的点要先转成同样的值才能逐点比较。
    融合后的实体剖分出的边和部件单独剖分的不同，匹配不上，返回空列表，表示无法确定。
    """
    import MeshPart

    def f32(p):
        return struct.unpack("<3f", struct.pack("<3f", p.x, p.y, p.z))

    names = []
    for label, shape in part_shapes:
        mesh = MeshPart.meshFromShape(Shape=shape, LinearDeflection=MESH_LINEAR_DEFLECTION, AngularDeflection=MESH_ANGULAR_DEFLECTION)
        points, facets = mesh.Topology
        xyz = [f32(p) for p in points]
        if any(tuple(sorted((xyz[u], xyz[v]))) in edges for a, b, c in facets for u, v in ((a, b), (b, c), (c, a))):
            names.append(label)
    return names


def _stl_edge_report(mesh, part_shapes: list) -> dict:
    """STL 读回后不闭合时的诊断：只有一个面片的边数、被三个以上面片共用的边数，以及这些边所在的部件。"""
    points, facets = mesh.Topology
    counts = _edge_counts(facets)
    report: dict[str, Any] = {
        "reimport_open_edges": sum(1 for n in counts.values() if n == 1),
        "reimport_nonmanifold_edges": sum(1 for n in counts.values() if n > 2),
    }
    xyz = [(p.x, p.y, p.z) for p in points]
    bad = {tuple(sorted((xyz[u], xyz[v]))) for (u, v), n in counts.items() if n != 2}
    parts = _parts_with_edges(part_shapes, bad) if bad else []
    if parts:
        report["reimport_bad_parts"] = parts
    return report


def part_objects(final) -> list:
    """按部件导出时的"部件"：装配体的直接子组件。

    Compound 取 Links，融合装配（MultiFuse）取参与融合的 Shapes，其余（单个组件、阵列）就是它自己。
    只展开一层：子组件本身是装配体时仍算一个部件。
    """
    if final.TypeId == "Part::Compound":
        parts = list(final.Links)
    elif final.TypeId == "Part::MultiFuse":
        parts = list(final.Shapes)
    else:
        parts = []
    return parts or [final]


def _write_parts_glb(parts: list, target: Path, root_name: str) -> list[dict]:
    """每个部件剖分成三角网格，写成一个 GLB（一个部件一个节点）。返回每个部件的期望值，供读回核对。"""
    import MeshPart

    payload, expected = [], []
    for part in parts:
        shape = part.Shape
        mesh = MeshPart.meshFromShape(Shape=shape, LinearDeflection=MESH_LINEAR_DEFLECTION, AngularDeflection=MESH_ANGULAR_DEFLECTION)
        points, facets = mesh.Topology
        if not facets:
            raise CadError(f"部件 {part.Label} 没有可导出的面片")
        vertices = [(p.x, p.y, p.z) for p in points]
        faces = [tuple(f) for f in facets]
        solids, volume = len(shape.Solids), round(shape.Volume, 3)
        payload.append({"name": part.Label, "vertices": vertices, "faces": faces, "extras": {"solids": solids, "volume_mm3": volume}})
        expected.append({"name": part.Label, "faces": len(faces), "solids": solids, "volume": shape.Volume})
    try:
        glb.write_glb(target, payload, root_name=root_name)
    except glb.GlbError as exc:
        raise CadError(f"GLB 写入失败：{exc}") from exc
    return expected


def _verify_glb(path: Path, expected: list[dict]) -> dict:
    """GLB 读回核对：部件数和名字、每个部件的面片数、网格体积与实体体积的比值。"""
    if not path.exists() or path.stat().st_size == 0:
        raise CadError(f"GLB 文件没有生成或为空：{path.name}")
    try:
        parts = glb.read_glb(path)["parts"]
    except glb.GlbError as exc:
        raise CadError(f"GLB 重新读取失败：{exc}") from exc
    if [p["name"] for p in parts] != [e["name"] for e in expected]:
        raise CadError(f"GLB 读回的部件 {[p['name'] for p in parts]} 与导出的 {[e['name'] for e in expected]} 不一致")
    low, high = GLB_VOLUME_RATIO
    summary = []
    for got, want in zip(parts, expected):
        if len(got["faces"]) != want["faces"]:
            raise CadError(f"GLB 部件 {want['name']} 读回 {len(got['faces'])} 个面片，导出时是 {want['faces']} 个")
        ratio = glb.signed_volume(got["vertices"], got["faces"]) / want["volume"] if want["volume"] > 0 else 0.0
        if not low <= ratio <= high:
            raise CadError(f"GLB 部件 {want['name']} 的网格体积是实体体积的 {ratio:.2f} 倍，面片朝向或坐标可能写错了")
        summary.append({"name": want["name"], "solids": want["solids"], "facets": want["faces"]})
    return {
        "format": "GLB", "path": str(path), "bytes": path.stat().st_size,
        "reimport_parts": len(parts), "reimport_facets": sum(x["facets"] for x in summary), "parts": summary,
    }


def _verify_export(fmt: str, path: Path, expected_solids: int | None, step_labels: list[str] | None = None,
                   part_shapes: list | None = None) -> dict:
    """导出后检查：文件存在、非空、可读、可重新导入。step_labels 是 STEP 里应有的部件名，空列表表示单个产品。

    part_shapes 是 [(部件名, 形状)]，STL 读回后网格不闭合时用它找出问题边所在的部件。
    """
    if not path.exists() or path.stat().st_size == 0:
        raise CadError(f"{fmt} 文件没有生成或为空：{path.name}")
    info: dict[str, Any] = {"format": fmt, "path": str(path), "bytes": path.stat().st_size}
    if fmt == "STEP":
        shape = Part.read(str(path))
        info.update(reimport_solids=len(shape.Solids), reimport_valid=bool(shape.isValid()))
        if not shape.isValid() or not shape.Solids:
            raise CadError("STEP 重新导入后几何无效")
        if expected_solids is not None and len(shape.Solids) != expected_solids:
            raise CadError(f"STEP 重新导入实体数 {len(shape.Solids)}，期望 {expected_solids}")
        info["reimport_parts"] = _verify_step_structure(path, step_labels or [])
    elif fmt == "STL":
        import Mesh

        mesh = Mesh.Mesh(str(path))
        info.update(reimport_facets=mesh.CountFacets, reimport_closed=bool(mesh.isSolid()))
        if mesh.CountFacets == 0:
            raise CadError("STL 重新导入后没有面片")
        if not info["reimport_closed"]:
            info.update(_stl_edge_report(mesh, part_shapes or []))
    elif fmt == "FCStd":
        reopened = FreeCAD.openDocument(str(path))
        try:
            reopened.recompute()
            info.update(reimport_objects=len(reopened.Objects))
            if not reopened.Objects:
                raise CadError("FCStd 重新打开后没有对象")
        finally:
            FreeCAD.closeDocument(reopened.Name)
    return info


def export(workdir: Path, a: dict) -> dict:
    export_dir = workdir / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    targets = {"FCStd": export_dir / f"{a['document']}.FCStd", "STEP": export_dir / f"{a['document']}.step", "STL": export_dir / f"{a['document']}.stl",
               "GLB": export_dir / f"{a['document']}.glb"}
    existing = [t.name for f, t in targets.items() if f in a["formats"] and t.exists()]
    if existing and not a.get("overwrite"):
        raise CadError(f"文件已存在：{', '.join(existing)}。覆盖需要用户确认，确认后带 overwrite=true 重新调用")

    doc = open_doc(workdir, a["document"])
    for obj in doc.Objects:
        if obj.TypeId == "Part::FeaturePython" and "HubRadius" in obj.PropertiesList:
            attach_blade_proxy(obj)
    doc.recompute()
    obj = final_component(doc, a.get("component_name"))
    expected_solids = len(obj.Shape.Solids)
    expected_parts: list[dict] = []
    split = step_parts(obj)
    step_labels = [p.Label for p in split]  # 关闭文档后对象会被销毁，先取出名字
    part_shapes = [(p.Label, p.Shape.copy()) for p in part_objects(obj)] if "STL" in a["formats"] else []
    removed_facets: dict[str, int] = {}
    results = []
    for fmt in a["formats"]:
        if fmt == "FCStd":
            doc.saveCopy(str(targets["FCStd"]))
        elif fmt == "GLB":
            expected_parts = _write_parts_glb(part_objects(obj), targets["GLB"], obj.Label)
        else:
            removed_facets.update(_export_one(obj, fmt, targets[fmt], split))
    component_name = obj.Label
    FreeCAD.closeDocument(doc.Name)
    for fmt in a["formats"]:
        if fmt == "GLB":
            results.append(_verify_glb(targets["GLB"], expected_parts))
        else:
            info = _verify_export(fmt, targets[fmt], expected_solids if fmt == "STEP" else None, step_labels if fmt == "STEP" else None, part_shapes)
            if fmt == "STL":
                info["internal_facets_removed"] = removed_facets.get("STL", 0)
            results.append(info)
    return {"files": results, "component": component_name}


# 视角 -> (俯仰角 elev, 方位角 azim)。Z 轴向上；top 是沿 -Z 看向转轴，风扇类零件最有信息量。
# 沿 Z 细长的同轴模型（发动机）不用这张表：转轴水平、进气端在左，见 views.py
PREVIEW_VIEWS = {"iso": (25, -60), "front": (0, -90), "side": (0, 0), "top": (90, -90)}
PREVIEW_SIZE_PX = 640
PREVIEW_DPI = 100
PREVIEW_MAX_FACETS = 30000  # 面片太多时 matplotlib 渲染很慢，超过就放粗网格
PREVIEW_MIN_COVERAGE = 0.005  # 非背景像素占比低于它视为空白图


def _preview_mesh(shape):
    """把最终组件剖分成三角网格，返回 (顶点数组 n×3, 三角形顶点索引 m×3)。"""
    import MeshPart
    import numpy as np

    diag = shape.BoundBox.DiagonalLength or 1.0
    deflection = max(0.5, diag / 500)
    mesh = MeshPart.meshFromShape(Shape=shape, LinearDeflection=deflection, AngularDeflection=0.35)
    while mesh.CountFacets > PREVIEW_MAX_FACETS and deflection < diag:
        deflection *= 2
        mesh = MeshPart.meshFromShape(Shape=shape, LinearDeflection=deflection, AngularDeflection=0.35)
    points, facets = mesh.Topology
    if not facets:
        raise CadError("组件没有可渲染的面片")
    return np.array([(p.x, p.y, p.z) for p in points], dtype=float), np.array(facets, dtype=int)


def _camera(view: str, axial: bool = False):
    """正交相机：返回 (右向量, 上向量, 指向相机的单位向量)。Z 轴向上；俯视时 X 向右、Y 向上。

    axial 为真（沿 Z 细长的同轴模型）时转轴水平、进气端在左，约定在 views.py。
    """
    import numpy as np

    if axial:
        return tuple(np.array(v) for v in axial_basis(view))
    elev, azim = (math.radians(v) for v in PREVIEW_VIEWS[view])
    toward = np.array([math.cos(elev) * math.cos(azim), math.cos(elev) * math.sin(azim), math.sin(elev)])
    right = np.array([-math.sin(azim), math.cos(azim), 0.0])
    up = np.cross(right, -toward)
    return right, up, toward


# 基础色取偏亮的浅蓝，配合环境光下限，让最暗的面也不至于发黑
PREVIEW_BASE_COLOR = (0.66, 0.78, 0.93)
PREVIEW_AMBIENT = 0.5  # 亮度系数下限，范围 0.5~1.0


def _shade(triangles, view: str, axial: bool = False):
    """按法向给每个三角形一个浅蓝色明暗。

    光源是跟随相机的头灯（朝向相机，再略偏向左上），所以每个视角的整体亮度一致，
    不会因为模型的轴恰好和固定光源垂直而变暗。用 |n·L| 让背面也不会变成纯黑。
    """
    import numpy as np

    normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    length = np.linalg.norm(normals, axis=1)
    length[length == 0] = 1.0
    normals = normals / length[:, None]
    right, up, toward = _camera(view, axial)
    light = toward + 0.35 * up - 0.25 * right
    light = light / np.linalg.norm(light)
    intensity = PREVIEW_AMBIENT + (1 - PREVIEW_AMBIENT) * np.abs(normals @ light)
    return np.clip(np.array(PREVIEW_BASE_COLOR) * intensity[:, None], 0, 1)


def _render_view(triangles, colors, view: str, target: Path, axial: bool = False) -> dict:
    """自己做正交投影，再用 2D 多边形按深度从远到近绘制。

    不用 matplotlib 的 3D 坐标轴：它给立方体留很大边距，物体只占画面一小部分，投影也不好核对。
    这里按物体的实际投影范围铺满画面（留 5% 边距），并返回内容的像素包围盒，便于核对。
    """
    import matplotlib.pyplot as plt
    import numpy as np
    from matplotlib.collections import PolyCollection

    right, up, toward = _camera(view, axial)
    projected = triangles @ np.stack([right, up, toward], axis=1)  # m×3×3：屏幕 x、屏幕 y、深度
    polys = projected[:, :, :2]
    order = np.argsort(projected[:, :, 2].mean(axis=1))  # 深度小的（远的）先画
    low, high = polys.reshape(-1, 2).min(axis=0), polys.reshape(-1, 2).max(axis=0)
    center, half = (low + high) / 2, max((high - low).max() / 2, 1e-6) * 1.05

    size_in = PREVIEW_SIZE_PX / PREVIEW_DPI
    fig = plt.figure(figsize=(size_in, size_in), dpi=PREVIEW_DPI, facecolor="white")
    try:
        ax = fig.add_axes([0, 0, 1, 1])
        ax.set_axis_off()
        ax.set_xlim(center[0] - half, center[0] + half)
        ax.set_ylim(center[1] - half, center[1] + half)
        ax.set_aspect("equal")
        # 边线用面的颜色，盖住相邻三角形之间的抗锯齿缝隙
        ax.add_collection(PolyCollection(polys[order], facecolors=colors[order], edgecolors=colors[order], linewidths=0.3, antialiaseds=True))
        fig.canvas.draw()
        pixels = np.asarray(fig.canvas.buffer_rgba())[..., :3]
        mask = pixels.min(axis=2) < 240
        coverage = float(mask.mean())
        if coverage < PREVIEW_MIN_COVERAGE:
            raise CadError(f"{view} 视角渲染出来是空白图（覆盖率 {coverage:.2%}），模型可能不在视野内")
        rows, cols = np.where(mask)
        content = [int(cols.min()), int(rows.min()), int(cols.max()), int(rows.max())]
        fig.savefig(str(target), dpi=PREVIEW_DPI, facecolor="white")
    finally:
        plt.close(fig)
    if not target.exists() or target.stat().st_size == 0:
        raise CadError(f"预览文件没有生成：{target.name}")
    return {"view": view, "path": str(target), "bytes": target.stat().st_size, "width": PREVIEW_SIZE_PX, "height": PREVIEW_SIZE_PX,
            "coverage": round(coverage, 4), "content_bbox_px": content}


def render_preview(workdir: Path, a: dict) -> dict:
    """渲染最终组件的预览图到 <workdir>/previews/<文档>_<视角>.png。

    预览是可随时重新生成的派生文件，每次都覆盖同名文件，不走 overwrite 确认。
    用 matplotlib 的 Agg 后端在 FreeCAD 自带 Python 里出图，不需要 GUI，也不依赖 Blender。
    """
    import matplotlib

    matplotlib.use("Agg")
    doc = open_doc(workdir, a["document"])
    for obj in doc.Objects:
        if obj.TypeId == "Part::FeaturePython" and "HubRadius" in obj.PropertiesList:
            attach_blade_proxy(obj)
    doc.recompute()
    obj = final_component(doc)
    summary = shape_summary(obj.Shape)
    if not summary["valid"] or summary["volume_mm3"] <= 0:
        FreeCAD.closeDocument(doc.Name)
        raise CadError(f"最终组件几何无效，无法渲染预览：{summary}")
    component_name = obj.Label  # 关闭文档后对象会被销毁，先取出名字和网格
    bbox = obj.Shape.BoundBox
    axial = is_axial((bbox.XLength, bbox.YLength, bbox.ZLength))
    vertices, facets = _preview_mesh(obj.Shape)
    FreeCAD.closeDocument(doc.Name)

    triangles = vertices[facets]
    out_dir = workdir / "previews"
    out_dir.mkdir(parents=True, exist_ok=True)
    views = list(dict.fromkeys(a.get("views") or PREVIEW_VIEWS))
    # 头灯跟随相机，每个视角的明暗要单独算
    files = [_render_view(triangles, _shade(triangles, v, axial), v, out_dir / f"{a['document']}_{v}.png", axial) for v in views]
    return {"component": component_name, "facets": int(len(facets)), "axial": axial, "files": files, **summary}


def run_script(workdir: Path, a: dict) -> dict:
    """cad_run_script：执行模型写的建模代码。script_runner 在上一级目录，按需加载，避免循环导入。"""
    parent = str(Path(__file__).resolve().parents[1])
    if parent not in sys.path:
        sys.path.insert(0, parent)
    import script_runner  # noqa: PLC0415

    try:
        return script_runner.run_script(workdir, a)
    except ValueError as exc:  # 参数不合法属于调用方错误，按任务失败处理
        raise CadError(str(exc)) from exc


def measure_image(workdir: Path, a: dict) -> dict:
    """cad_measure_image：从线稿原图量出布局数字。image_measure 在上一级目录，按需加载，原因同 run_script。"""
    parent = str(Path(__file__).resolve().parents[1])
    if parent not in sys.path:
        sys.path.insert(0, parent)
    import image_measure  # noqa: PLC0415

    try:
        return image_measure.run(a)
    except ValueError as exc:
        raise CadError(str(exc)) from exc


HANDLERS = {
    "cad_create_document": create_document,
    "cad_create_primitive": create_primitive,
    "cad_create_sweep": create_sweep,
    "cad_create_blade": create_blade,
    "cad_create_pattern": create_pattern,
    "cad_create_linear_pattern": create_linear_pattern,
    "cad_assemble": assemble,
    "cad_modify_component": modify_component,
    "cad_move_component": move_component,
    "cad_rotate_component": rotate_component,
    "cad_validate": validate,
    "cad_export": export,
    "cad_render_preview": render_preview,
    "cad_run_script": run_script,
    "cad_measure_image": measure_image,
}
