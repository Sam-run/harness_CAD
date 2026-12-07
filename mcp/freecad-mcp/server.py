"""FreeCAD MCP Server（stdio）。

只暴露 contracts/cad-tools.json 里登记的结构化工具，没有任何"执行任意 Python"的接口。
每个建模工具校验参数后把任务放进队列并立即返回 job_id 和状态；调用方用 cad_get_job 轮询到
COMPLETED 或 FAILED。"已提交"不是"已成功"，返回里写明这一点。

环境变量（均可选）：
    AICAD_DATA_DIR    数据根目录，默认 <项目>/data/freecad；模型文件放在其下 models/
    AICAD_FREECADCMD  freecadcmd 路径，默认 /Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd
    AICAD_JOB_TIMEOUT 单个任务的超时秒数，默认 600
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.fastmcp import FastMCP  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from freecad_mcp.executor import Executor  # noqa: E402
from freecad_mcp.identity import register as register_instance, unregister as unregister_instance  # noqa: E402
from freecad_mcp.jobs import JobStore, JobStoreError  # noqa: E402
from freecad_mcp.schemas import MAX_BATCH_STEPS, TOOL_MODELS  # noqa: E402

PROJECT = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.environ.get("AICAD_DATA_DIR") or PROJECT / "data" / "freecad").resolve()
TIMEOUT_S = float(os.environ.get("AICAD_JOB_TIMEOUT") or 600)

store = JobStore(DATA_DIR / "jobs")
executor = Executor(store, DATA_DIR / "models", timeout_s=TIMEOUT_S)

mcp = FastMCP(
    "freecad",
    instructions=(
        "FreeCAD 建模工具。所有长度单位 mm，角度为度，Z 轴为旋转轴。"
        "每个建模工具只提交任务并返回 job_id，必须用 cad_get_job 查询到 COMPLETED 才算成功；FAILED 时读 error。"
    ),
)


def _validation_message(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:8]:
        where = ".".join(str(x) for x in err["loc"]) or "参数"
        parts.append(f"{where}：{err['msg']}")
    return "；".join(parts)


def _submit(tool: str, arguments: dict[str, Any]) -> str:
    """校验入参并入队。参数不合格时直接返回错误，不创建任务。"""
    model = TOOL_MODELS[tool]
    try:
        clean = model(**arguments).model_dump(exclude_none=True)
    except ValidationError as exc:
        return json.dumps({"ok": False, "error": f"参数不合格：{_validation_message(exc)}"}, ensure_ascii=False)
    job = store.submit(tool, clean)
    executor.notify()
    return json.dumps(
        {
            "ok": True,
            "job_id": job["job_id"],
            "state": "QUEUED",
            "note": "任务已提交，尚未执行。用 cad_get_job 查询，状态为 COMPLETED 才表示建模成功",
        },
        ensure_ascii=False,
    )


@mcp.tool()
def cad_create_document(document: str, parameters: dict[str, float] | None = None, overwrite: bool = False) -> str:
    """创建 CAD 文档（FCStd），并把全局参数写入 Params 表格。必须是建模的第一步。文件已存在时需要用户确认后带 overwrite=true。"""
    return _submit("cad_create_document", {"document": document, "parameters": parameters, "overwrite": overwrite})


@mcp.tool()
def cad_create_primitive(
    document: str,
    component_name: str,
    primitive_type: str,
    parameters: dict[str, float],
    position: dict[str, float] | None = None,
    rotation: dict[str, float] | None = None,
) -> str:
    """创建基础几何体。cylinder: radius,height；box: length,width,height；sphere: radius；cone: radius1,radius2,height；tube: outer_radius,inner_radius,height，tube 可选 open_angle_deg（扇形窗口角度，0 到 300，窗口朝 -Y，用来露出内部）。position 是底面中心（mm），默认轴线沿 Z。rotation 是绕世界 X、Y、Z 轴的旋转角（度，先 X 再 Y 后 Z，中心是 position），用来让圆柱、圆锥倾斜或横放：圆柱默认指向 +Z，{x: 90} 指向 -Y，{y: 90} 指向 +X，{x: -90} 指向 +Y。"""
    return _submit(
        "cad_create_primitive",
        {"document": document, "component_name": component_name, "primitive_type": primitive_type, "parameters": parameters, "position": position, "rotation": rotation},
    )


@mcp.tool()
def cad_create_sweep(
    document: str,
    component_name: str,
    path: list[dict[str, float]],
    width: float,
    thickness: float,
    profile: str | None = None,
    end_width: float | None = None,
    end_thickness: float | None = None,
    corner_radius: float | None = None,
    thickness_direction: dict[str, float] | None = None,
) -> str:
    """沿一条光滑路径扫掠出弯曲的实体（弯曲的耳挂、拱形把手、弯管）。path 是依次经过的点 [{x,y,z}, ...]（2 个点是直线，3 个及以上是光滑样条），截面垂直于路径，宽 width 在转弯所在的平面内，厚 thickness 垂直于它（thickness_direction，默认 Y，路径画在 XZ 平面时用默认值）。end_width、end_thickness 让截面从起点到终点渐变。profile 是 ellipse（默认）或 rect（rect 可用 corner_radius 倒圆角）。路径太弯、自相交或截面比弯曲半径大时失败，错误里有位置。"""
    return _submit(
        "cad_create_sweep",
        {
            "document": document, "component_name": component_name, "path": path, "width": width, "thickness": thickness,
            "profile": profile, "end_width": end_width, "end_thickness": end_thickness, "corner_radius": corner_radius,
            "thickness_direction": thickness_direction,
        },
    )


@mcp.tool()
def cad_create_blade(
    document: str,
    component_name: str,
    hub_radius: float,
    tip_radius: float,
    root_chord: float,
    tip_chord: float,
    thickness_ratio: float,
    twist_deg: float,
    sections: int | None = None,
    overlap_into_hub: float | None = None,
) -> str:
    """创建一片扭转叶片：多个翼型截面沿径向放样，叶根在 hub_radius，叶尖在 tip_radius，twist_deg 为根到尖的总扭转角。"""
    args = {
        "document": document, "component_name": component_name, "hub_radius": hub_radius, "tip_radius": tip_radius,
        "root_chord": root_chord, "tip_chord": tip_chord, "thickness_ratio": thickness_ratio, "twist_deg": twist_deg,
        "sections": sections, "overlap_into_hub": overlap_into_hub,
    }
    return _submit("cad_create_blade", args)


@mcp.tool()
def cad_create_linear_pattern(document: str, source_component: str, count: int, spacing_mm: float, component_name: str | None = None) -> str:
    """把一个组件沿 Z 轴等间距重复排列（线性阵列）。spacing_mm 是相邻两份的间距（起点到起点，负值向 -Z）。形状不同的部件不能用它。"""
    return _submit("cad_create_linear_pattern", {"document": document, "source_component": source_component, "count": count, "spacing_mm": spacing_mm, "component_name": component_name})


@mcp.tool()
def cad_create_pattern(document: str, source_component: str, count: int, component_name: str | None = None, angle_deg: float | None = None) -> str:
    """把一个组件绕 Z 轴做圆周阵列。angle_deg 默认 360。"""
    return _submit("cad_create_pattern", {"document": document, "source_component": source_component, "count": count, "component_name": component_name, "angle_deg": angle_deg})


@mcp.tool()
def cad_assemble(document: str, assembly_name: str, components: list[str], mode: str | None = None) -> str:
    """把多个组件装配为一个装配体。mode: fuse（默认，融合为单一实体）或 compound（保持独立）。"""
    return _submit("cad_assemble", {"document": document, "assembly_name": assembly_name, "components": components, "mode": mode})


@mcp.tool()
def cad_modify_component(document: str, component_name: str, parameters: dict[str, float]) -> str:
    """修改组件参数并重新计算。component_name 为 Params 时修改全局参数（如 blade_count），否则 parameters 的键是组件上的属性名
    （叶片的叶尖半径是 TipRadius，不是创建时的 tip_radius；属性名不对时错误里会列出可写的属性）。
    全局参数只有被组件属性引用时几何才会变：返回的 bindings 是每个参数驱动了哪些属性，unbound 非空说明值已写入表格但几何没有更新，
    geometry_changed 是修改前后最终组件的实际对比。修改失败不会覆盖原文件。"""
    return _submit("cad_modify_component", {"document": document, "component_name": component_name, "parameters": parameters})


@mcp.tool()
def cad_move_component(document: str, component_names: list[str], offset: dict[str, float]) -> str:
    """把已建好的组件整体平移（相对位移 mm，offset 的 x、y、z 没写的为 0）。用于修正布局。阵列填阵列结果名，不要同时填阵列和它的源组件。"""
    return _submit("cad_move_component", {"document": document, "component_names": component_names, "offset": offset})


@mcp.tool()
def cad_rotate_component(document: str, component_names: list[str], rotation: dict[str, float], pivot: dict[str, float] | None = None) -> str:
    """把已建好的组件整体旋转（度，绕世界 X、Y、Z 轴，先 X 再 Y 后 Z，叠加在组件已有的朝向上），pivot 是旋转中心 mm（默认世界原点）。用于摆放朝向、做左右镜像。阵列填阵列结果名，不要同时填阵列和它的源组件。"""
    return _submit("cad_rotate_component", {"document": document, "component_names": component_names, "rotation": rotation, "pivot": pivot})


@mcp.tool()
def cad_validate(
    document: str,
    component_name: str | None = None,
    expect_solids: int | None = None,
    expect_bbox_diameter_mm: float | None = None,
    bbox_tolerance_ratio: float | None = None,
    expect_length_mm: float | None = None,
    expect_within: dict[str, list[str]] | None = None,
    expect_part_solids: dict[str, int] | None = None,
) -> str:
    """几何质量检查：Shape 有效性、实体数量、体积、包围盒（外径、轴向总长 expect_length_mm），并与期望值对账；
    expect_within 核对 components 是否都落在 container 里面：容器是管体（含开窗的）时，轴向落在容器的轴向范围内、径向不超过内壁半径；
    容器没有内壁时核对包围盒。不符合期望时任务为 FAILED。
    expect_part_solids（部件名 -> 计划的实体数）由计划给出，原样传入：实体数不符时，错误里按部件列出实际值和计划值，不影响通过与否。"""
    args = {
        "document": document, "component_name": component_name, "expect_solids": expect_solids,
        "expect_bbox_diameter_mm": expect_bbox_diameter_mm, "bbox_tolerance_ratio": bbox_tolerance_ratio,
        "expect_length_mm": expect_length_mm, "expect_within": expect_within, "expect_part_solids": expect_part_solids,
    }
    return _submit("cad_validate", args)


@mcp.tool()
def cad_export(document: str, formats: list[str], component_name: str | None = None, overwrite: bool = False) -> str:
    """导出模型（FCStd、STEP、STL、GLB）并检查文件存在、可读、可重新导入。GLB 按部件导出，每个部件一个节点。文件已存在时需要用户确认后带 overwrite=true。"""
    return _submit("cad_export", {"document": document, "formats": formats, "component_name": component_name, "overwrite": overwrite})


@mcp.tool()
def cad_render_preview(document: str, views: list[str] | None = None) -> str:
    """渲染最终组件的预览图（PNG，iso、front、side、top，默认全部）。同名文件直接覆盖。渲染完成后可调用 cad_review_preview 让 Kimi 检查。"""
    return _submit("cad_render_preview", {"document": document, "views": views})


@mcp.tool()
def cad_run_steps(steps: list[dict[str, Any]]) -> str:
    """按顺序一次提交多个建模步骤，每项是 {"tool": 工具名, "arguments": 该工具的参数}。每一步仍是独立的 FreeCAD 任务，返回每步的 job_id。
    某一步失败时，同一批里后面还在排队的步骤会被取消（CANCELLED）。整批在提交前逐项校验，有一项不合格就整批不提交。不能嵌套本工具。"""
    if len(steps) > MAX_BATCH_STEPS:
        return json.dumps({"ok": False, "error": f"一批最多 {MAX_BATCH_STEPS} 步，实际 {len(steps)} 步，请分批提交"}, ensure_ascii=False)
    try:
        batch = TOOL_MODELS["cad_run_steps"](steps=steps)
    except ValidationError as exc:
        return json.dumps({"ok": False, "error": f"参数不合格：{_validation_message(exc)}"}, ensure_ascii=False)
    clean: list[tuple[str, dict[str, Any]]] = []
    for i, step in enumerate(batch.steps, start=1):
        try:
            clean.append((step.tool, TOOL_MODELS[step.tool](**step.arguments).model_dump(exclude_none=True)))
        except ValidationError as exc:
            return json.dumps({"ok": False, "error": f"第 {i} 步（{step.tool}）参数不合格：{_validation_message(exc)}。整批都没有提交"}, ensure_ascii=False)
    batch_id, jobs = store.submit_batch(clean)
    executor.notify()
    return json.dumps(
        {
            "ok": True,
            "batch_id": batch_id,
            "jobs": [{"step": i, "tool": j["tool"], "job_id": j["job_id"]} for i, j in enumerate(jobs, start=1)],
            "note": f"{len(jobs)} 个步骤已按顺序提交，尚未执行。用 cad_job_status 看进度；某一步失败时后面的会变成 CANCELLED",
        },
        ensure_ascii=False,
    )


@mcp.tool()
def cad_get_job(job_id: str) -> str:
    """查询任务状态和结果。state 为 QUEUED、RUNNING、COMPLETED、FAILED 或 CANCELLED（批量里前面的步骤失败，没有执行）；FAILED 时 error 给出原因，log 给出执行日志末尾。"""
    try:
        job = store.get(job_id)
    except JobStoreError as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
    out: dict[str, Any] = {"ok": True, **job}
    if job["state"] == "FAILED":
        out["log"] = store.read_log(job_id)
    if job["state"] in ("QUEUED", "RUNNING"):
        out["note"] = "尚未完成，请稍后再查询"
    return json.dumps(out, ensure_ascii=False)


def main() -> None:
    if not executor.available():
        print(f"警告：找不到 FreeCAD（{executor.freecadcmd}），建模任务会失败。可设置 AICAD_FREECADCMD", file=sys.stderr)
    # 登记自己实际使用的数据目录，Node 侧据此确认读的是同一个目录。登记失败不影响建模，但 Node 会提示看不到进度
    try:
        register_instance(DATA_DIR)
    except OSError as exc:
        print(f"警告：无法登记数据目录 {DATA_DIR}：{exc}。Node 侧将无法确认进度来源", file=sys.stderr)
    executor.start()
    try:
        mcp.run(transport="stdio")
    finally:
        executor.stop()
        unregister_instance(DATA_DIR)


if __name__ == "__main__":
    main()
