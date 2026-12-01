"""结果页清单（build_result）：进度、校验、导出、预览、自评、闸门，以及路径白名单。

移植自 tests/js/result.test.js，并把 gate.test.js 的清单用例和 replan.test.js 的清单用例并入。

与 JS 版的差别：清单是 dict，由 API 直接返回，不写文件。所以文件名、时间戳、内容没变不重写之类的用例不在这里：
- 文件名（resultFile、result_stem 的安全检查）已不存在，清单没有路径。
- 清单不写文件，所以“同样的状态得到同样的文本”由 build_result 的纯函数性质保证，测试只检查两次调用结果相同。
"""

from __future__ import annotations

import asyncio
import copy
import functools
import json
import time
from datetime import datetime, timezone
from typing import Any

from app.services.jobs import MemoryJobRepository, create_job, load_job, update_job
from app.services.progress import Derived, derive_progress, sync_job
from app.services.result import (
    RESULT_VERSION,
    build_result,
    model_file_path,
    save_result,
    save_stage_result,
    stage_of_job,
)


def arun(fn):
    """把 async 测试函数包成同步测试：每个用例一个事件循环。"""

    @functools.wraps(fn)
    def wrapper():
        return asyncio.run(fn())

    return wrapper

DOC = "FanRotor"
FAN_REQUEST = "根据图片创建一个轴流风扇转子"
FC_DIR = "/data/fc"
MODELS = f"{FC_DIR}/models"

GOOD_SCENE: dict[str, Any] = {
    "machine_type": "axial_fan_rotor",
    "components": [
        {"id": "Hub", "name": "轮毂", "geometry_type": "cylinder"},
        {"id": "Shaft", "name": "主轴", "geometry_type": "cylinder"},
        {"id": "Blade", "name": "叶片", "geometry_type": "blade", "count": 24},
    ],
    "dimensions": [
        {"component_id": "assembly", "name": "fan_diameter", "value": 1800, "unit": "mm", "source": "user_input", "confidence": 1},
        {"component_id": "Hub", "name": "diameter", "value": 500, "unit": "mm", "source": "user_input", "confidence": 1},
        {"component_id": "Shaft", "name": "diameter", "value": 120, "unit": "mm", "source": "estimated", "confidence": 0.4},
    ],
    "relations": [{"type": "coaxial", "from": "Hub", "to": "Shaft"}],
    "assumptions": ["主轴直径按轮毂比例估算"],
    "unknowns": ["叶片弦长"],
}

PLAN: dict[str, Any] = {
    "plan_id": "fan-1",
    "steps": [
        {"step_id": "s1", "tool": "cad_create_document", "arguments": {"document": DOC}},
        {
            "step_id": "s2",
            "tool": "cad_create_primitive",
            "arguments": {"document": DOC, "component_name": "Hub", "primitive_type": "cylinder", "parameters": {"radius": 250, "height": 120}},
            "depends_on": ["s1"],
        },
        {"step_id": "s3", "tool": "cad_validate", "arguments": {"document": DOC, "expect_solids": 1, "expect_bbox_diameter_mm": 500}, "depends_on": ["s2"]},
        {"step_id": "s4", "tool": "cad_export", "arguments": {"document": DOC, "formats": ["FCStd", "STEP", "STL"]}, "depends_on": ["s3"]},
        {"step_id": "s5", "tool": "cad_render_preview", "arguments": {"document": DOC}, "depends_on": ["s4"]},
    ],
}
VALIDATE_RESULT = {"passed": True, "failures": [], "valid": True, "solids": 139, "volume_mm3": 1.5e8, "bbox_mm": {"x": 700, "y": 700, "z": 2225}}
GOOD_REVIEW = {"matches": True, "confidence": 0.8, "observations": ["一个轮毂"], "issues": []}
BAD_REVIEW = {
    "matches": False,
    "confidence": 0.9,
    "observations": ["机匣挡住了内部"],
    "issues": [{"view": "all", "severity": "major", "description": "机匣完全封闭，看不到内部结构"}],
}


def iso_ms(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def export_result(models: str = MODELS) -> dict[str, Any]:
    return {
        "files": [
            {"format": "FCStd", "path": f"{models}/exports/{DOC}.FCStd", "bytes": 117011, "reimport_objects": 19},
            {"format": "STEP", "path": f"{models}/exports/{DOC}.step", "bytes": 12035654, "reimport_solids": 139, "reimport_valid": True},
            {"format": "STL", "path": f"{models}/exports/{DOC}.stl", "bytes": 1253184, "reimport_facets": 25062, "reimport_closed": True},
        ]
    }


def render_result(models: str = MODELS) -> dict[str, Any]:
    return {
        "files": [
            {"view": view, "path": f"{models}/previews/{DOC}_{view}.png", "bytes": 100, "width": 640, "height": 640}
            for view in ("iso", "front")
        ]
    }


class FakeReader:
    """假的 FreeCAD 任务存储，只为 derive_progress 准备记录。时间是毫秒。"""

    def __init__(self) -> None:
        self.clock = time.time()
        self.records: list[dict[str, Any]] = []
        self.count = 0

    def _add(self, state: str, tool: str, args: dict[str, Any], result: Any = None, error: str | None = None) -> str:
        self.clock += 1
        self.count += 1
        record_id = f"fc-{self.count:012x}"
        self.records.append(
            {
                "id": record_id,
                "tool": tool,
                "state": state,
                "arguments": copy.deepcopy(args),
                "result": result,
                "error": error,
                "submitted_ms": self.clock * 1000,
                "started_ms": self.clock * 1000,
                "finished_ms": (self.clock + 0.5) * 1000,
            }
        )
        return record_id

    def done(self, tool: str, args: dict[str, Any], result: Any = None) -> str:
        return self._add("COMPLETED", tool, args, result or {})

    def fail(self, tool: str, args: dict[str, Any], error: str) -> str:
        return self._add("FAILED", tool, args, None, error)

    async def read_records(self, since_ms: float = 0) -> list[dict[str, Any]]:
        found = [dict(r) for r in self.records if r["submitted_ms"] >= since_ms]
        return sorted(found, key=lambda r: r["submitted_ms"])

    async def verify_dir(self) -> dict[str, Any]:
        return {"ok": True, "reason": "ok", "message": "", "detail": {}}


async def setup(plan: dict[str, Any] = PLAN) -> tuple[MemoryJobRepository, FakeReader, str]:
    repo = MemoryJobRepository()
    fc = FakeReader()
    job = await create_job(repo, request=FAN_REQUEST)
    job_id = job["job_id"]
    await update_job(repo, job_id, {}, state="ANALYZING")
    await update_job(repo, job_id, {"scene": copy.deepcopy(GOOD_SCENE)}, state="PLANNING")
    await update_job(
        repo,
        job_id,
        {"plan": copy.deepcopy(plan), "plan_at": iso_ms(fc.clock * 1000 - 5000)},
        state="MODELING",
    )
    return repo, fc, job_id


async def manifest(repo: MemoryJobRepository, fc: FakeReader, job_id: str) -> dict[str, Any]:
    """先同步任务（与 API 的读取路径一致），再建清单。结果经过 JSON 往返，形状与 API 返回的一致。"""
    synced = await sync_job(repo, fc, job_id)
    result = build_result(synced.job, synced.derived, synced.records or [], FC_DIR)
    return json.loads(json.dumps(result))


async def set_job(repo: MemoryJobRepository, job_id: str, patch: dict[str, Any], state: str | None = None) -> None:
    if state is None:
        await update_job(repo, job_id, patch)
    else:
        await update_job(repo, job_id, patch, state=state)


# ---------------------------------------------------------------- 进度与阶段


@arun
async def test_建模中_清单只有步骤进度_没有校验文件和预览():
    repo, fc, job_id = await setup()
    fc.done(PLAN["steps"][0]["tool"], PLAN["steps"][0]["arguments"])
    m = await manifest(repo, fc, job_id)
    assert m["schema"] == RESULT_VERSION
    assert m["document"] == DOC
    assert m["state"] == "MODELING"
    assert m["steps_completed"] == 1
    assert m["steps_total"] == 4
    assert [s["status"] for s in m["steps"]] == ["COMPLETED", "PENDING", "PENDING", "PENDING", "PENDING"]
    assert m["steps"][1]["target"] == "Hub"
    assert m["validation"] is None
    assert m["exports"] == {"stale": False, "rev": None, "files": []}
    assert m["previews"] == {"stale": False, "rev": None, "files": []}
    assert m["review"] is None
    assert [c["id"] for c in m["components"]] == ["Hub", "Shaft", "Blade"]


@arun
async def test_全部完成_带上校验数字_导出文件和预览图_路径都在models下():
    repo, fc, job_id = await setup()
    for step in PLAN["steps"][:2]:
        fc.done(step["tool"], step["arguments"])
    fc.done("cad_validate", PLAN["steps"][2]["arguments"], VALIDATE_RESULT)
    fc.done("cad_export", PLAN["steps"][3]["arguments"], export_result())
    fc.done("cad_render_preview", PLAN["steps"][4]["arguments"], render_result())
    m = await manifest(repo, fc, job_id)
    assert m["state"] == "COMPLETED"
    assert m["steps_completed"] == 4
    assert m["validation"] == {
        "stale": False,
        "passed": True,
        "failures": [],
        "valid": True,
        "solids": 139,
        "volume_mm3": 1.5e8,
        "bbox_mm": {"x": 700, "y": 700, "z": 2225},
    }
    assert [(f["format"], f["name"]) for f in m["exports"]["files"]] == [
        ("FCStd", f"{DOC}.FCStd"),
        ("STEP", f"{DOC}.step"),
        ("STL", f"{DOC}.stl"),
    ]
    stl = next(f for f in m["exports"]["files"] if f["format"] == "STL")
    assert stl["reimport_facets"] == 25062
    assert stl["reimport_closed"] is True
    assert next(f for f in m["exports"]["files"] if f["format"] == "STEP")["reimport_solids"] == 139
    assert [f["view"] for f in m["previews"]["files"]] == ["iso", "front"]
    for f in [*m["exports"]["files"], *m["previews"]["files"]]:
        assert f["path"].startswith(f"{MODELS}/"), f["path"]


@arun
async def test_STL不闭合_带上异常边数_被去掉的内部面片数和部件名():
    repo, fc, job_id = await setup()
    fc.done(PLAN["steps"][0]["tool"], PLAN["steps"][0]["arguments"])
    fc.done(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"])
    fc.done("cad_validate", PLAN["steps"][2]["arguments"], VALIDATE_RESULT)
    stl = {"format": "STL", "path": f"{MODELS}/exports/{DOC}.stl", "bytes": 5000, "reimport_facets": 100}
    fc.done("cad_export", PLAN["steps"][3]["arguments"], {"files": [{**stl, "reimport_closed": False, "reimport_nonmanifold_edges": 450, "reimport_open_edges": 0, "reimport_bad_parts": ["CasingSegments", 7, ""], "internal_facets_removed": 0}]})
    bad = (await manifest(repo, fc, job_id))["exports"]["files"][0]
    assert bad["reimport_closed"] is False
    assert bad["reimport_nonmanifold_edges"] == 450
    assert bad["reimport_open_edges"] == 0
    assert bad["reimport_bad_parts"] == ["CasingSegments"]

    fc.done("cad_export", {**PLAN["steps"][3]["arguments"], "overwrite": True}, {"files": [{**stl, "reimport_closed": True, "internal_facets_removed": 448}]})
    ok = (await manifest(repo, fc, job_id))["exports"]["files"][0]
    assert ok["internal_facets_removed"] == 448
    for key in ("reimport_bad_parts", "reimport_nonmanifold_edges", "reimport_open_edges"):
        assert key not in ok


@arun
async def test_GLB导出_带上部件清单_不是GLB的记录不带parts():
    repo, fc, job_id = await setup()
    fc.done(PLAN["steps"][0]["tool"], PLAN["steps"][0]["arguments"])
    fc.done(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"])
    fc.done("cad_validate", PLAN["steps"][2]["arguments"], VALIDATE_RESULT)
    glb = {
        "format": "GLB",
        "path": f"{MODELS}/exports/{DOC}.glb",
        "bytes": 312084,
        "reimport_parts": 2,
        "reimport_facets": 1108,
        "parts": [
            {"name": "Hub", "solids": 1, "facets": 108},
            {"name": "BladeArray", "solids": 24, "facets": 1000},
            None,
            {"name": 7},
        ],
    }
    stl = {"format": "STL", "path": f"{MODELS}/exports/{DOC}.stl", "bytes": 5, "parts": [{"name": "X"}]}
    fc.done("cad_export", PLAN["steps"][3]["arguments"], {"files": [stl, glb]})
    exports = (await manifest(repo, fc, job_id))["exports"]
    g = next(f for f in exports["files"] if f["format"] == "GLB")
    assert g["name"] == f"{DOC}.glb"
    assert g["reimport_parts"] == 2
    assert g["parts"] == [{"name": "Hub", "solids": 1, "facets": 108}, {"name": "BladeArray", "solids": 24, "facets": 1000}]
    assert "parts" not in next(f for f in exports["files"] if f["format"] == "STL")


@arun
async def test_GLB部件对应到场景组件_对不上的不带():
    plan = copy.deepcopy(PLAN)
    plan["steps"][1]["component_id"] = "Hub"  # 计划步骤写明了它创建的场景组件
    repo, fc, job_id = await setup(plan)
    fc.done(plan["steps"][0]["tool"], plan["steps"][0]["arguments"])
    fc.done(plan["steps"][1]["tool"], plan["steps"][1]["arguments"])
    fc.done("cad_validate", plan["steps"][2]["arguments"], VALIDATE_RESULT)
    fc.done(
        "cad_export",
        plan["steps"][3]["arguments"],
        {
            "files": [
                {
                    "format": "GLB",
                    "path": f"{MODELS}/exports/{DOC}.glb",
                    "bytes": 9,
                    "parts": [{"name": "Hub", "solids": 1, "facets": 5}, {"name": "Mystery", "solids": 1, "facets": 5}],
                }
            ]
        },
    )
    g = (await manifest(repo, fc, job_id))["exports"]["files"][0]
    assert g["parts"][0] == {"name": "Hub", "solids": 1, "facets": 5, "component": "Hub", "label": "轮毂"}
    assert g["parts"][1] == {"name": "Mystery", "solids": 1, "facets": 5}


@arun
async def test_GLB的扩展名白名单_只认glb_目录外和别的扩展名不进清单():
    repo, fc, job_id = await setup()
    fc.done(PLAN["steps"][0]["tool"], PLAN["steps"][0]["arguments"])
    fc.done(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"])
    fc.done("cad_validate", PLAN["steps"][2]["arguments"], VALIDATE_RESULT)
    fc.done(
        "cad_export",
        PLAN["steps"][3]["arguments"],
        {
            "files": [
                {"format": "GLB", "path": f"{MODELS}/exports/a.gltf", "bytes": 1},
                {"format": "GLB", "path": "/tmp/outside.glb", "bytes": 1},
                {"format": "GLB", "path": f"{MODELS}/exports/ok.GLB", "bytes": 1},
            ]
        },
    )
    assert [f["name"] for f in (await manifest(repo, fc, job_id))["exports"]["files"]] == ["ok.GLB"]


@arun
async def test_路径白名单_models之外_扩展名不对_不是字符串的路径都不进清单():
    repo, fc, job_id = await setup()
    fc.done(PLAN["steps"][0]["tool"], PLAN["steps"][0]["arguments"])
    fc.done(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"])
    fc.done("cad_validate", PLAN["steps"][2]["arguments"], VALIDATE_RESULT)
    fc.done(
        "cad_export",
        PLAN["steps"][3]["arguments"],
        {
            "files": [
                {"format": "STL", "path": "/etc/passwd", "bytes": 1},
                {"format": "STL", "path": f"{MODELS}/../secret.stl", "bytes": 1},
                {"format": "STL", "path": f"{MODELS}/exports/a.txt", "bytes": 1},
                {"format": "STEP", "path": f"{MODELS}/exports/ok.STEP", "bytes": 3},
                {"format": "EXE", "path": f"{MODELS}/exports/x.exe", "bytes": 3},
                {"format": "STL", "path": 42, "bytes": 1},
                {"format": "FCStd", "path": f"{MODELS}/exports/m.stl", "bytes": 1},
            ]
        },
    )
    assert [f["name"] for f in (await manifest(repo, fc, job_id))["exports"]["files"]] == ["ok.STEP"]


def test_model_file_path_目录前缀相同的兄弟目录不算在models内():
    assert model_file_path("/d/fc", "/d/fc/models/exports/a.stl", (".stl",)) == "/d/fc/models/exports/a.stl"
    assert model_file_path("/d/fc", "/d/fc/models-evil/a.stl", (".stl",)) is None
    assert model_file_path("/d/fc", "/d/fc/models/a.stl/../../x.stl", (".stl",)) is None
    assert model_file_path("/d/fc", "/d/fc/models/A.STL", (".stl",)) == "/d/fc/models/A.STL"
    assert model_file_path("/d/fc", "", (".stl",)) is None
    assert model_file_path("/d/fc", None, (".stl",)) is None


@arun
async def test_rev_是产生这批文件的FreeCAD任务ID_重新导出后变化():
    repo, fc, job_id = await setup()
    fc.done(PLAN["steps"][0]["tool"], PLAN["steps"][0]["arguments"])
    fc.done(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"])
    fc.done("cad_validate", PLAN["steps"][2]["arguments"], VALIDATE_RESULT)
    first = fc.done("cad_export", PLAN["steps"][3]["arguments"], export_result())
    assert (await manifest(repo, fc, job_id))["exports"]["rev"] == first
    assert first.startswith("fc-") and len(first) == len("fc-") + 12
    second = fc.done("cad_export", PLAN["steps"][3]["arguments"], export_result())
    assert (await manifest(repo, fc, job_id))["exports"]["rev"] == second
    assert first != second


@arun
async def test_模型改过之后_校验导出预览标为过时_旧自评不再带出():
    repo, fc, job_id = await setup()
    fc.done(PLAN["steps"][0]["tool"], PLAN["steps"][0]["arguments"])
    fc.done(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"])
    fc.done("cad_validate", PLAN["steps"][2]["arguments"], VALIDATE_RESULT)
    fc.done("cad_export", PLAN["steps"][3]["arguments"], export_result())
    render = fc.done("cad_render_preview", PLAN["steps"][4]["arguments"], render_result())
    await set_job(repo, job_id, {"reviews": [{"at": "x", "fc_job_id": render, "views": ["iso"], "matches": True, "confidence": 0.8, "issues": []}]})
    assert (await manifest(repo, fc, job_id))["review"]["matches"] is True

    fc.done("cad_modify_component", {"document": DOC, "component_name": "Hub", "parameters": {"radius": 260}})
    m = await manifest(repo, fc, job_id)
    assert m["state"] == "VALIDATING"
    assert m["validation"]["stale"] is True
    assert m["exports"]["stale"] is True
    assert m["previews"]["stale"] is True
    assert m["review"] is None, "预览作废后旧自评不再带出"


@arun
async def test_自评_只带和当前预览对应的那一条_问题按严重程度保留_过长文本被截断():
    repo, fc, job_id = await setup()
    fc.done(PLAN["steps"][0]["tool"], PLAN["steps"][0]["arguments"])
    fc.done(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"])
    fc.done("cad_validate", PLAN["steps"][2]["arguments"], VALIDATE_RESULT)
    fc.done("cad_export", PLAN["steps"][3]["arguments"], export_result())
    render = fc.done("cad_render_preview", PLAN["steps"][4]["arguments"], render_result())
    issues = [{"view": "iso", "severity": "major", "description": "长" * 500}, {"view": "all", "severity": "minor", "description": "细节不足"}]
    await set_job(
        repo,
        job_id,
        {
            "reviews": [
                {"at": "a", "fc_job_id": "fc-000000000000", "views": ["iso"], "matches": False, "confidence": 0.1, "issues": []},
                {"at": "b", "fc_job_id": render, "views": ["iso"], "matches": False, "confidence": 0.6, "issues": issues},
            ]
        },
    )
    review = (await manifest(repo, fc, job_id))["review"]
    assert review["matches"] is False
    assert review["confidence"] == 0.6
    assert [i["severity"] for i in review["issues"]] == ["major", "minor"]
    assert len(review["issues"][0]["description"]) == 300


@arun
async def test_失败的步骤带上错误_状态为FAILED():
    repo, fc, job_id = await setup()
    fc.done(PLAN["steps"][0]["tool"], PLAN["steps"][0]["arguments"])
    fc.fail(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"], "几何无效")
    m = await manifest(repo, fc, job_id)
    assert m["state"] == "FAILED"
    assert m["steps"][1]["status"] == "FAILED"
    assert m["steps"][1]["error"] == "几何无效"
    assert "s2" in m["error"]


@arun
async def test_清单还没有任务记录时_不抛错_没有result的记录当作没有数据():
    job = {"job_id": "job-000000000000", "state": "MODELING", "request": "x", "plan": PLAN, "scene": GOOD_SCENE, "reviews": []}
    rows = [
        {"step_id": s["step_id"], "tool": s["tool"], "optional": s["tool"] == "cad_render_preview", "status": "COMPLETED", "attempts": 1, "fc_job_id": "fc-aaaaaaaaaaaa"}
        for s in PLAN["steps"]
    ]
    records = [{"id": "fc-aaaaaaaaaaaa", "tool": "cad_validate", "state": "COMPLETED", "arguments": {}, "result": None}]
    m = build_result(job, Derived(rows=rows, extra=[], warnings=[], last_change_ms=0.0), records, "/d/fc")
    assert m["validation"] is None
    assert m["exports"]["files"] == []
    assert m["previews"]["files"] == []


@arun
async def test_文档名里的路径字符被替换_清单不会暴露越界的名字():
    evil = copy.deepcopy(PLAN)
    evil["steps"][0]["arguments"] = {"document": "../../evil"}
    repo, fc, job_id = await setup(evil)
    m = await manifest(repo, fc, job_id)
    assert m["document"] == "_.._evil"
    assert "/" not in m["document"]


@arun
async def test_同步期间被重新规划_旧计划的进度不进入清单():
    repo, fc, job_id = await setup()
    fc.done(PLAN["steps"][0]["tool"], PLAN["steps"][0]["arguments"])
    assert (await manifest(repo, fc, job_id))["steps_completed"] == 1
    # 计划换掉（plan_at 变新）：旧记录不属于新计划，进度清零
    await update_job(repo, job_id, {"plan_at": iso_ms(fc.clock * 1000 + 60_000), "progress": {}})
    assert (await manifest(repo, fc, job_id))["steps_completed"] == 0


# ---------------------------------------------------------------- 闸门与重新规划的清单


@arun
async def test_清单_带闸门状态和限制说明_旧任务是off():
    repo, fc, job_id = await setup()
    job = await load_job(repo, job_id)
    job["scene"] = {**GOOD_SCENE, "limitations": ["透明机匣做不到，改为开窗"]}
    await update_job(repo, job_id, {"scene": job["scene"]})
    m = await manifest(repo, fc, job_id)
    assert m["gate"] == {"status": "off", "open": True, "decision": None, "note": ""}
    assert m["limitations"] == ["透明机匣做不到，改为开窗"]


@arun
async def test_清单_闸门阻塞时状态为REVIEWING_并带上自评问题():
    gate_plan = {
        "plan_id": "gate-1",
        "steps": [
            {"step_id": "s1", "tool": "cad_create_document", "arguments": {"document": DOC}},
            {"step_id": "s2", "tool": "cad_create_primitive", "arguments": {"document": DOC, "component_name": "Hub", "primitive_type": "cylinder", "parameters": {"radius": 250, "height": 120}}, "depends_on": ["s1"]},
            {"step_id": "s3", "tool": "cad_render_preview", "arguments": {"document": DOC}, "depends_on": ["s2"]},
            {"step_id": "s4", "tool": "cad_validate", "arguments": {"document": DOC, "expect_solids": 1}, "depends_on": ["s3"]},
            {"step_id": "s5", "tool": "cad_export", "arguments": {"document": DOC, "formats": ["FCStd"]}, "depends_on": ["s4"]},
        ],
    }
    repo, fc, job_id = await setup(gate_plan)
    await set_job(repo, job_id, {"review_gate": True})
    fc.done("cad_create_document", gate_plan["steps"][0]["arguments"])
    fc.done("cad_create_primitive", gate_plan["steps"][1]["arguments"])
    render = fc.done("cad_render_preview", gate_plan["steps"][2]["arguments"], render_result())
    fc.done("cad_validate", gate_plan["steps"][3]["arguments"], VALIDATE_RESULT)
    await set_job(repo, job_id, {"reviews": [{"at": "x", "fc_job_id": render, "views": ["all"], **BAD_REVIEW}]})
    m = await manifest(repo, fc, job_id)
    assert m["state"] == "REVIEWING"
    assert m["gate"] == {"status": "blocked", "open": False, "decision": None, "note": ""}
    assert m["review"]["matches"] is False
    assert m["review"]["issues"][0]["description"] == "机匣完全封闭，看不到内部结构"


@arun
async def test_清单_最终计划的修复次数和整个任务的重新规划分开写():
    repo, fc, job_id = await setup()
    await set_job(
        repo,
        job_id,
        {
            "repairs": 0,
            "plan_history": [
                {"plan_id": "old-plan", "repairs": 2, "failures": [{"step_id": "s3", "error": "几何检查未通过：Fan 在 Casing 之外"}], "parts": ["A", "B", "C"]}
            ],
        },
    )
    m = await manifest(repo, fc, job_id)
    assert m["repairs"] == 0
    assert m["replans"] == 1
    assert m["repairs_total"] == 2
    assert m["earlier_plans"] == [
        {"plan_id": "old-plan", "repairs": 2, "failed_step": "s3", "error": "几何检查未通过：Fan 在 Casing 之外", "parts": 3}
    ]


@arun
async def test_清单_没有重新规划过时_replans和repairs_total为0_earlier_plans为空():
    repo, fc, job_id = await setup()
    m = await manifest(repo, fc, job_id)
    assert [m["repairs"], m["replans"], m["repairs_total"], m["earlier_plans"]] == [0, 0, 0, []]


def test_规划之前的清单_阶段和待确认尺寸():
    job = {
        "job_id": "job-000000000000",
        "state": "PLANNING",
        "request": "x",
        "scene": copy.deepcopy(GOOD_SCENE),
        "plan": None,
        "planning_since": None,
    }
    m = save_stage_result(job)
    assert m["stage"] == "confirming"
    assert m["pending"] == 1
    assert m["steps_total"] == 0
    assert m["gate"]["status"] == "off"


def test_save_result_只返回清单不写文件():
    job = {"job_id": "job-000000000000", "state": "CREATED", "request": "x", "scene": None, "plan": None}
    derived = derive_progress({"steps": []}, [])
    assert save_result(None, job, derived, [])["job_id"] == "job-000000000000"


def test_stage_规划中_不超过14分钟_超时后不再显示():
    now = time.time() * 1000
    fresh = {"state": "PLANNING", "planning_since": iso_ms(now - 60_000), "scene": None}
    stale = {"state": "PLANNING", "planning_since": iso_ms(now - 15 * 60_000), "scene": None}
    assert stage_of_job(fresh) == "planning"
    assert stage_of_job(stale) == "confirming"
