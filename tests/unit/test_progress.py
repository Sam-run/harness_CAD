"""进度推导、预览闸门、修复、旧计划存档与任务同步。

移植自 tests/js/progress.test.js、gate.test.js、replan.test.js 中与进度相关的用例。

与 JS 版的差别：
- 假的 FreeCAD 存储（FakeReader）不写文件，直接实现 read_records 和 verify_dir，形状与沙箱层一致。
- 不经过 cad_* 工具，所以工具层的用例（cad_propose_repair、cad_review_preview、cad_create_plan 等）不在这里。
  预览自评和用户决定用直接写入任务记录的方式模拟工具的结果。
"""

from __future__ import annotations

import asyncio
import copy
import functools
import time
from datetime import UTC, datetime
from typing import Any

import pytest

from app.contracts import check_repair
from app.services.jobs import (
    JobError,
    MemoryJobRepository,
    create_job,
    load_job,
    state_path,
    update_job,
)
from app.services.progress import (
    MAX_ATTEMPTS_PER_STEP,
    MAX_REPAIRS,
    approve_repair,
    archive_plan,
    covers,
    derive_progress,
    earlier_plans,
    is_optional,
    job_summary,
    last_geometry_change_ms,
    repairs_left,
    repairs_total,
    review_gate,
    start_repair,
    sync_active_jobs,
    sync_job,
    target_state,
)

DOC = "FanRotor"
FAN_REQUEST = (
    "根据图片创建一个轴流风扇转子：风扇直径 1800 mm，轮毂直径 500 mm，叶片数量 24，叶片扭转角 25°，输出 FCStd、STEP、STL"
)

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
        {"component_id": "Blade", "name": "count", "value": 24, "unit": "count", "source": "user_input", "confidence": 1},
        {"component_id": "Blade", "name": "twist_angle", "value": 25, "unit": "deg", "source": "user_input", "confidence": 1},
        {"component_id": "Shaft", "name": "diameter", "value": 120, "unit": "mm", "source": "estimated", "confidence": 0.4},
    ],
    "relations": [{"type": "coaxial", "from": "Hub", "to": "Shaft"}],
    "assumptions": ["主轴直径按轮毂比例估算"],
    "unknowns": ["叶片弦长"],
}

# 计划：文档、轮毂、校验、导出，可选的预览放在最后
PLAN: dict[str, Any] = {
    "plan_id": "fan-1",
    "machine_type": "axial_fan_rotor",
    "units": "mm",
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
    "validation": {"expect_solids": 1, "expect_bbox_diameter_mm": 500, "bbox_tolerance_ratio": 0.02},
    "exports": ["FCStd", "STEP", "STL"],
}

# 闸门用的计划：预览在校验之前，导出之前要先评过
GATE_PLAN: dict[str, Any] = {
    "plan_id": "gate-1",
    "units": "mm",
    "steps": [
        {"step_id": "s1", "tool": "cad_create_document", "arguments": {"document": DOC}},
        {
            "step_id": "s2",
            "tool": "cad_create_primitive",
            "arguments": {"document": DOC, "component_name": "Hub", "primitive_type": "cylinder", "parameters": {"radius": 250, "height": 120}},
            "depends_on": ["s1"],
        },
        {"step_id": "s3", "tool": "cad_render_preview", "arguments": {"document": DOC}, "depends_on": ["s2"]},
        {"step_id": "s4", "tool": "cad_validate", "arguments": {"document": DOC, "expect_solids": 1}, "depends_on": ["s3"]},
        {"step_id": "s5", "tool": "cad_export", "arguments": {"document": DOC, "formats": ["FCStd", "STEP", "STL", "GLB"]}, "depends_on": ["s4"]},
    ],
    "validation": {"expect_solids": 1},
    "exports": ["FCStd", "STEP", "STL", "GLB"],
}

# 修复用的叶片计划：叶片有可自行调整的内部参数
BLADE_ARGS: dict[str, Any] = {
    "document": DOC,
    "component_name": "Blade",
    "hub_radius": 250,
    "tip_radius": 900,
    "root_chord": 120,
    "tip_chord": 80,
    "thickness_ratio": 0.12,
    "twist_deg": 25,
}
BLADE_PLAN: dict[str, Any] = {
    "plan_id": "blade-1",
    "units": "mm",
    "steps": [
        PLAN["steps"][0],
        {"step_id": "s2", "tool": "cad_create_blade", "arguments": BLADE_ARGS, "depends_on": ["s1"]},
        {"step_id": "s3", "tool": "cad_validate", "arguments": {"document": DOC, "expect_solids": 1}, "depends_on": ["s2"]},
        {"step_id": "s4", "tool": "cad_export", "arguments": {"document": DOC, "formats": ["FCStd"]}, "depends_on": ["s3"]},
    ],
}

GOOD_REVIEW: dict[str, Any] = {"matches": True, "confidence": 0.8, "observations": ["一个轮毂"], "issues": []}
BAD_REVIEW: dict[str, Any] = {
    "matches": False,
    "confidence": 0.9,
    "observations": ["机匣挡住了内部"],
    "issues": [{"view": "all", "severity": "major", "description": "机匣完全封闭，看不到内部结构"}],
}


def arun(fn):
    """把 async 测试函数包成同步测试：每个用例一个事件循环。"""

    @functools.wraps(fn)
    def wrapper():
        return asyncio.run(fn())

    return wrapper


def iso_ms(ms: float) -> str:
    """与 JS Date.toISOString() 同格式：毫秒精度、UTC、以 Z 结尾"""
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def statuses(derived) -> dict[str, str]:
    return {row["step_id"]: row["status"] for row in derived.rows}


def states_of(job: dict[str, Any]) -> list[str]:
    return [entry["state"] for entry in job["history"]]


class FakeReader:
    """假的 FreeCAD 任务存储。记录的形状与 app.sandbox 的 read_records 返回的字典一致，时间是毫秒。

    每个任务的时间递增 1 秒，比较“之后”时结果确定。
    """

    def __init__(self) -> None:
        self.clock = time.time()  # 秒
        self.records: list[dict[str, Any]] = []
        self.count = 0
        self.dir_ok = True
        self.jobs_dir_missing = False
        self.verify_calls = 0
        # 读取记录之前调用的协程函数，用来模拟“同步期间被重新规划”
        self.before_read = None

    def _tick(self) -> float:
        self.clock += 1
        return self.clock

    def _id(self) -> str:
        self.count += 1
        return f"fc-{self.count:012x}"

    def _add(self, state, tool, args, *, at, result=None, error=None, started=True, finished=False) -> str:
        record_id = self._id()
        self.records.append(
            {
                "id": record_id,
                "tool": tool,
                "state": state,
                "arguments": copy.deepcopy(args),
                "result": result,
                "error": error,
                "submitted_ms": at * 1000,
                "started_ms": at * 1000 if started else None,
                "finished_ms": (at + 0.5) * 1000 if finished else None,
            }
        )
        return record_id

    def done(self, tool, args, result=None) -> str:
        return self._add("COMPLETED", tool, args, at=self._tick(), result=result or {}, finished=True)

    def fail(self, tool, args, error) -> str:
        return self._add("FAILED", tool, args, at=self._tick(), error=error, finished=True)

    def running(self, tool, args) -> str:
        return self._add("RUNNING", tool, args, at=self._tick())

    def queued(self, tool, args) -> str:
        return self._add("QUEUED", tool, args, at=self._tick(), started=False)

    def cancelled(self, tool, args) -> str:
        return self._add("CANCELLED", tool, args, at=self._tick(), error="同一批里第 2 步失败", started=False)

    def done_step(self, step, extra=None) -> str:
        return self.done(step["tool"], {**step["arguments"], **(extra or {})})

    async def read_records(self, since_ms: float = 0):
        if self.before_read is not None:
            await self.before_read()
        if self.jobs_dir_missing:
            return None
        found = [dict(r) for r in self.records if r["submitted_ms"] >= since_ms]
        return sorted(found, key=lambda r: r["submitted_ms"])

    async def verify_dir(self) -> dict[str, Any]:
        self.verify_calls += 1
        if self.dir_ok:
            return {"ok": True, "reason": "ok", "message": "", "detail": {}}
        return {
            "ok": False,
            "reason": "no_directory",
            "message": "读不到 FreeCAD 数据目录。检查插件配置 freecadDataDir（或环境变量 AICAD_DATA_DIR）是否与 MCP 使用的目录一致",
            "detail": {},
        }


class Task:
    def __init__(self, repo: MemoryJobRepository, fc: FakeReader, job_id: str) -> None:
        self.repo = repo
        self.fc = fc
        self.job_id = job_id

    async def sync(self):
        return await sync_job(self.repo, self.fc, self.job_id)

    async def load(self) -> dict[str, Any]:
        return await load_job(self.repo, self.job_id)

    async def status(self) -> dict[str, Any]:
        """与 cad_job_status 一致：先同步，再给概况"""
        result = await self.sync()
        return job_summary(result.job, result.derived, available=result.available, problem=result.problem)

    async def set_fields(self, patch: dict[str, Any]) -> None:
        await update_job(self.repo, self.job_id, patch)


async def setup(plan: dict[str, Any] = PLAN, *, gate: bool = False) -> Task:
    """新建任务并走到 MODELING，计划的 plan_at 早于所有 FreeCAD 记录。Shaft 的直径已由用户确认。"""
    repo = MemoryJobRepository()
    fc = FakeReader()
    job = await create_job(repo, request=FAN_REQUEST)
    job_id = job["job_id"]
    await update_job(repo, job_id, {}, state="ANALYZING")
    await update_job(repo, job_id, {"scene": copy.deepcopy(GOOD_SCENE)}, state="PLANNING")
    scene = copy.deepcopy(GOOD_SCENE)
    next(d for d in scene["dimensions"] if d["component_id"] == "Shaft")["source"] = "user_input"
    await update_job(
        repo,
        job_id,
        {
            "scene": scene,
            "plan": copy.deepcopy(plan),
            "plan_at": iso_ms(fc.clock * 1000 - 5000),
            "review_gate": gate,
        },
        state="MODELING",
    )
    return Task(repo, fc, job_id)


def review_record(fc_job_id: str, verdict: dict[str, Any], at_ms: float | None = None) -> dict[str, Any]:
    """预览自评的记录（cad_review_preview 写入任务的形状）"""
    return {"at": iso_ms(at_ms if at_ms is not None else time.time() * 1000), "fc_job_id": fc_job_id, "views": ["iso"], **verdict}


# ---------------------------------------------------------------- 纯函数

GATE_RENDER_STEP = GATE_PLAN["steps"][2]
GATE_VALIDATE_STEP = GATE_PLAN["steps"][3]
GATE_EXPORT_STEP = GATE_PLAN["steps"][4]


def test_covers_ignore只对最外层生效_其余键仍然逐项比较():
    ignore = frozenset({"root_chord"})
    assert covers({"a": 1, "root_chord": 120}, {"a": 1, "root_chord": 100}, ignore)
    assert covers({"a": 1, "root_chord": 120}, {"a": 1}, ignore), "忽略的键在入参里缺失也算覆盖"
    assert not covers({"a": 1, "root_chord": 120}, {"a": 2, "root_chord": 120}, ignore)
    assert not covers({"p": {"root_chord": 120}}, {"p": {"root_chord": 100}}, ignore), "嵌套里的同名键不忽略"
    assert not covers({"root_chord": 120}, {"root_chord": 100}), "默认不忽略任何键"


def test_covers_计划参数是任务入参的子集():
    assert covers({"a": 1, "b": {"c": 2}}, {"a": 1, "b": {"c": 2, "d": 3}, "overwrite": False})
    assert not covers({"a": 1}, {"a": 2})
    assert not covers({"a": 1}, {})
    assert covers({"x": [1, 2]}, {"x": [1, 2]})
    assert not covers({"x": [1, 2]}, {"x": [1, 2, 3]})
    assert not covers({"b": {"c": 2}}, {"b": 5})
    # JS 的 === 不认为 true 等于 1
    assert not covers(True, 1)


def test_状态路径_REVIEWING只在目标或起点是它时出现():
    assert state_path("MODELING", "COMPLETED") == ["VALIDATING", "EXPORTING", "COMPLETED"]
    assert state_path("VALIDATING", "REVIEWING") == ["REVIEWING"]
    assert state_path("REVIEWING", "EXPORTING") == ["EXPORTING"]
    assert state_path("REVIEWING", "COMPLETED") == ["COMPLETED"]
    assert state_path("EXPORTING", "REVIEWING") == ["REVIEWING"]
    assert state_path("COMPLETED", "REVIEWING") == ["REVIEWING"]


@arun
async def test_同步_计划之前提交的记录和别的文档的记录不算这个计划的进度():
    t = await setup()
    t.fc.done("cad_create_document", {"document": "Other"})
    # 计划保存之前提交的记录：read_records 按 since_ms 过滤，不进入推导
    t.fc.records.append(
        {"id": "fc-aaaaaaaaaaaa", "tool": "cad_create_document", "state": "COMPLETED", "arguments": {"document": DOC},
         "result": None, "error": None, "submitted_ms": 1000, "started_ms": 1000, "finished_ms": 1001000}
    )
    r = await t.sync()
    assert statuses(r.derived)["s1"] == "PENDING"
    assert r.derived.extra == []
    assert (await t.load())["state"] == "MODELING"


def test_派生_CANCELLED的记录不算提交过_步骤保持待做():
    fc = FakeReader()
    fc.done_step(PLAN["steps"][0])
    fc.fail(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"], "参数不合格")
    fc.cancelled(PLAN["steps"][4]["tool"], PLAN["steps"][4]["arguments"])
    derived = derive_progress(PLAN, fc.records)
    rows = statuses(derived)
    assert rows["s2"] == "FAILED"
    assert rows["s5"] == "PENDING"
    assert derived.extra == []


def test_派生_计划里有两步参数相同时各认领一条已完成的记录():
    plan = {
        "steps": [
            {"step_id": "v1", "tool": "cad_validate", "arguments": {"document": DOC}},
            {"step_id": "v2", "tool": "cad_validate", "arguments": {"document": DOC}},
        ]
    }
    fc = FakeReader()
    fc.done("cad_validate", {"document": DOC})
    fc.done("cad_validate", {"document": DOC})
    rows = statuses(derive_progress(plan, fc.records))
    assert rows == {"v1": "COMPLETED", "v2": "COMPLETED"}


def test_派生_先导出后校验给出警告():
    fc = FakeReader()
    fc.done_step(PLAN["steps"][0])
    fc.done_step(PLAN["steps"][1])
    fc.done_step(PLAN["steps"][3])
    fc.done_step(PLAN["steps"][2])
    derived = derive_progress(PLAN, fc.records)
    assert any("导出发生在校验之前" in w for w in derived.warnings)


def test_派生_同一步骤失败超过上限_警告停止重试():
    fc = FakeReader()
    fc.done_step(PLAN["steps"][0])
    for _ in range(MAX_REPAIRS + 1):
        fc.fail(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"], "几何无效")
    derived = derive_progress(PLAN, fc.records)
    assert any("停止重试" in w for w in derived.warnings)
    assert MAX_ATTEMPTS_PER_STEP == MAX_REPAIRS + 1


def test_派生_已完成的步骤之后重复提交失败不破坏结果():
    fc = FakeReader()
    fc.done_step(PLAN["steps"][0])
    fc.done_step(PLAN["steps"][1])
    fc.fail(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"], "组件已存在")
    rows = {r["step_id"]: r for r in derive_progress(PLAN, fc.records).rows}
    assert rows["s2"]["status"] == "COMPLETED"
    assert rows["s2"]["attempts"] == 2


def test_派生_最近的几何变更时间不计只读工具():
    fc = FakeReader()
    fc.done_step(PLAN["steps"][0])
    t_geometry = fc.records[-1]["finished_ms"]
    fc.done("cad_validate", PLAN["steps"][2]["arguments"])
    assert last_geometry_change_ms(fc.records) == t_geometry


def test_is_optional_只有预览是可选的():
    assert is_optional({"tool": "cad_render_preview"})
    assert not is_optional({"tool": "cad_validate"})


# ---------------------------------------------------------------- 同步


@arun
async def test_同步_直接读到执行过程_逐步推进到完成():
    t = await setup()
    r = await t.sync()
    assert r.job["state"] == "MODELING"
    assert statuses(r.derived)["s1"] == "PENDING"

    t.fc.done_step(PLAN["steps"][0])
    t.fc.done_step(PLAN["steps"][1], {"overwrite": False, "position": {"x": 0, "y": 0, "z": 0}})  # MCP 会补默认值
    r = await t.sync()
    assert statuses(r.derived) == {"s1": "COMPLETED", "s2": "COMPLETED", "s3": "PENDING", "s4": "PENDING", "s5": "PENDING"}
    assert r.job["state"] == "VALIDATING"

    t.fc.done_step(PLAN["steps"][2])
    assert (await t.sync()).job["state"] == "EXPORTING"

    t.fc.done_step(PLAN["steps"][3])
    r = await t.sync()
    # 预览是可选步骤：没做也算完成
    assert r.job["state"] == "COMPLETED"
    assert r.job["progress"]["s4"]["status"] == "COMPLETED"
    assert states_of(r.job)[-3:] == ["VALIDATING", "EXPORTING", "COMPLETED"]


@arun
async def test_同步_进度不依赖模型上报_正在执行的显示RUNNING或QUEUED():
    t = await setup()
    t.fc.done_step(PLAN["steps"][0])
    t.fc.running(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"])
    r = await t.sync()
    assert statuses(r.derived)["s2"] == "RUNNING"
    assert r.job["state"] == "MODELING"

    t2 = await setup()
    t2.fc.done_step(PLAN["steps"][0])
    t2.fc.queued(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"])
    assert statuses((await t2.sync()).derived)["s2"] == "QUEUED"


@arun
async def test_同步_失败步骤转为FAILED_重做成功后回到正常流程并清掉error():
    t = await setup()
    t.fc.done_step(PLAN["steps"][0])
    t.fc.fail(PLAN["steps"][1]["tool"], PLAN["steps"][1]["arguments"], "重新计算失败：Hub: Invalid")
    r = await t.sync()
    assert r.job["state"] == "FAILED"
    assert "s2" in r.job["error"] and "cad_create_primitive" in r.job["error"] and "重新计算失败" in r.job["error"]
    assert next(x for x in r.derived.rows if x["step_id"] == "s2")["error"] == "重新计算失败：Hub: Invalid"

    t.fc.done_step(PLAN["steps"][1])
    r = await t.sync()
    assert r.job["state"] == "VALIDATING"
    assert r.job["error"] is None
    row = next(x for x in r.derived.rows if x["step_id"] == "s2")
    assert row["status"] == "COMPLETED"
    assert row["attempts"] == 2


@arun
async def test_同步_模型把校验期望改掉再提交_不算完成计划里的校验步骤():
    t = await setup()
    t.fc.done_step(PLAN["steps"][0])
    t.fc.done_step(PLAN["steps"][1])
    # 去掉 expect_bbox_diameter_mm：入参不覆盖计划
    t.fc.done("cad_validate", {"document": DOC, "expect_solids": 1})
    r = await t.sync()
    assert statuses(r.derived)["s3"] == "PENDING"
    assert len(r.derived.extra) == 1
    assert r.derived.extra[0]["tool"] == "cad_validate"
    assert r.job["state"] == "VALIDATING"
    assert len(r.job["extra_jobs"]) == 1


@arun
async def test_同步_导出之后又改了模型_旧的校验和导出作废_任务回到VALIDATING():
    t = await setup()
    for step in PLAN["steps"][:4]:
        t.fc.done_step(step)
    r = await t.sync()
    assert r.job["state"] == "COMPLETED"

    t.fc.done("cad_modify_component", {"document": DOC, "component_name": "Params", "parameters": {"blade_count": 20}})
    r = await t.sync()
    assert statuses(r.derived) == {"s1": "COMPLETED", "s2": "COMPLETED", "s3": "STALE", "s4": "STALE", "s5": "PENDING"}
    assert r.job["state"] == "VALIDATING"
    assert r.derived.extra[0]["tool"] == "cad_modify_component"

    t.fc.done_step(PLAN["steps"][2])
    t.fc.done_step(PLAN["steps"][3])
    assert (await t.sync()).job["state"] == "COMPLETED"


@arun
async def test_同步_没有变化时不写任务_updated_at不变():
    t = await setup()
    t.fc.done_step(PLAN["steps"][0])
    first = (await t.sync()).job
    again = (await t.sync()).job
    assert again["updated_at"] == first["updated_at"]


@arun
async def test_同步_并发同步和工具写入互不覆盖():
    t = await setup()
    t.fc.done_step(PLAN["steps"][0])
    await t.sync()

    async def write_review():
        from app.services.jobs import mutate_job

        await mutate_job(t.repo, t.job_id, lambda job: {"patch": {"reviews": [{"marker": 1}]}})

    await asyncio.gather(t.sync(), t.sync(), write_review(), t.sync())
    job = await t.load()
    assert job["reviews"] == [{"marker": 1}]
    assert job["progress"]["s1"]["status"] == "COMPLETED"


@arun
async def test_同步_核对目录不通过时任务保持原样_不推导进度():
    t = await setup()
    t.fc.done_step(PLAN["steps"][0])
    before = (await t.load())["updated_at"]
    t.fc.dir_ok = False
    r = await t.sync()
    assert r.available is False
    assert "AICAD_DATA_DIR" in r.problem
    assert r.derived is None
    assert (await t.load())["updated_at"] == before
    assert (await t.load())["progress"] == {}


@arun
async def test_同步_读不到任务目录时不推导进度_并给出提示():
    t = await setup()
    t.fc.jobs_dir_missing = True
    r = await t.sync()
    assert r.available is False
    assert r.derived is None
    assert "jobs" in r.problem
    assert (await t.load())["state"] == "MODELING"


@arun
async def test_同步_目录不可用时状态概况提示看不到执行过程_且任务状态不变():
    t = await setup()
    t.fc.dir_ok = False
    status = await t.status()
    assert status["monitoring"] is False
    assert "不可信" in status["hint"]
    assert (await t.load())["state"] == "MODELING"


@arun
async def test_同步_同步期间被重新规划_标记replanned_且不用旧计划的进度():
    t = await setup()
    t.fc.done_step(PLAN["steps"][0])
    await t.sync()

    async def replan_during_read():
        # 读完记录之前，计划被换掉（plan_at 变新）
        await update_job(t.repo, t.job_id, {"plan_at": iso_ms(time.time() * 1000 + 60_000), "progress": {}})

    t.fc.before_read = replan_during_read
    r = await t.sync()
    assert r.replanned is True
    assert (await t.load())["progress"] == {}


@arun
async def test_同步_旧任务记录没有执行字段也能读取和同步():
    repo = MemoryJobRepository()
    fc = FakeReader()
    job = await create_job(repo, request="old")
    record = dict(repo._jobs[job["job_id"]])
    for key in ("progress", "extra_jobs", "repairs", "repair_at", "repair_log", "reviews", "plan_at"):
        record.pop(key)
    repo._jobs[job["job_id"]] = record

    loaded = await load_job(repo, job["job_id"])
    assert loaded["progress"] == {}
    assert loaded["repairs"] == 0
    r = await sync_job(repo, fc, job["job_id"])
    assert r.job["state"] == "CREATED"


@arun
async def test_同步_syncActiveJobs只推进进行中的任务_已完成或没有计划的不动():
    t = await setup()
    idle = await create_job(t.repo, request="x")
    t.fc.done_step(PLAN["steps"][0])
    changed = await sync_active_jobs(t.repo, t.fc)
    assert changed == [t.job_id]
    assert (await load_job(t.repo, idle["job_id"]))["state"] == "CREATED"
    assert (await t.load())["progress"]["s1"]["status"] == "COMPLETED"


@arun
async def test_同步_syncActiveJobs核对目录只做一次():
    t = await setup()
    await create_job(t.repo, request="x")  # 没有计划，不进入同步
    await sync_active_jobs(t.repo, t.fc)
    assert t.fc.verify_calls == 1


@arun
async def test_同步_目录核对不通过时syncActiveJobs不改任何任务():
    t = await setup()
    t.fc.done_step(PLAN["steps"][0])
    before = (await t.load())["updated_at"]
    t.fc.dir_ok = False
    assert await sync_active_jobs(t.repo, t.fc) == []
    assert (await t.load())["updated_at"] == before


@arun
async def test_会话中断后恢复_状态概况给出真实进度和下一步():
    t = await setup()
    t.fc.done_step(PLAN["steps"][0])
    t.fc.done_step(PLAN["steps"][1])
    status = await t.status()
    assert status["state"] == "VALIDATING"
    assert status["steps_completed"] == 2
    assert status["steps_total"] == 4
    assert status["next_step"]["step_id"] == "s3"
    assert status["next_step"]["arguments"] == PLAN["steps"][2]["arguments"]


# ---------------------------------------------------------------- 预览自评闸门


async def gate_task(*, gate: bool = True) -> Task:
    return await setup(GATE_PLAN, gate=gate)


async def build_hub(t: Task) -> str:
    t.fc.done_step(GATE_PLAN["steps"][0])
    t.fc.done_step(GATE_PLAN["steps"][1])
    return t.fc.done(GATE_RENDER_STEP["tool"], GATE_RENDER_STEP["arguments"], {"files": []})


@arun
async def test_闸门_校验通过后还没评过预览_任务停在REVIEWING():
    t = await gate_task()
    await build_hub(t)
    t.fc.done_step(GATE_VALIDATE_STEP)
    r = await t.sync()
    assert r.job["state"] == "REVIEWING"
    assert review_gate(r.job, r.derived.rows).status == "not_reviewed"
    status = await t.status()
    assert "cad_review_preview" in status["hint"]
    assert "不要导出" in status["hint"]
    assert status["review"]["open"] is False


@arun
async def test_闸门_自评通过就放行_导出完成后才是COMPLETED():
    t = await gate_task()
    render_id = await build_hub(t)
    t.fc.done_step(GATE_VALIDATE_STEP)
    await t.set_fields({"reviews": [review_record(render_id, GOOD_REVIEW)]})
    r = await t.sync()
    assert review_gate(r.job, r.derived.rows).status == "passed"
    assert r.job["state"] == "EXPORTING"
    t.fc.done_step(GATE_EXPORT_STEP)
    assert (await t.sync()).job["state"] == "COMPLETED"


@arun
async def test_闸门_自评发现严重问题_任务停在REVIEWING_导出之后也不会变成COMPLETED():
    t = await gate_task()
    render_id = await build_hub(t)
    t.fc.done_step(GATE_VALIDATE_STEP)
    await t.set_fields({"reviews": [review_record(render_id, BAD_REVIEW)]})
    r = await t.sync()
    assert review_gate(r.job, r.derived.rows).status == "blocked"
    assert r.job["state"] == "REVIEWING"

    # 主模型无视提示照样导出：任务仍然不是 COMPLETED，并且有警告
    t.fc.done_step(GATE_EXPORT_STEP)
    r = await t.sync()
    assert r.job["state"] == "REVIEWING"
    status = await t.status()
    assert status["review"]["status"] == "blocked"
    assert status["state"] == "REVIEWING"
    assert "预览自评发现问题" in status["hint"]
    assert "accepted" in status["hint"]


@arun
async def test_闸门_用户接受问题后放行_完成时提示汇报要写明问题():
    t = await gate_task()
    render_id = await build_hub(t)
    t.fc.done_step(GATE_VALIDATE_STEP)
    await t.set_fields(
        {
            "reviews": [review_record(render_id, BAD_REVIEW)],
            "review_decision": {"fc_job_id": render_id, "decision": "accepted", "note": "先这样，继续导出", "at": iso_ms(time.time() * 1000)},
        }
    )
    r = await t.sync()
    assert r.job["state"] == "EXPORTING"
    t.fc.done_step(GATE_EXPORT_STEP)
    assert (await t.sync()).job["state"] == "COMPLETED"
    status = await t.status()
    assert status["review"]["status"] == "accepted"
    assert "汇报时要写明" in status["hint"]
    assert (await t.load())["review_decision"]["note"] == "先这样，继续导出"


@arun
async def test_闸门_决定只对那一次预览有效_重新渲染后要重新评():
    t = await gate_task()
    render_id = await build_hub(t)
    t.fc.done_step(GATE_VALIDATE_STEP)
    await t.set_fields(
        {
            "reviews": [review_record(render_id, BAD_REVIEW)],
            "review_decision": {"fc_job_id": render_id, "decision": "accepted", "note": "", "at": iso_ms(time.time() * 1000)},
        }
    )
    assert (await t.sync()).job["state"] == "EXPORTING"

    # 重新渲染：新的 FreeCAD 任务，渲染不改几何，校验仍然有效
    t.fc.done(GATE_RENDER_STEP["tool"], GATE_RENDER_STEP["arguments"], {"files": []})
    r = await t.sync()
    assert review_gate(r.job, r.derived.rows).status == "not_reviewed"
    assert r.job["state"] == "REVIEWING"


@arun
async def test_闸门_渲染一直失败时用户可以决定跳过_没有预览才能skipped():
    t = await gate_task()
    t.fc.done_step(GATE_PLAN["steps"][0])
    t.fc.done_step(GATE_PLAN["steps"][1])
    t.fc.fail(GATE_RENDER_STEP["tool"], GATE_RENDER_STEP["arguments"], "渲染失败")
    t.fc.done_step(GATE_VALIDATE_STEP)
    r = await t.sync()
    assert r.job["state"] == "REVIEWING"
    assert review_gate(r.job, r.derived.rows).status == "no_render"
    assert "渲染" in (await t.status())["hint"]

    # 没有自评，不能“接受问题”；跳过是可以的
    await t.set_fields({"review_decision": {"fc_job_id": None, "decision": "skipped", "note": "渲染有问题，不看了", "at": iso_ms(time.time() * 1000)}})
    r = await t.sync()
    assert review_gate(r.job, r.derived.rows).status == "skipped"
    assert r.job["state"] == "EXPORTING"
    t.fc.done_step(GATE_EXPORT_STEP)
    assert (await t.sync()).job["state"] == "COMPLETED"


@arun
async def test_闸门_导出之后才自评_任务回到REVIEWING_并警告导出绕过了检查():
    t = await gate_task()
    # 假存储的时钟放到一分钟前，让导出明确早于后面的自评
    t.fc.clock = time.time() - 60
    await t.set_fields({"plan_at": iso_ms(t.fc.clock * 1000 - 5000)})
    render_id = await build_hub(t)
    t.fc.done_step(GATE_VALIDATE_STEP)
    t.fc.done_step(GATE_EXPORT_STEP)  # 绕过闸门直接导出
    r = await t.sync()
    assert r.job["state"] == "REVIEWING", "没评过就不能算完成"

    await t.set_fields({"reviews": [review_record(render_id, GOOD_REVIEW)]})
    r = await t.sync()
    assert r.job["state"] == "COMPLETED"
    assert any("导出发生在预览自评放行之前" in w for w in (await t.status())["warnings"])


@arun
async def test_闸门_预览之后模型又改了_预览作废_回到建模或校验():
    t = await gate_task()
    render_id = await build_hub(t)
    t.fc.done_step(GATE_VALIDATE_STEP)
    await t.set_fields({"reviews": [review_record(render_id, GOOD_REVIEW)]})
    await t.sync()
    t.fc.done("cad_move_component", {"document": DOC, "component_names": ["Hub"], "offset": {"z": 5}})
    r = await t.sync()
    assert r.job["state"] == "VALIDATING"
    assert review_gate(r.job, r.derived.rows).status == "no_render"


@arun
async def test_闸门_旧任务没有启用_校验导出完成照旧不进REVIEWING():
    t = await gate_task(gate=False)
    await build_hub(t)
    t.fc.done_step(GATE_VALIDATE_STEP)
    t.fc.done_step(GATE_EXPORT_STEP)
    r = await t.sync()
    assert r.job["state"] == "COMPLETED"
    assert review_gate(r.job, r.derived.rows).status == "off"
    assert "REVIEWING" not in states_of(r.job)
    assert (await t.status())["review"] is None


def test_闸门_目标状态_没有闸门的失败修复中_不受影响():
    job = {"state": "REPAIRING", "repair_baseline": ["fc-aaaaaaaaaaaa"], "review_gate": False}
    rows = [{"step_id": "s2", "tool": "cad_create_blade", "optional": False, "status": "FAILED", "fc_job_id": "fc-aaaaaaaaaaaa", "attempts": 1}]
    assert target_state(job, rows) == "REPAIRING"
    rows[0]["fc_job_id"] = "fc-bbbbbbbbbbbb"
    assert target_state(job, rows) == "FAILED"


# 装配计划：三个单实体部件。compound 时最终实体数是 3；fuse 时取决于几何，推算不出来
def assembly_plan(mode: str, expect_solids: int) -> dict[str, Any]:
    def prim(name: str) -> dict[str, Any]:
        args = {"document": DOC, "component_name": name, "primitive_type": "cylinder", "parameters": {"radius": 5, "height": 10}}
        return {"step_id": f"p_{name}", "tool": "cad_create_primitive", "arguments": args, "depends_on": ["s1"]}

    return {
        "plan_id": "asm-1",
        "units": "mm",
        "steps": [
            PLAN["steps"][0],
            prim("A"),
            prim("B"),
            prim("C"),
            {
                "step_id": "asm",
                "tool": "cad_assemble",
                "arguments": {"document": DOC, "assembly_name": "Asm", "components": ["A", "B", "C"], "mode": mode},
                "depends_on": ["p_A", "p_B", "p_C"],
            },
            {
                "step_id": "val",
                "tool": "cad_validate",
                "arguments": {"document": DOC, "component_name": "Asm", "expect_solids": expect_solids},
                "depends_on": ["asm"],
            },
        ],
        "validation": {"expect_solids": expect_solids},
    }


# ---------------------------------------------------------------- 修复


async def failed_blade_task() -> tuple[Task, str]:
    t = await setup(BLADE_PLAN)
    t.fc.done_step(BLADE_PLAN["steps"][0])
    fail_id = t.fc.fail("cad_create_blade", BLADE_ARGS, "叶片几何无效：solids=0")
    r = await t.sync()
    assert r.job["state"] == "FAILED"
    return t, fail_id


def repair_entry(**overrides: Any) -> dict[str, Any]:
    entry = {
        "step_id": "s2",
        "diagnosis": "放样截面太少，叶片自交",
        "strategy": "geometry",
        "can_auto_repair": True,
        "needs_user": False,
        "actions": [],
        "retry_step": {"step_id": "s2", "arguments": {**BLADE_ARGS, "sections": 8}},
    }
    entry.update(overrides)
    return entry


@arun
async def test_修复_开始修复消耗次数_记录方案_状态进入REPAIRING():
    t, fail_id = await failed_blade_task()
    job = await start_repair(t.repo, t.job_id, repair_entry(), baseline=[fail_id])
    assert job["state"] == "REPAIRING"
    assert job["repairs"] == 1
    assert repairs_left(job) == MAX_REPAIRS - 1
    assert len(job["repair_log"]) == 1
    assert job["repair_log"][0]["step_id"] == "s2"
    assert job["repair_at"]
    assert job["repair_baseline"] == [fail_id]


@arun
async def test_修复_只有失败的任务能修复():
    t = await setup(BLADE_PLAN)
    with pytest.raises(JobError, match="只有失败的任务才能修复"):
        await start_repair(t.repo, t.job_id, repair_entry())
    assert (await t.load())["repairs"] == 0


@arun
async def test_修复_修复次数用尽后拒绝_任务保持FAILED():
    t, fail_id = await failed_blade_task()
    current = fail_id
    for round_number in range(1, MAX_REPAIRS + 1):
        await start_repair(t.repo, t.job_id, repair_entry(diagnosis=f"方案 {round_number}"), baseline=[current])
        args = {**BLADE_ARGS, "sections": 4 + round_number}
        current = t.fc.fail("cad_create_blade", args, f"还是失败 {round_number}")
        assert (await t.sync()).job["state"] == "FAILED"
    with pytest.raises(JobError, match="修复上限"):
        await start_repair(t.repo, t.job_id, repair_entry())
    job = await t.load()
    assert job["repairs"] == MAX_REPAIRS
    assert job["state"] == "FAILED"
    assert "停止" in (await t.status())["hint"] or "用完" in (await t.status())["hint"]


@arun
async def test_修复_修复期间旧的失败不会让任务回到FAILED_新失败才会():
    t, fail_id = await failed_blade_task()
    await start_repair(t.repo, t.job_id, repair_entry(), baseline=[fail_id])
    r = await t.sync()
    assert r.job["state"] == "REPAIRING"

    t.fc.done("cad_create_blade", repair_entry()["retry_step"]["arguments"])
    r = await t.sync()
    assert r.job["state"] == "VALIDATING"
    assert r.job["error"] is None
    assert r.job["repairs"] == 1


@arun
async def test_修复_改了计划里已写的参数_重做被认领_校验作废后回到VALIDATING():
    """修复允许调 root_chord、tip_chord、thickness_ratio，它们在 cad_create_blade 里都是必填，计划一定写了值。
    重做用了新值，记录和计划步骤的参数就不再相等；认领不上，s2 一直是 FAILED，任务卡在 REPAIRING。
    """
    t, fail_id = await failed_blade_task()
    retry = {**BLADE_ARGS, "root_chord": 100}  # 计划里是 120
    await start_repair(t.repo, t.job_id, repair_entry(retry_step={"step_id": "s2", "arguments": retry}), baseline=[fail_id])

    t.fc.done("cad_create_blade", retry)
    r = await t.sync()
    assert [row["status"] for row in r.derived.rows if row["step_id"] == "s2"] == ["COMPLETED"], "重做没有被认领到 s2"
    assert r.derived.extra == []
    assert r.job["state"] == "VALIDATING"
    assert r.job["error"] is None


@arun
async def test_修复_开始修复把重做参数写回计划_需要确认的方案不动计划():
    t, fail_id = await failed_blade_task()
    retry = {**BLADE_ARGS, "root_chord": 100}
    original = copy.deepcopy((await t.load())["plan"])

    # 需要用户确认：方案还没获批，计划保持原样
    await start_repair(t.repo, t.job_id, repair_entry(needs_user=True, retry_step={"step_id": "s2", "arguments": retry}), baseline=[fail_id])
    assert (await t.load())["plan"] == original

    # 不需要确认：s2 的参数改成重做用的那一组，其他步骤不变
    t2, fail_id2 = await failed_blade_task()
    await start_repair(t2.repo, t2.job_id, repair_entry(retry_step={"step_id": "s2", "arguments": retry}), baseline=[fail_id2])
    plan = (await t2.load())["plan"]
    assert plan["steps"][1]["arguments"] == retry
    assert [s for i, s in enumerate(plan["steps"]) if i != 1] == [s for i, s in enumerate(original["steps"]) if i != 1]


@arun
async def test_修复_方案里的步骤不在计划里_不改计划也不报错():
    t, fail_id = await failed_blade_task()
    original = copy.deepcopy((await t.load())["plan"])
    await start_repair(t.repo, t.job_id, repair_entry(retry_step={"step_id": "s99", "arguments": BLADE_ARGS}), baseline=[fail_id])
    assert (await t.load())["plan"] == original


@arun
async def test_修复_不在可调名单里的参数改了_重做不被认领_不会绕过用户确认():
    """tip_radius 是用户给定的尺寸。计划没被改过（方案要用户确认，不写回），模型却直接按这个值重做：不能当作完成了 s2。"""
    t, fail_id = await failed_blade_task()
    await start_repair(t.repo, t.job_id, repair_entry(), baseline=[fail_id])
    t.fc.done("cad_create_blade", {**BLADE_ARGS, "tip_radius": 800})
    r = await t.sync()
    assert [row["status"] for row in r.derived.rows if row["step_id"] == "s2"] == ["FAILED"]
    assert len(r.derived.extra) == 1
    assert r.job["state"] == "REPAIRING"


@arun
async def test_修复_认领放宽可调参数_方案没写回计划时重做也被认领():
    """第二个修法单独起作用：计划保持原值（120），重做用了 100，仍然认领到 s2。"""
    t, fail_id = await failed_blade_task()
    await start_repair(t.repo, t.job_id, repair_entry(needs_user=True), baseline=[fail_id])  # 不写回
    assert (await t.load())["plan"]["steps"][1]["arguments"]["root_chord"] == 120
    t.fc.done("cad_create_blade", {**BLADE_ARGS, "root_chord": 100})
    r = await t.sync()
    assert [row["status"] for row in r.derived.rows if row["step_id"] == "s2"] == ["COMPLETED"]
    assert r.job["state"] == "VALIDATING"


def test_修复_装配方式不再是可自行调整的参数_改了要用户确认_缺省和显式fuse视为相同():
    asm_args = assembly_plan("fuse", 1)["steps"][4]["arguments"]
    base = {"diagnosis": "d", "strategy": "parameter", "can_auto_repair": True, "needs_user": False, "actions": []}

    def check(original: dict[str, Any], retry: dict[str, Any]) -> dict[str, Any]:
        failed = {"step_id": "asm", "tool": "cad_assemble", "arguments": original}
        out = check_repair({**base, "retry_step": {"step_id": "asm", "arguments": retry}}, failed_step=failed, document=DOC)
        return out

    # fuse -> compound：要用户确认，原因里写明实体数会变
    out = check(asm_args, {**asm_args, "mode": "compound"})
    assert out["errors"] == []
    assert out["repair"]["needs_user"] is True
    assert any("fuse" in r and "compound" in r and "实体数" in r for r in out["repair"]["reasons"])

    # compound -> fuse 同样要确认
    compound = {**asm_args, "mode": "compound"}
    assert check(compound, asm_args)["repair"]["needs_user"] is True

    # 原来没写 mode（缺省就是 fuse），改成显式 fuse 不算改动：要变的是别的参数时才会有原因
    no_mode = {k: v for k, v in asm_args.items() if k != "mode"}
    explicit = check(no_mode, {**asm_args, "mode": "fuse", "assembly_name": "Asm2"})
    assert not any("装配方式" in r for r in explicit["repair"]["reasons"])



@arun
async def test_修复_装配方式改了_同意后回写_实体数期望按新计划重算():
    t = await setup(assembly_plan("fuse", 1))
    for step in assembly_plan("fuse", 1)["steps"][:5]:
        t.fc.done_step(step)
    fail_id = t.fc.fail("cad_validate", assembly_plan("fuse", 1)["steps"][5]["arguments"], "几何检查未通过：实体数量 3，期望 1")
    assert (await t.sync()).job["state"] == "FAILED"

    new_args = {**assembly_plan("fuse", 1)["steps"][4]["arguments"], "mode": "compound"}
    entry = repair_entry(step_id="asm", needs_user=True, retry_step={"step_id": "asm", "arguments": new_args})
    await start_repair(t.repo, t.job_id, entry, baseline=[fail_id])
    # 还没同意：计划原样，提示要求先问用户
    job = await t.load()
    assert job["plan"]["steps"][4]["arguments"]["mode"] == "fuse"
    assert job["plan"]["steps"][5]["arguments"]["expect_solids"] == 1
    assert "ask_user" in (await t.status())["hint"]
    assert "cad_approve_repair" in (await t.status())["hint"]

    done = await approve_repair(t.repo, t.job_id, "同意改成 compound")
    assert done["step_id"] == "asm"
    assert done["notes"] == ["装配方式 fuse -> compound，实体数期望 1 -> 3"]
    plan = done["job"]["plan"]
    assert plan["steps"][4]["arguments"] == new_args
    assert plan["steps"][5]["arguments"]["expect_solids"] == 3
    assert plan["validation"]["expect_solids"] == 3
    logged = done["job"]["repair_log"][-1]
    assert logged["approval_note"] == "同意改成 compound" and logged["approved_at"]
    assert "ask_user" not in (await t.status())["hint"]  # 同意之后改为提示执行

    # 按新参数重做 asm，仍然是计划里的 asm 步骤，校验作废回到待做
    t.fc.done("cad_assemble", new_args)
    r = await t.sync()
    assert [row["status"] for row in r.derived.rows if row["step_id"] == "asm"] == ["COMPLETED"]
    assert r.job["state"] == "VALIDATING"


@arun
async def test_修复_改成fuse时实体数推算不出来_期望保持原值并写明():
    t = await setup(assembly_plan("compound", 3))
    for step in assembly_plan("compound", 3)["steps"][:5]:
        t.fc.done_step(step)
    fail_id = t.fc.fail("cad_validate", assembly_plan("compound", 3)["steps"][5]["arguments"], "几何检查未通过：实体数量 1，期望 3")
    await t.sync()
    new_args = {**assembly_plan("compound", 3)["steps"][4]["arguments"], "mode": "fuse"}
    await start_repair(
        t.repo, t.job_id, repair_entry(step_id="asm", needs_user=True, retry_step={"step_id": "asm", "arguments": new_args}), baseline=[fail_id]
    )
    done = await approve_repair(t.repo, t.job_id)
    assert done["job"]["plan"]["steps"][5]["arguments"]["expect_solids"] == 3, "不悄悄放宽，也不删除"
    assert len(done["notes"]) == 1 and "推算不出来" in done["notes"][0] and "期望 3" in done["notes"][0]


@arun
async def test_同意修复_状态不对_方案不需要确认_重复同意都被拒绝_不改计划():
    # 不在 REPAIRING
    t, fail_id = await failed_blade_task()
    with pytest.raises(JobError, match="REPAIRING"):
        await approve_repair(t.repo, t.job_id)

    # 方案不需要确认：不能用同意来改计划
    await start_repair(t.repo, t.job_id, repair_entry(), baseline=[fail_id])
    after_start = (await t.load())["plan"]
    with pytest.raises(JobError, match="不需要用户确认"):
        await approve_repair(t.repo, t.job_id)
    assert (await t.load())["plan"] == after_start

    # 需要确认的方案：同意一次之后不能再同意
    t2, fail_id2 = await failed_blade_task()
    await start_repair(t2.repo, t2.job_id, repair_entry(needs_user=True), baseline=[fail_id2])
    await approve_repair(t2.repo, t2.job_id)
    with pytest.raises(JobError, match="已经记录过"):
        await approve_repair(t2.repo, t2.job_id)


@arun
async def test_同意修复_方案没有重做步骤或步骤不在计划里_只记录同意不改计划():
    t, fail_id = await failed_blade_task()
    original = copy.deepcopy((await t.load())["plan"])
    await start_repair(t.repo, t.job_id, repair_entry(needs_user=True, retry_step=None), baseline=[fail_id])
    done = await approve_repair(t.repo, t.job_id, "好")
    assert done["step_id"] is None and done["notes"] == []
    assert done["job"]["plan"] == original
    assert done["job"]["repair_log"][-1]["approved_at"]


@arun
async def test_同意修复_需要确认的方案写回的是用户同意的那一组参数_计划里其他步骤不变():
    t, fail_id = await failed_blade_task()
    original = copy.deepcopy((await t.load())["plan"])
    retry = {**BLADE_ARGS, "tip_radius": 800}  # 用户给定的尺寸，要确认
    await start_repair(t.repo, t.job_id, repair_entry(needs_user=True, retry_step={"step_id": "s2", "arguments": retry}), baseline=[fail_id])
    assert (await t.load())["plan"] == original
    done = await approve_repair(t.repo, t.job_id)
    plan = done["job"]["plan"]
    assert plan["steps"][1]["arguments"] == retry
    assert [s for i, s in enumerate(plan["steps"]) if i != 1] == [s for i, s in enumerate(original["steps"]) if i != 1]
    # 同意之前按 800 重做不会被认领，同意之后会（计划已经是 800）
    t.fc.done("cad_create_blade", retry)
    r = await t.sync()
    assert [row["status"] for row in r.derived.rows if row["step_id"] == "s2"] == ["COMPLETED"]
    assert r.job["state"] == "VALIDATING"


@arun
async def test_修复_修复动作本身又失败_回到FAILED():
    t, fail_id = await failed_blade_task()
    await start_repair(t.repo, t.job_id, repair_entry(), baseline=[fail_id])
    t.fc.fail("cad_create_blade", repair_entry()["retry_step"]["arguments"], "修复后仍然无效")
    assert (await t.sync()).job["state"] == "FAILED"


@arun
async def test_修复_没有可行方案的任务_提示停止并报告而不是执行修复():
    t, fail_id = await failed_blade_task()
    await start_repair(t.repo, t.job_id, repair_entry(can_auto_repair=False, actions=[]), baseline=[fail_id])
    await t.set_fields({"repair_log": [repair_entry(can_auto_repair=False, actions=[])]})
    status = await t.status()
    assert status["state"] == "REPAIRING"
    assert "没有可行的方案" in status["hint"]
    assert "向用户报告" in status["hint"]
    assert "按最近一次修复方案" not in status["hint"]


@arun
async def test_修复_有计划的失败提示指向修复并给出剩余次数():
    t, _ = await failed_blade_task()
    status = await t.status()
    assert "cad_propose_repair" in status["hint"]
    assert "剩余 3 次" in status["hint"]


# ---------------------------------------------------------------- 没有计划时的失败与提示


async def failed_before_plan(scene: dict[str, Any] | None) -> Task:
    repo = MemoryJobRepository()
    fc = FakeReader()
    job = await create_job(repo, request=FAN_REQUEST)
    await update_job(repo, job["job_id"], {}, state="ANALYZING")
    if scene is not None:
        await update_job(repo, job["job_id"], {"scene": scene}, state="PLANNING")
    await update_job(repo, job["job_id"], {"error": "Kimi 响应超时（300 秒）"}, state="FAILED")
    return Task(repo, fc, job["job_id"])


@arun
async def test_提示_分析阶段失败_指向重新分析_不指向修复():
    t = await failed_before_plan(None)
    hint = (await t.status())["hint"]
    assert "分析阶段失败" in hint
    assert "cad_analyze_image" in hint
    assert "不要调用 cad_propose_repair" in hint
    assert "Kimi 响应超时" in hint
    assert "剩余" not in hint


@arun
async def test_提示_规划阶段失败_尺寸都已确认_提示直接重新规划():
    confirmed = copy.deepcopy(GOOD_SCENE)
    next(d for d in confirmed["dimensions"] if d["component_id"] == "Shaft")["source"] = "user_input"
    t = await failed_before_plan(confirmed)
    hint = (await t.status())["hint"]
    assert "规划阶段失败" in hint
    assert "cad_create_plan" in hint
    assert "不必重新分析" in hint
    assert "不要调用 cad_propose_repair" in hint


@arun
async def test_提示_还有待确认的尺寸_先确认再规划():
    t = await failed_before_plan(copy.deepcopy(GOOD_SCENE))  # Shaft.diameter 还是 estimated
    hint = (await t.status())["hint"]
    assert "待确认" in hint
    assert "cad_confirm_dimensions" in hint
    assert "不要调用 cad_propose_repair" in hint


# ---------------------------------------------------------------- 重新规划的存档与累计


def first_plan() -> dict[str, Any]:
    """首次计划：9 个直接部件，含独立轮毂，叶片阵列 12 片。实体数期望 20"""
    parts = ["Casing", "NoseCone", "Shaft", "FanHub", "FanBladePattern", "Compressor", "Combustor", "Turbine", "TailCone"]
    within = {"container": ["Casing"], "components": ["NoseCone", "FanHub", "FanBladePattern", "Compressor", "Combustor", "Turbine", "TailCone"]}

    def prim(name: str) -> dict[str, Any]:
        return {
            "step_id": f"make_{name}",
            "tool": "cad_create_primitive",
            "component_id": name,
            "arguments": {"document": "Turbo", "component_name": name, "primitive_type": "cylinder", "parameters": {"radius": 10, "height": 10}},
        }

    return {
        "plan_id": "p1",
        "machine_type": "simplified_turbofan_engine",
        "units": "mm",
        "steps": [
            {"step_id": "doc", "tool": "cad_create_document", "arguments": {"document": "Turbo"}},
            prim("Casing"), prim("NoseCone"), prim("Shaft"), prim("FanHub"),
            {"step_id": "blade", "tool": "cad_create_blade", "component_id": "FanBlade", "arguments": {"document": "Turbo", "component_name": "FanBlade", "hub_radius": 10, "tip_radius": 65, "root_chord": 20, "tip_chord": 14, "thickness_ratio": 0.1, "twist_deg": 25}},
            {"step_id": "fan", "tool": "cad_create_pattern", "component_id": "FanBlade", "arguments": {"document": "Turbo", "component_name": "FanBladePattern", "source_component": "FanBlade", "count": 12}},
            prim("Compressor"), prim("Combustor"), prim("Turbine"), prim("TailCone"),
            {"step_id": "asm", "tool": "cad_assemble", "arguments": {"document": "Turbo", "assembly_name": "Asm", "components": parts, "mode": "compound"}},
            {"step_id": "val", "tool": "cad_validate", "arguments": {"document": "Turbo", "component_name": "Asm", "expect_solids": 20, "expect_bbox_diameter_mm": 140, "expect_length_mm": 300, "bbox_tolerance_ratio": 0.02, "expect_within": within}, "depends_on": ["asm"]},
            {"step_id": "exp", "tool": "cad_export", "arguments": {"document": "Turbo", "component_name": "Asm", "formats": ["FCStd", "STEP"]}, "depends_on": ["val"]},
        ],
        "validation": {"expect_solids": 20, "expect_bbox_diameter_mm": 140, "expect_length_mm": 300, "bbox_tolerance_ratio": 0.02, "expect_within": within},
        "exports": ["FCStd", "STEP"],
    }


@arun
async def test_存档_记下计划ID_失败的步骤和错误_修复次数和方案_装配部件_校验期望():
    plan = first_plan()
    job = {
        "plan": plan,
        "plan_at": "2026-11-28T11:00:00.000Z",
        "state": "FAILED",
        "repairs": 1,
        "error": "步骤 val 失败",
        "progress": {
            "doc": {"status": "COMPLETED"},
            "val": {"status": "FAILED", "error": "几何检查未通过：FanBladePattern 在 Casing 之外"},
        },
        "repair_log": [{"step_id": "val", "diagnosis": "风扇太大", "strategy": "parameter", "actions": []}],
    }
    archived = archive_plan(job, "2026-11-28T11:30:00.000Z")
    assert archived["plan_id"] == "p1"
    assert archived["repairs"] == 1
    assert archived["failures"] == [{"step_id": "val", "error": "几何检查未通过：FanBladePattern 在 Casing 之外"}]
    assert len(archived["parts"]) == 9
    assert archived["validation"]["expect_solids"] == 20
    assert archived["repair_log"][0]["diagnosis"] == "风扇太大"
    assert archived["replaced_at"] == "2026-11-28T11:30:00.000Z"


def test_修复次数_整个任务的数字是当前计划加被替换计划的():
    job = {
        "repairs": 1,
        "plan_history": [
            {"plan_id": "a", "repairs": 2, "failures": [{"step_id": "val", "error": "x"}], "parts": [1, 2]},
            {"plan_id": "b", "repairs": 0, "failures": [], "error": "y", "parts": []},
        ],
    }
    assert repairs_total(job) == 3
    assert earlier_plans(job) == [
        {"plan_id": "a", "repairs": 2, "failed_step": "val", "error": "x", "parts": 2},
        {"plan_id": "b", "repairs": 0, "failed_step": None, "error": "y", "parts": 0},
    ]
    assert repairs_total({"repairs": 1}) == 1
    assert earlier_plans({}) == []


@arun
async def test_概况_重新规划之后最终计划修复0次_整个任务另算并写出被替换计划的失败():
    t = await setup(PLAN)
    await t.set_fields(
        {
            "repairs": 0,
            "plan_history": [
                {"plan_id": "p1", "repairs": 1, "failures": [{"step_id": "val", "error": "几何检查未通过"}], "parts": [1, 2, 3, 4, 5, 6, 7, 8, 9]},
            ],
        }
    )
    status = await t.status()
    assert status["repairs"] == 0
    assert status["replans"] == 1
    assert status["repairs_total"] == 1
    assert status["earlier_plans"] == [{"plan_id": "p1", "repairs": 1, "failed_step": "val", "error": "几何检查未通过", "parts": 9}]
    assert status["repairs_left"] == MAX_REPAIRS


@arun
async def test_概况_第一次规划没有旧计划_不显示重新规划():
    t = await setup(PLAN)
    status = await t.status()
    assert status["replans"] == 0
    assert status["repairs_total"] == 0
    assert status["earlier_plans"] == []


# ---------------------------------------------------------------- 状态与提示的常用组合


@arun
async def test_提示_COMPLETED_没有启用闸门时_建议可以看预览效果():
    t = await setup(PLAN)
    for step in PLAN["steps"][:4]:
        t.fc.done_step(step)
    await t.sync()
    status = await t.status()
    assert status["state"] == "COMPLETED"
    assert "想看效果可调用 cad_review_preview" in status["hint"]


@arun
async def test_提示_COMPLETED_用户接受问题时_汇报要写明问题():
    t = await gate_task()
    render_id = await build_hub(t)
    t.fc.done_step(GATE_VALIDATE_STEP)
    await t.set_fields(
        {
            "reviews": [review_record(render_id, BAD_REVIEW)],
            "review_decision": {"fc_job_id": render_id, "decision": "accepted", "note": "", "at": iso_ms(time.time() * 1000)},
        }
    )
    t.fc.done_step(GATE_EXPORT_STEP)
    status = await t.status()
    assert status["state"] == "COMPLETED"
    assert "预览自评发现的问题已由用户接受" in status["hint"]


def test_概况_不可信的监控_进度来自上次同步的记录():
    job = {
        "job_id": "job-000000000000",
        "state": "MODELING",
        "request": "x",
        "updated_at": "2026-12-01T00:00:00.000Z",
        "plan": PLAN,
        "progress": {"s1": {"status": "COMPLETED", "attempts": 1}},
        "scene": None,
        "repairs": 0,
        "repair_log": [],
        "plan_history": [],
        "extra_jobs": [],
        "error": None,
    }
    status = job_summary(job, None, available=False, problem="读不到 FreeCAD 任务目录 jobs/")
    assert status["monitoring"] is False
    assert status["monitor_problem"] == "读不到 FreeCAD 任务目录 jobs/"
    assert status["steps_completed"] == 1
    assert "不可信" in status["hint"]
