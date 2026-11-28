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
from pathlib import Path
from typing import Any

import FreeCAD
import Part
from FreeCAD import Placement, Rotation, Vector

sys.path.insert(0, str(Path(__file__).parent))
from blade import make_blade_shape  # noqa: E402
import glb  # noqa: E402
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


def shape_summary(shape) -> dict[str, Any]:
    bb = shape.BoundBox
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
    obj.Placement = Placement(Vector(pos.get("x", 0), pos.get("y", 0), pos.get("z", 0)), Rotation())
    recompute_checked(doc)
    summary = shape_summary(obj.Shape)
    if not summary["valid"] or summary["solids"] != 1:
        raise CadError(f"{a['component_name']} 几何无效：{summary}")
    set_final(doc, obj)
    save_doc(doc, workdir, a["document"])
    return {"component": a["component_name"], "type": kind, **summary}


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
    length = source.Shape.BoundBox.ZLength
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
    bb = obj.Shape.BoundBox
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


def modify_component(workdir: Path, a: dict) -> dict:
    doc = open_doc(workdir, a["document"])
    for obj in doc.Objects:
        if obj.TypeId == "Part::FeaturePython" and "HubRadius" in obj.PropertiesList:
            attach_blade_proxy(obj)
    name = a["component_name"]
    changed: dict[str, float] = {}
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
        obj = get_obj(doc, name)
        for key, value in a["parameters"].items():
            if key not in obj.PropertiesList:
                raise CadError(f"组件 {name} 没有参数 {key}")
            if obj.getTypeIdOfProperty(key) == "App::PropertyInteger":
                if int(value) != value:
                    raise CadError(f"参数 {key} 必须是整数")
                value = int(value)
            if any(e[0] == key for e in obj.ExpressionEngine):
                raise CadError(f"{name}.{key} 由全局参数驱动，请改 Params 里对应的参数")
            setattr(obj, key, value)
            changed[key] = value
    recompute_checked(doc)
    final = final_component(doc)
    summary = shape_summary(final.Shape)
    if not summary["valid"]:
        raise CadError(f"修改后几何无效：{summary}，原文件未被覆盖")
    final_name = final.Label
    save_doc(doc, workdir, a["document"])
    return {"changed": changed, "final_component": final_name, **summary}


MAX_WITHIN_FAILURES = 8


def _within_failures(doc, spec: dict, tol: float) -> list[str]:
    """包含关系：components 的包围盒必须落在 container（合并包围盒）里，每个方向的容差是容器尺寸乘 tol。

    错误信息写出实际范围和容器范围，修复方案可以直接据此算出要移动多少。
    """
    box = None
    for name in spec["container"]:
        bb = FreeCAD.BoundBox(get_obj(doc, name).Shape.BoundBox)
        if box is None:
            box = bb
        else:
            box.add(bb)
    slack = {"X": box.XLength * tol, "Y": box.YLength * tol, "Z": box.ZLength * tol}
    lows = {"X": box.XMin, "Y": box.YMin, "Z": box.ZMin}
    highs = {"X": box.XMax, "Y": box.YMax, "Z": box.ZMax}
    container = "、".join(spec["container"])
    failures: list[str] = []
    outside = 0
    for name in spec["components"]:
        bb = get_obj(doc, name).Shape.BoundBox
        mins, maxs = {"X": bb.XMin, "Y": bb.YMin, "Z": bb.ZMin}, {"X": bb.XMax, "Y": bb.YMax, "Z": bb.ZMax}
        bad = [ax for ax in "XYZ" if mins[ax] < lows[ax] - slack[ax] or maxs[ax] > highs[ax] + slack[ax]]
        if not bad:
            continue
        outside += 1
        if len(failures) < MAX_WITHIN_FAILURES:
            detail = "；".join(f"{ax} 方向 [{mins[ax]:g}, {maxs[ax]:g}] 超出 [{lows[ax]:g}, {highs[ax]:g}]" for ax in bad)
            failures.append(f"{name} 在 {container} 之外：{detail}（单位 mm）")
    if outside > len(failures):
        failures.append(f"另有 {outside - len(failures)} 个部件也在 {container} 之外")
    return failures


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
        failures.append(f"实体数量 {summary['solids']}，期望 {a['expect_solids']}")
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


HANDLERS = {
    "cad_create_document": create_document,
    "cad_create_primitive": create_primitive,
    "cad_create_blade": create_blade,
    "cad_create_pattern": create_pattern,
    "cad_create_linear_pattern": create_linear_pattern,
    "cad_assemble": assemble,
    "cad_modify_component": modify_component,
    "cad_move_component": move_component,
    "cad_validate": validate,
    "cad_export": export,
    "cad_render_preview": render_preview,
}
