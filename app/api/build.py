"""规划与建模路由：规划（后台）、提交到 FreeCAD 节点、轮询结果。

流程：
1. POST /api/sessions/{id}/plan：用最近一次分析结果调用 create_plan，经 check_plan 校验，后台运行。
2. POST /api/sessions/{id}/build：把最近一次通过校验的规划按顺序提交到 FreeCAD 节点，后台轮询直到结束。
3. GET  /api/sessions/{id}/build/{task_id}：返回任务状态；规划任务返回 plan 和 layout_warnings（布局预检，
   只提示，不拦截建模），建模任务返回每一步的结果。

状态只保存在进程内（app.state.analysis_tasks），重启后丢失，和分析任务的限制一致。
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, Field

from app.api.deps import SessionId, SessionRepo, SettingsDep, require_active_session
from app.config import Settings
from app.contracts import (
    check_plan,
    layout_conflicts,
    normalize_plan,
    pending_confirmations,
)
from app.llm.agents import create_plan
from app.llm.errors import LLMError
from app.observability import cls as cls_log
from app.sandbox.client import SandboxError
from app.sandbox.ssh import NodeTarget, SshSandboxClient
from app.services import node_jobs, repair_flow
from app.services.analysis_jobs import COMPLETED, FAILED, RUNNING, AnalysisTaskRegistry
from app.services.build_admission import BuildRejected, check_build_admission
from app.services.build_failure import describe_failure
from app.services.node_review import MAX_REPAIRS, load_preview_images, review_gate
from app.services.plan_fallbacks import (
    fill_scene_defaults,
    filter_assembly_constraints,
    with_unique_document,
)
from app.storage.attachments import sniff_media_type

router = APIRouter(prefix="/api/sessions", tags=["build"])

BUILD_TASK_ID_PATTERN = r"^(plan|build)-[0-9a-f]{12}$"
# 节点上 worker 的数据根，与 deploy/freecad-node/guard.py 的 AICAD_DATA_DIR 默认值一致。
DEFAULT_NODE_DATA_ROOT = "/opt/freecad-node/data/freecad"

_TASK_NOT_FOUND_MESSAGE = "任务不存在，或不属于本会话"
_NODE_NOT_CONFIGURED_MESSAGE = (
    "FreeCAD 节点未配置，请设置 FREECAD_NODE_HOST、FREECAD_NODE_KEY_PATH、FREECAD_NODE_KNOWN_HOSTS 后重启服务"
)
_NO_SCENE_MESSAGE = "请先完成看图分析，再生成规划"
_NO_PLAN_MESSAGE = "请先生成规划，再开始建模"
_PENDING_DIMENSIONS_MESSAGE = "还有待确认的尺寸，请先确认后再生成规划"
_PLAN_FAILED_MESSAGE = "规划失败，请稍后重试"
_PLAN_INVALID_MESSAGE = "规划没有通过校验，请重新生成"
_BUILD_FAILED_MESSAGE = "建模失败，请稍后重试"
_NODE_FAILED_MESSAGE = "FreeCAD 节点暂时不可用，请稍后重试"
_BUILD_TIMEOUT_MESSAGE = "建模超时，节点可能仍在执行，请稍后查看节点状态"

POLL_INTERVAL_S = 2.0
# 整批建模的总等待上限。单步默认超时 600 秒，这里给一个宽松的上限。
BUILD_MAX_WAIT_S = 60 * 60
# 轮询建模时，每隔这么多轮顺便刷新一次排队位置。位置只是提示，不必每轮都读。
QUEUE_REFRESH_EVERY_POLLS = 2
# 读取节点结果时，连续这么多轮因为传输失败（ssh 连不上、超时）读不到，才判整批建模失败。
# 节点上的步骤不受轮询影响，会继续执行；一次 ssh 抖动不应该让整批作废。成功读到一次就清零。
POLL_MAX_TRANSIENT_FAILURES = 5
# 只有这几类 SandboxError 可能是暂时的，值得下一轮再试。配置错误、拒绝执行等重试也不会好。
_TRANSIENT_NODE_ERRORS = ("sandbox", "timeout")


class BuildTaskOut(BaseModel):
    task_id: str
    status: str


class BuildTaskStatus(BaseModel):
    task_id: str
    status: str
    plan: dict[str, Any] | None = None
    layout_warnings: list[dict[str, Any]] = Field(default_factory=list)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    failure: dict[str, Any] | None = None
    ok: bool | None = None
    error: str | None = None
    queue_ahead: int | None = None


class _PlanInvalid(Exception):
    """规划没有通过 check_plan。消息是固定文案，不带模型原文。"""


def _node_target(settings: Settings) -> NodeTarget:
    target = NodeTarget(
        host=settings.freecad_node_host,
        key_path=settings.freecad_node_key_path,
        known_hosts=settings.freecad_node_known_hosts,
        user=settings.freecad_node_user,
    )
    if target.missing():
        raise HTTPException(status_code=503, detail=_NODE_NOT_CONFIGURED_MESSAGE)
    return target


def _node_data_root() -> str:
    return os.environ.get("AICAD_NODE_DATA_DIR") or DEFAULT_NODE_DATA_ROOT


def _latest_scene(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """最近一条助手消息里的 Scene。分析结果以 JSON 文本存在 messages 里。"""
    import json

    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        try:
            value = json.loads(message["content"])
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(value, dict):
            return value
    return None


def _latest_user_text(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            return str(message.get("content", ""))
    return ""


def _plan_fail_message(exc: Exception) -> str:
    if isinstance(exc, _PlanInvalid):
        return _PLAN_INVALID_MESSAGE
    if isinstance(exc, LLMError):
        return str(exc) or _PLAN_FAILED_MESSAGE
    return _PLAN_FAILED_MESSAGE


def _build_fail_message(exc: Exception) -> str:
    if isinstance(exc, SandboxError):
        return _NODE_FAILED_MESSAGE
    if isinstance(exc, TimeoutError):
        return _BUILD_TIMEOUT_MESSAGE
    return _BUILD_FAILED_MESSAGE


@router.post("/{session_id}/plan", status_code=202, response_model=BuildTaskOut)
async def create_plan_task(
    session_id: SessionId,
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> dict[str, Any]:
    """用最近一次分析结果生成建模规划。后台运行，结果用 GET .../build/{task_id} 轮询。"""
    await require_active_session(repo, session_id)
    task_id = await start_plan_for_session(request, repo, session_id, settings)
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    record = registry.get(task_id, session_id)
    return {"task_id": task_id, "status": record.status if record else "running"}


async def start_plan_for_session(request: Request, repo: Any, session_id: str, settings: Settings) -> str:
    """启动一次规划任务并返回任务 ID。手动规划和尺寸清零后的自动规划共用这段逻辑。

    需要本会话已有分析结果，否则抛出 HTTPException(409)。调用方负责先校验会话存在。
    """
    messages = await repo.list_messages(session_id)
    scene = _latest_scene(messages)
    if scene is None:
        raise HTTPException(status_code=409, detail=_NO_SCENE_MESSAGE)
    # 待确认的估算或未知尺寸必须先由用户确认，否则规划会用未经确认的数值。自动规划在清零后调用，不受影响。
    if pending_confirmations(scene):
        raise HTTPException(status_code=409, detail=_PENDING_DIMENSIONS_MESSAGE)
    request_text = _latest_user_text(messages)
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    holder: dict[str, Any] = {}

    async def work() -> dict[str, Any]:
        # 代码兜底 1：Scene 里不可用的尺寸补成估算的正值，避免模型把 0 原样写进工具参数。
        filled_scene, _ = fill_scene_defaults(scene)
        result = await create_plan(scene=filled_scene, request=request_text, settings=settings)
        # 代码兜底 2：装配约束只保留 coaxial、fixed、offset，去掉 contains 等关系。
        candidate, _ = filter_assembly_constraints(result.value)
        checked = check_plan(candidate)
        if checked["errors"]:
            raise _PlanInvalid()
        # check_plan 只校验，不改写。normalize_plan 按计划的阵列展开推算实体数期望值，
        # 并补上包含检查。跳过它会让模型写的错误期望原样进入节点。
        plan = normalize_plan(checked["plan"], filled_scene)["plan"]
        # 布局预检只提示，不拦截建模，也不改计划。在任务标为完成前写入记录，轮询到完成时一定能读到。
        holder["record"].layout_warnings = layout_conflicts(plan)
        return plan

    record = registry.start(session_id, work, _plan_fail_message, kind="plan")
    holder["record"] = record
    # 把生成规划时用的需求和 Scene 存在规划记录上，建模与自评沿用这一份，不再重新从会话里取。
    record.request = request_text
    record.scene = scene
    return record.task_id



@router.post("/{session_id}/build", status_code=202, response_model=BuildTaskOut)
async def start_build(
    session_id: SessionId,
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> dict[str, Any]:
    """把最近一次通过校验的规划提交到 FreeCAD 节点执行。后台提交并轮询。"""
    await require_active_session(repo, session_id)
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    plan = registry.latest_plan(session_id)
    if plan is None:
        raise HTTPException(status_code=409, detail=_NO_PLAN_MESSAGE)
    target = _node_target(settings)
    client = SshSandboxClient(target)
    data_root = _node_data_root()

    # 准入检查之后到 registry.start 之间不能有 await，否则并发请求可能同时通过检查。
    client_addr = request.client.host if request.client else ""
    try:
        check_build_admission(
            registry,
            session_id=session_id,
            client=client_addr,
            max_active=settings.build_max_active,
            max_per_client=settings.build_max_per_client,
        )
    except BuildRejected as rejected:
        headers = {"Retry-After": str(rejected.retry_after_s)} if rejected.retry_after_s else None
        raise HTTPException(status_code=rejected.status_code, detail=rejected.detail, headers=headers) from None

    # 每次建模使用新的文档名，避免覆盖节点上已有的 FCStd（cad_create_document 默认 overwrite=false）。
    build_plan, document = with_unique_document(plan)

    async def work() -> dict[str, Any]:
        steps = [(step["tool"], step["arguments"]) for step in build_plan["steps"]]
        _, jobs = await node_jobs.submit_steps(client, data_root, steps)
        return await _wait_for_jobs(client, data_root, jobs, on_queue=lambda ahead: setattr(holder["record"], "queue_ahead", ahead))

    holder: dict[str, Any] = {}
    record = registry.start(session_id, work, _build_fail_message, kind="build")
    holder["record"] = record
    record.client = client_addr
    record.plan = build_plan
    record.document = document
    # 修复和预览自评需要的需求原文与 Scene，从生成规划时保存的记录上取，建模后用户新发的消息不影响。
    planned = registry.latest_plan_record(session_id)
    record.request = planned.request if planned else ""
    record.scene = planned.scene if planned else {}
    return {"task_id": record.task_id, "status": record.status}


async def _wait_for_jobs(
    client: SshSandboxClient,
    data_root: str,
    jobs: list[dict[str, Any]],
    on_queue: Callable[[int | None], None] | None = None,
) -> dict[str, Any]:
    """轮询直到整批每一步都进入终态（COMPLETED、FAILED 或 CANCELLED）。

    已经进入终态的步骤不再读取：终态不会再变，每轮只读还没结束的步骤。
    传输失败（见 POLL_MAX_TRANSIENT_FAILURES）会在下一轮重试，连续失败太多次才抛出 SandboxError。
    on_queue 给出时，每隔 QUEUE_REFRESH_EVERY_POLLS 轮用它报告一次排队位置（见 _report_queue），结束时报告 None。
    """
    deadline = time.monotonic() + BUILD_MAX_WAIT_S
    finished: dict[int, dict[str, Any]] = {}
    transient_failures = 0
    polls = 0
    while True:
        if on_queue is not None and polls % QUEUE_REFRESH_EVERY_POLLS == 0:
            await _report_queue(client, data_root, jobs, finished, on_queue)
        polls += 1
        try:
            steps = await _read_steps(client, data_root, jobs, finished)
            transient_failures = 0
        except SandboxError as exc:
            transient_failures += 1
            if exc.kind not in _TRANSIENT_NODE_ERRORS or transient_failures >= POLL_MAX_TRANSIENT_FAILURES:
                raise
            if time.monotonic() > deadline:
                raise TimeoutError("建模超时") from None
            await asyncio.sleep(POLL_INTERVAL_S)
            continue
        if all(s["state"] in node_jobs.TERMINAL_STATES for s in steps):
            if on_queue is not None:
                on_queue(None)
            ok = all(s["state"] == "COMPLETED" for s in steps)
            cls_log.emit(
                "freecad_batch",
                ok=ok,
                steps=[
                    {
                        "index": s["index"],
                        "tool": s["tool"],
                        "job_id": s["job_id"],
                        "state": s["state"],
                        "error": s["error"],
                        "log_tail": s.get("log", ""),
                    }
                    for s in steps
                ],
            )
            return {"ok": ok, "steps": steps}
        if time.monotonic() > deadline:
            raise TimeoutError("建模超时")
        await asyncio.sleep(POLL_INTERVAL_S)


async def _read_steps(
    client: SshSandboxClient,
    data_root: str,
    jobs: list[dict[str, Any]],
    finished: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """读一轮各步骤的状态，按步骤序号返回。进入终态的步骤记入 finished，之后直接取用。

    一轮中途传输失败会抛出 SandboxError，这一轮已经读到的终态步骤仍然保留在 finished 里。
    """
    steps: list[dict[str, Any]] = []
    for job in jobs:
        cached = finished.get(job["index"])
        if cached is not None:
            steps.append(cached)
            continue
        raw = await node_jobs.read_result(client, data_root, job["job_id"])
        state = "QUEUED" if raw is None else raw.get("state", "QUEUED")
        step = {
            "index": job["index"],
            "tool": job["tool"],
            "job_id": job["job_id"],
            "state": state,
            "error": None if raw is None else raw.get("error"),
            # 结果里有渲染出的预览文件列表（cad_render_preview），自评要读它。
            "result": None if raw is None else raw.get("result"),
        }
        if state == "FAILED":
            step["log"] = await node_jobs.read_log_tail(client, data_root, job["job_id"])
        if state in node_jobs.TERMINAL_STATES:
            finished[job["index"]] = step
        steps.append(step)
    return steps


async def _report_queue(
    client: SshSandboxClient,
    data_root: str,
    jobs: list[dict[str, Any]],
    finished: dict[int, dict[str, Any]],
    on_queue: Callable[[int | None], None],
) -> None:
    """读队列并报告本批排在多少步之后。读取失败只忽略：排队位置是提示，不能让建模因此失败。

    本批已经结束的步骤不会再出现在队列里，所以只拿还没结束的步骤去队列里找。
    """
    pending = [job["job_id"] for job in jobs if job["index"] not in finished]
    if not pending:
        return
    try:
        on_queue(await node_jobs.queue_ahead(client, data_root, pending))
    except SandboxError:
        return


@router.get("/{session_id}/build/{task_id}", response_model=BuildTaskStatus)
async def get_build_task(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=BUILD_TASK_ID_PATTERN)],
    request: Request,
    repo: SessionRepo,
) -> dict[str, Any]:
    """查询规划或建模任务。规划完成时 plan 有值；建模完成时 steps 与 ok 有值。"""
    await require_active_session(repo, session_id)
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    record = registry.get(task_id, session_id)
    if record is None:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND_MESSAGE)
    done = record.status == COMPLETED
    if record.kind == "plan":
        return {
            "task_id": record.task_id,
            "status": record.status,
            "plan": record.result if done else None,
            "layout_warnings": record.layout_warnings if done else [],
            "error": record.error,
        }
    if record.kind == "build":
        if done and isinstance(record.result, dict):
            steps = record.result.get("steps", [])
            return {
                "task_id": record.task_id,
                "status": record.status,
                "plan": record.plan,
                "steps": steps,
                "failure": describe_failure(steps, record.plan),
                "ok": record.result.get("ok"),
                "error": None,
            }
        return {
            "task_id": record.task_id,
            "status": record.status,
            "plan": record.plan,
            "steps": [],
            "ok": False if record.status == FAILED else None,
            "error": record.error,
            "queue_ahead": record.queue_ahead if record.status == RUNNING else None,
        }
    raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND_MESSAGE)


class RepairOut(BaseModel):
    """修复方案。ok 为 false 时 error 说明原因，repair 为空。"""

    ok: bool
    task_id: str
    repair: dict[str, Any] | None = None
    repairs: int
    repairs_left: int
    limit_reached: bool = False
    error: str | None = None


class ReviewOut(BaseModel):
    """预览自评结论。review 为模型给出的结论；gate 为导出闸门状态。"""

    ok: bool
    task_id: str
    review: dict[str, Any] | None = None
    gate: str
    error: str | None = None


class ReviewDecisionIn(BaseModel):
    """用户对预览自评的决定。"""

    decision: Literal["accepted", "skipped"]


def _build_record(request: Request, session_id: str, task_id: str) -> Any:
    """取出本会话的建模任务。规划任务或其他会话的任务都视为不存在。"""
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    record = registry.get(task_id, session_id)
    if record is None or record.kind != "build":
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND_MESSAGE)
    return record


def _build_steps(record: Any) -> list[dict[str, Any]]:
    """建模结果里的每一步。建模未完成或没有结果时返回空列表。"""
    if not isinstance(record.result, dict):
        return []
    return list(record.result.get("steps", []))


def _scene_of(record: Any) -> dict[str, Any]:
    """任务对应的 Scene。没有时返回空 Scene，只用于自评摘要。"""
    return dict(record.scene or {"machine_type": "", "components": [], "dimensions": []})


def _render_files(record: Any) -> list[dict[str, Any]]:
    """最近一次成功的 cad_render_preview 的文件列表。没有渲染时返回空列表。"""
    for step in reversed(_build_steps(record)):
        if step.get("tool") == "cad_render_preview" and step.get("state") == "COMPLETED":
            return list((step.get("result") or {}).get("files", []))
    return []


async def _failed_log(client: SshSandboxClient, data_root: str, steps: list[dict[str, Any]]) -> str:
    """第一个失败步骤的日志末尾。没有失败步骤或读取失败时返回空串。"""
    failed = next((s for s in steps if s.get("state") == "FAILED"), None)
    if failed is None or not failed.get("job_id"):
        return ""
    return await node_jobs.read_log_tail(client, data_root, failed["job_id"])


@router.post("/{session_id}/build/{task_id}/repair", response_model=RepairOut)
async def propose_repair_route(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=BUILD_TASK_ID_PATTERN)],
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> dict[str, Any]:
    """对失败的建模任务生成修复方案，经 check_repair 校验。通过后记入任务的修复记录并占用一次修复次数。

    同步返回方案。调用方按方案重做步骤，不在这里自动执行。
    """
    await require_active_session(repo, session_id)
    record = _build_record(request, session_id, task_id)
    # 节点上某一步失败时，任务状态仍是 COMPLETED，失败信息在步骤结果里，所以以步骤为准判断。
    steps = _build_steps(record)
    if repair_flow.find_failed_step(steps) is None:
        raise HTTPException(status_code=409, detail="只有失败的建模任务才需要修复")
    if record.plan is None:
        raise HTTPException(status_code=409, detail="没有可修复的建模步骤")
    target = _node_target(settings)
    client = SshSandboxClient(target)
    data_root = _node_data_root()
    log = await _failed_log(client, data_root, steps)
    left = MAX_REPAIRS - record.repairs
    try:
        out = await repair_flow.propose(
            plan=record.plan,
            steps=steps,
            request=record.request,
            repairs=record.repairs,
            repair_log=record.repair_log,
            log=log,
            settings=settings,
        )
    except repair_flow.RepairLimit as exc:
        return {"ok": False, "task_id": record.task_id, "repairs": record.repairs, "repairs_left": 0, "limit_reached": True, "error": str(exc)}
    except repair_flow.RepairRejected as exc:
        return {"ok": False, "task_id": record.task_id, "repairs": record.repairs, "repairs_left": left, "error": str(exc)}
    except LLMError as exc:
        return {"ok": False, "task_id": record.task_id, "repairs": record.repairs, "repairs_left": left, "error": str(exc) or _PLAN_FAILED_MESSAGE}

    record.repair_log = [*record.repair_log, out["entry"]][-10:]
    if repair_flow.consumes_repair(out["repair"]):
        record.repairs += 1
    return {
        "ok": True,
        "task_id": record.task_id,
        "repair": out["repair"],
        "repairs": record.repairs,
        "repairs_left": MAX_REPAIRS - record.repairs,
    }


@router.post("/{session_id}/build/{task_id}/review", response_model=ReviewOut)
async def review_preview_route(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=BUILD_TASK_ID_PATTERN)],
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> dict[str, Any]:
    """对建模结果的预览图做视觉自评，经 check_review 校验后记入任务记录。

    自评只记录结论，不改变任务状态。导出闸门由 gate 字段给出。
    """
    await require_active_session(repo, session_id)
    record = _build_record(request, session_id, task_id)
    if record.status != COMPLETED or record.plan is None:
        raise HTTPException(status_code=409, detail="请等建模完成后再做预览检查")
    files = _render_files(record)
    if not files:
        return {"ok": False, "task_id": record.task_id, "gate": review_gate(None, record.review_decision)["status"], "error": "还没有渲染过预览，先渲染预览再检查"}
    steps = _build_steps(record)
    render_index = max(s["index"] for s in steps if s.get("tool") == "cad_render_preview" and s.get("state") == "COMPLETED")
    if repair_flow.stale_render(steps, render_index):
        return {"ok": False, "task_id": record.task_id, "gate": review_gate(None, record.review_decision)["status"], "error": "预览之后模型又被修改过，这些图已经过时，请重新渲染预览"}
    target = _node_target(settings)
    client = SshSandboxClient(target)
    data_root = _node_data_root()

    async def read(path: str) -> bytes:
        return await node_jobs.read_file(client, path)

    images = await load_preview_images(read, data_root, files, sniff_media_type)
    if not images:
        return {"ok": False, "task_id": record.task_id, "gate": review_gate(None, record.review_decision)["status"], "error": "预览文件读不到或不是有效的 PNG，请重新渲染预览"}
    try:
        out = await repair_flow.review(request=record.request, scene=_scene_of(record), images=images, settings=settings)
    except repair_flow.ReviewRejected as exc:
        return {"ok": False, "task_id": record.task_id, "gate": review_gate(None, record.review_decision)["status"], "error": str(exc)}
    except LLMError as exc:
        return {"ok": False, "task_id": record.task_id, "gate": review_gate(None, record.review_decision)["status"], "error": str(exc) or _PLAN_FAILED_MESSAGE}

    entry = {"views": out["views"], **out["review"]}
    record.reviews = [*record.reviews, entry][-10:]
    gate = review_gate(out["review"], record.review_decision)
    return {"ok": True, "task_id": record.task_id, "review": out["review"], "gate": gate["status"]}


@router.post("/{session_id}/build/{task_id}/review-decision", response_model=ReviewOut)
async def review_decision_route(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=BUILD_TASK_ID_PATTERN)],
    body: ReviewDecisionIn,
    request: Request,
    repo: SessionRepo,
) -> dict[str, Any]:
    """用户对预览自评的决定：accepted 接受现状，skipped 跳过检查。两者都放行导出闸门。"""
    await require_active_session(repo, session_id)
    record = _build_record(request, session_id, task_id)
    record.review_decision = body.decision
    last = record.reviews[-1] if record.reviews else None
    gate = review_gate(last, body.decision)
    return {"ok": True, "task_id": record.task_id, "review": last, "gate": gate["status"]}


# 公开给其他路由模块（如 app/api/files.py）使用。内部名保留，行为不变。
build_record = _build_record
node_data_root = _node_data_root
node_target = _node_target
