"""结果页清单：把任务的执行进度、校验、导出文件、预览图和自评整理成一个 JSON。

移植自 lib/result.js。与 JS 的差别（文档 6.1、6.6）：
- 清单不再写成文件。build_result 返回 dict，API 直接以 JSON 返回。
  所以没有文件名、没有临时文件、没有“内容没变就不写”的逻辑。
- 文件路径只允许 <fc_dir>/models/ 下的白名单扩展名。fc_dir 是沙箱里的路径（POSIX 风格字符串），
  这里只做字符串检查，不读任何目录。
- 不导入 app.sandbox。JS 的 modelFilePath 在这里重新实现一份。
"""

from __future__ import annotations

import json
import math
import posixpath
import re
from collections.abc import Callable
from typing import Any

from app.contracts import pending_confirmations
from app.services.progress import (
    Derived,
    derive_progress,
    earlier_plans,
    now_ms,
    parse_iso_ms,
    repairs_total,
    review_gate,
)

RESULT_VERSION = 1

EXPORT_EXTS: dict[str, tuple[str, ...]] = {
    "FCStd": (".fcstd",),
    "STEP": (".step", ".stp"),
    "STL": (".stl",),
    "GLB": (".glb",),
}
REIMPORT_COUNTS = (
    "reimport_objects",
    "reimport_solids",
    "reimport_facets",
    "reimport_parts",
    "reimport_open_edges",
    "reimport_nonmanifold_edges",
    "internal_facets_removed",
)
REIMPORT_FLAGS = ("reimport_valid", "reimport_closed")
MAX_GLB_PARTS = 200
MAX_BAD_PARTS = 20
MAX_SCENE_DIMS = 200
MAX_SCENE_RELATIONS = 100
MAX_NOTES = 30
MAX_COMPONENTS = 60

# 规划最长耗时（网络超时、重试、输出校验再来一轮）约 750 秒，再留余量。超过它还没结束，
# 说明进程在规划途中退出了，残留的标记不能让页面一直显示“规划中”
PLANNING_STALE_MS = 14 * 60 * 1000

_DOCUMENT_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")
_LEADING_DOTS = re.compile(r"^\.+")


# ---------------------------------------------------------------- 小工具


def _num(value: Any) -> float | int | None:
    """JS 的 typeof v === 'number' && Number.isFinite(v)。bool 不算数字。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (math.isnan(value) or value in (float("inf"), float("-inf"))):
        return None
    return value


def _text(value: Any, limit: int) -> str | None:
    """字符串截断到 limit；不是字符串返回 None"""
    return value[:limit] if isinstance(value, str) else None


def _or(first: Any, second: Any) -> Any:
    """JS 的 ??"""
    return first if first is not None else second


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _drop_none(data: dict[str, Any]) -> dict[str, Any]:
    """JS 的 undefined 在 JSON 里会被省略。这里对应地去掉值为 None 的键。只用于 JS 里会是 undefined 的字段"""
    return {k: v for k, v in data.items() if v is not None}


def _pick(source: dict[str, Any], keys: tuple[str, ...], check: Callable[[Any], Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in keys:
        value = check(source.get(key))
        if value is not None:
            out[key] = value
    return out


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _bbox(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    x, y, z = _num(value.get("x")), _num(value.get("y")), _num(value.get("z"))
    if x is None or y is None or z is None:
        return None
    return {"x": x, "y": y, "z": z}


# ---------------------------------------------------------------- 路径与文件名


def model_file_path(fc_dir: Any, path: Any, exts: tuple[str, ...] | list[str] | None) -> str | None:
    """path 必须在 <fc_dir>/models/ 之下，且扩展名（小写比较）在 exts 里。否则返回 None。

    路径来自 FreeCAD 任务记录，清单会让浏览器端去读它，所以要核对，防止越界。
    与 lib/freecad-store.js 的 modelFilePath 行为一致（这里不导入 app.sandbox）。
    """
    if not isinstance(fc_dir, str) or not fc_dir or not isinstance(path, str) or not path:
        return None
    if not posixpath.isabs(fc_dir) or not posixpath.isabs(path):
        return None
    base = posixpath.join(posixpath.normpath(fc_dir), "models") + "/"
    full = posixpath.normpath(path)
    if not full.startswith(base):
        return None
    if posixpath.splitext(full)[1].lower() not in (exts or ()):
        return None
    return full


def document_name(job: dict[str, Any]) -> str | None:
    """清单里的文档名：只留安全字符，去掉开头的点，空了就用 model。没有计划时返回 None"""
    steps = _list(_dict(job.get("plan")).get("steps"))
    raw = _dict(_dict(steps[0]).get("arguments")).get("document") if steps else None
    if not isinstance(raw, str):
        return None
    safe = _DOCUMENT_UNSAFE.sub("_", raw)
    safe = _LEADING_DOTS.sub("", safe)[:60]
    return safe or "model"


# ---------------------------------------------------------------- 阶段与规划


def planning_active(job: dict[str, Any]) -> bool:
    since = parse_iso_ms(job.get("planning_since"))
    return since is not None and now_ms() - since < PLANNING_STALE_MS


def stage_of_job(job: dict[str, Any]) -> str:
    """规划之前的阶段：分析图片 -> 等用户确认尺寸 -> 规划。有计划之后阶段就是任务状态本身，客户端按 state 显示"""
    state = job.get("state")
    if state == "FAILED":
        return "failed"
    if planning_active(job):
        return "planning"
    if job.get("plan") is not None and state not in ("CREATED", "ANALYZING", "PLANNING"):
        return "modeling"
    if state in ("CREATED", "ANALYZING"):
        return "analyzing"
    if state == "PLANNING":
        scene = job.get("scene")
        return "ready_to_plan" if scene is not None and not pending_confirmations(scene) else "confirming"
    return "modeling"


# ---------------------------------------------------------------- Scene 摘要


def _notes(value: Any) -> list[str]:
    out = []
    for item in _list(value)[:MAX_NOTES]:
        text = _text(item, 300) or ""
        if text:
            out.append(text)
    return out


def scene_of(job: dict[str, Any]) -> dict[str, Any] | None:
    """Scene 的摘要：尺寸确认页要的数据。只带页面用得到的字段，文本截断"""
    scene = job.get("scene")
    if scene is None:
        return None
    components = []
    for c in _list(_dict(scene).get("components"))[:MAX_COMPONENTS]:
        c = _dict(c)
        entry: dict[str, Any] = {
            "id": _text(c.get("id"), 60) or "",
            "name": _text(c.get("name"), 80) or "",
            "geometry_type": _text(c.get("geometry_type"), 30) or "",
        }
        if _num(c.get("count")) is not None:
            entry["count"] = c["count"]
        if isinstance(c.get("note"), str):
            entry["note"] = _text(c["note"], 200)
        components.append(entry)
    dimensions = [
        {
            "component_id": _text(d.get("component_id"), 60) or "",
            "name": _text(d.get("name"), 80) or "",
            "value": _or(_num(d.get("value")), 0),
            "unit": _text(d.get("unit"), 8) or "",
            "source": _text(d.get("source"), 16) or "",
            "confidence": _or(_num(d.get("confidence")), 0),
        }
        for d in (_dict(x) for x in _list(scene.get("dimensions"))[:MAX_SCENE_DIMS])
    ]
    relations = [
        {
            "type": _text(r.get("type"), 20) or "",
            "from": _text(r.get("from"), 60) or "",
            "to": _text(r.get("to"), 60) or "",
        }
        for r in (_dict(x) for x in _list(scene.get("relations"))[:MAX_SCENE_RELATIONS])
    ]
    return {
        "machine_type": _text(scene.get("machine_type"), 60) or "",
        "components": components,
        "dimensions": dimensions,
        "relations": relations,
        "assumptions": _notes(scene.get("assumptions")),
        "unknowns": _notes(scene.get("unknowns")),
    }


def _part_lookup(job: dict[str, Any]) -> Callable[[str], dict[str, Any]]:
    """FreeCAD 组件名 -> 场景组件（id 和中文名）。依据计划步骤的 component_id。对不上的返回空 dict"""
    names = {
        c.get("id"): c.get("name")
        for c in (_dict(x) for x in _list(_dict(job.get("scene")).get("components")))
    }
    by_target: dict[str, Any] = {}
    for step in _list(_dict(job.get("plan")).get("steps")):
        step = _dict(step)
        args = _dict(step.get("arguments"))
        target = _or(args.get("component_name"), args.get("assembly_name"))
        component_id = step.get("component_id")
        if isinstance(target, str) and isinstance(component_id, str) and component_id in names:
            by_target[target] = component_id

    def lookup(part_name: str) -> dict[str, Any]:
        component_id = by_target.get(part_name)
        if not component_id:
            return {}
        return _drop_none({"component": _text(component_id, 60), "label": _text(names.get(component_id), 80)})

    return lookup


# ---------------------------------------------------------------- 导出与预览


def _exports_of(
    fc_dir: Any,
    record: dict[str, Any] | None,
    label_of: Callable[[str], dict[str, Any]] = lambda _name: {},
) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for f in _list(_dict(_dict(record).get("result")).get("files")):
        f = _dict(f)
        fmt = f.get("format")
        exts = EXPORT_EXTS.get(fmt) if isinstance(fmt, str) else None
        path = model_file_path(fc_dir, f.get("path"), exts) if exts else None
        if path is None:
            continue
        entry: dict[str, Any] = {"format": fmt, "name": posixpath.basename(path), "path": path}
        entry.update(_drop_none({"bytes": _num(f.get("bytes"))}))
        entry.update(_pick(f, REIMPORT_COUNTS, _num))
        entry.update(_pick(f, REIMPORT_FLAGS, _flag))
        # STL 不闭合时，异常边所在的部件名（能确定时才有）
        if isinstance(f.get("reimport_bad_parts"), list):
            names = [_text(n, 64) for n in f["reimport_bad_parts"][:MAX_BAD_PARTS]]
            entry["reimport_bad_parts"] = [n for n in names if n]
        # GLB 按部件导出：带上每个部件的名字、实体数和面片数，客户端据此给部件列表和统计
        if fmt == "GLB" and isinstance(f.get("parts"), list):
            parts = []
            for p in f["parts"][:MAX_GLB_PARTS]:
                if not isinstance(p, dict) or not isinstance(p.get("name"), str):
                    continue
                part: dict[str, Any] = {"name": _text(p["name"], 64)}
                part.update(_drop_none({"solids": _num(p.get("solids")), "facets": _num(p.get("facets"))}))
                part.update(label_of(p["name"]))
                parts.append(part)
            entry["parts"] = parts
        files.append(entry)
    return files


def _previews_of(fc_dir: Any, record: dict[str, Any] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for f in _list(_dict(_dict(record).get("result")).get("files")):
        f = _dict(f)
        path = model_file_path(fc_dir, f.get("path"), (".png",))
        if path is not None and isinstance(f.get("view"), str):
            entry = {"view": f["view"][:20], "path": path}
            entry.update(_drop_none({"width": _num(f.get("width")), "height": _num(f.get("height"))}))
            out.append(entry)
    return out


def _validation_of(row: dict[str, Any] | None, record: dict[str, Any] | None) -> dict[str, Any] | None:
    result = _dict(record).get("result") if record is not None else None
    if row is None or not isinstance(result, dict):
        return None
    failures = _list(result.get("failures"))[:8]
    return _drop_none(
        {
            "stale": row.get("status") == "STALE",
            "passed": result.get("passed") is True,
            "failures": [
                _text(f if isinstance(f, str) else json.dumps(f, ensure_ascii=False), 200) for f in failures
            ],
            "valid": _flag(result.get("valid")),
            "solids": _num(result.get("solids")),
            "volume_mm3": _num(result.get("volume_mm3")),
            "bbox_mm": _bbox(result.get("bbox_mm")),
        }
    )


# ---------------------------------------------------------------- 自评与闸门


def _gate_of(job: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    gate = review_gate(job, rows)
    decision = job.get("review_decision")
    # 决定只对它记录的那一次预览有效：渲染 ID 对不上就不显示
    matches = decision is not None and decision.get("fc_job_id") == gate.render_id
    return {
        "status": gate.status,
        "open": gate.open,
        "decision": (_text(decision.get("decision"), 12) if matches else None),
        "note": (_text(decision.get("note"), 300) or "") if matches else "",
    }


def _review_of(review: dict[str, Any]) -> dict[str, Any]:
    issues = []
    for i in _list(review.get("issues"))[:6]:
        i = _dict(i)
        issues.append(
            {
                "view": _text(i.get("view"), 12) or "",
                "severity": "major" if i.get("severity") == "major" else "minor",
                "description": _text(i.get("description"), 300) or "",
            }
        )
    out: dict[str, Any] = {"matches": review.get("matches") is True}
    out.update(_drop_none({"confidence": _num(review.get("confidence"))}))
    out["issues"] = issues
    return out


# ---------------------------------------------------------------- 清单


def build_result(
    job: dict[str, Any],
    derived: Derived | None,
    records: list[dict[str, Any]],
    fc_dir: Any,
) -> dict[str, Any]:
    """由任务记录和 FreeCAD 任务记录推导出清单。纯函数：同样的输入给出同样的结果。

    derived 是 derive_progress 的结果，records 是 read_records 的结果。
    fc_dir 是沙箱内的 FreeCAD 数据目录，只用来核对文件路径，不读取它。
    没有 result 的记录当作没有数据，不抛错。
    """
    rows = derived.rows if derived is not None else []
    by_id = {r.get("id"): r for r in records if isinstance(r, dict)}

    def row_of(tool: str) -> dict[str, Any] | None:
        return next((r for r in rows if r.get("tool") == tool), None)

    def record_of(row: dict[str, Any] | None) -> dict[str, Any] | None:
        fc_job_id = row.get("fc_job_id") if row is not None else None
        return by_id.get(fc_job_id) if fc_job_id else None

    export_row = row_of("cad_export")
    render_row = row_of("cad_render_preview")
    validate_row = row_of("cad_validate")
    export_record = record_of(export_row)
    render_record = record_of(render_row)
    targets = {}
    for step in _list(_dict(job.get("plan")).get("steps")):
        step = _dict(step)
        args = _dict(step.get("arguments"))
        targets[step.get("step_id")] = _or(
            _or(args.get("component_name"), args.get("assembly_name")), args.get("document")
        )
    required = [r for r in rows if not r.get("optional")]

    # 只带和当前预览对应的自评：模型改过（预览作废）或重新渲染之后，旧自评评的不是当前模型，不能带出
    review = None
    if render_record is not None and render_row is not None and render_row.get("status") == "COMPLETED":
        review = next(
            (r for r in reversed(_list(job.get("reviews"))) if isinstance(r, dict) and r.get("fc_job_id") == render_record.get("id")),
            None,
        )

    scene = _dict(job.get("scene"))
    planning_since = job.get("planning_since") if planning_active(job) else None
    earlier = [
        {
            "plan_id": _text(p.get("plan_id"), 60) or "",
            "repairs": p.get("repairs"),
            "failed_step": _text(p.get("failed_step"), 60),
            "error": _text(p.get("error"), 200),
            "parts": p.get("parts"),
        }
        for p in earlier_plans(job)[-5:]
    ]
    components = []
    for c in _list(scene.get("components"))[:MAX_COMPONENTS]:
        c = _dict(c)
        entry: dict[str, Any] = {
            "id": _text(c.get("id"), 60) or "",
            "name": _text(c.get("name"), 80) or "",
            "geometry_type": _text(c.get("geometry_type"), 30) or "",
        }
        if _num(c.get("count")) is not None:
            entry["count"] = c["count"]
        components.append(entry)

    return {
        "schema": RESULT_VERSION,
        "job_id": job.get("job_id"),
        "document": document_name(job),
        "state": job.get("state"),
        # 规划之前页面显示的阶段，和开始规划的时间（页面自己算已用时）
        "stage": stage_of_job(job),
        "planning_since": planning_since,
        "pending": len(pending_confirmations(job["scene"])) if job.get("scene") is not None else 0,
        "scene": scene_of(job),
        "request": _text(job.get("request"), 200) or "",
        "summary": _text(scene.get("summary"), 240) or "",
        "machine_type": _text(scene.get("machine_type"), 60) or "",
        "error": _text(job.get("error"), 300),
        "steps_total": len(required),
        "steps_completed": sum(1 for r in required if r.get("status") == "COMPLETED"),
        # repairs 是最终计划的修复次数；repairs_total 是整个任务经历的重新规划、累计修复
        "repairs": job.get("repairs") or 0,
        "repairs_total": repairs_total(job),
        "replans": len(_list(job.get("plan_history"))),
        "earlier_plans": earlier,
        "steps": [
            {
                "step_id": r.get("step_id"),
                "tool": r.get("tool"),
                "target": _text(targets.get(r.get("step_id")), 60) or "",
                "status": r.get("status"),
                "attempts": r.get("attempts"),
                "optional": r.get("optional"),
                "error": (_text(r.get("error"), 200) or "") if r.get("status") == "FAILED" else "",
            }
            for r in rows
        ],
        "validation": _validation_of(validate_row, record_of(validate_row)),
        "exports": {
            "stale": export_row is not None and export_row.get("status") == "STALE",
            "rev": export_record.get("id") if export_record is not None else None,
            "files": _exports_of(fc_dir, export_record, _part_lookup(job)),
        },
        "previews": {
            "stale": render_row is not None and render_row.get("status") == "STALE",
            "rev": render_record.get("id") if render_record is not None else None,
            "files": _previews_of(fc_dir, render_record),
        },
        # 预览自评闸门：REVIEWING 时页面要告诉用户在等什么。off 表示这个任务没有启用闸门（旧任务）
        "gate": _gate_of(job, rows),
        # 需求里做不到或只能近似的部分（Scene 的 limitations），页面上提示用户
        "limitations": [t for t in (_text(x, 300) or "" for x in _list(scene.get("limitations"))[:10]) if t],
        "review": _review_of(review) if review is not None else None,
        "components": components,
    }


def save_stage_result(job: dict[str, Any]) -> dict[str, Any]:
    """规划之前（或刚规划完、还没有任何 FreeCAD 任务）的清单。

    对应 lib/result.js 的 saveStageResult（去掉 dataDir）。不写文件：返回清单 dict，由 API 直接提供（文档 6.1、6.6）。
    """
    plan = job.get("plan")
    derived = derive_progress(plan, []) if plan else Derived(rows=[], extra=[], warnings=[], last_change_ms=0.0)
    return save_result(None, job, derived, [])


def save_result(
    fc_dir: Any,
    job: dict[str, Any],
    derived: Derived | None,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """清单。对应 lib/result.js 的 saveResult（去掉 dataDir），参数顺序与 JS 一致。

    JS 版把清单写进文件，内容没变就跳过写入。这里不写文件，每次调用返回新的 dict。
    """
    return build_result(job, derived, records, fc_dir)
