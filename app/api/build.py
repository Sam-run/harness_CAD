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
import logging
import os
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, Field

from app.api.analysis import reference_images
from app.api.deps import SessionId, SessionRepo, SettingsDep, require_active_session
from app.config import Settings
from app.contracts import (
    check_plan,
    component_size_conflicts,
    connectivity_conflicts,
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
from app.services.export_gate import split_exports
from app.services.limitations import (
    LIMITATIONS_NOT_ACCEPTED_MESSAGE,
    pending_limitations,
)
from app.services.node_review import MAX_REPAIRS, load_preview_images, review_gate
from app.services.plan_fallbacks import (
    fill_scene_defaults,
    filter_assembly_constraints,
    with_unique_document,
)
from app.storage.attachments import sniff_media_type

logger = logging.getLogger(__name__)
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
EXPORT_BLOCKED_MESSAGE = "预览自评还没有放行：自评通过，或选择接受现状、跳过检查后才能导出"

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
    # 建模任务的预览自评与导出（复盘 P5）。gate 是导出闸门状态，review 是最近一次自评结论。
    gate: str | None = None
    review: dict[str, Any] | None = None
    # 交付文件（FCStd、STEP、STL）是否已导出。旧任务建模时一起导出，为 true。
    exported: bool | None = None
    reviewing: bool = False
    exporting: bool = False
    review_error: str | None = None
    export_error: str | None = None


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
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    # Scene 里有做不到或只能近似的部分时，用户必须先看到并接受（复盘 P1）。排在尺寸确认之前检查。
    if pending_limitations(scene, registry.latest_analysis_record(session_id), messages):
        raise HTTPException(status_code=409, detail=LIMITATIONS_NOT_ACCEPTED_MESSAGE)
    # 待确认的估算或未知尺寸必须先由用户确认，否则规划会用未经确认的数值。自动规划在清零后调用，不受影响。
    if pending_confirmations(scene):
        raise HTTPException(status_code=409, detail=_PENDING_DIMENSIONS_MESSAGE)
    request_text = _latest_user_text(messages)
    holder: dict[str, Any] = {}
    # 规划看原图（复盘 P3b）默认关闭，AICAD_PLAN_WITH_IMAGES=1 打开。图只用来判断相对位置和连接关系。
    with_images = settings.plan_with_images
    storage = getattr(request.app.state, "storage", None)

    async def work() -> dict[str, Any]:
        # 代码兜底 1：Scene 里不可用的尺寸补成估算的正值，避免模型把 0 原样写进工具参数。
        filled_scene, _ = fill_scene_defaults(scene)
        # 只在开启且读到图时才传 images，关闭时调用与原来完全一致。
        images = await reference_images(repo, storage, session_id) if with_images else []
        extra = {"images": images} if images else {}
        result = await create_plan(scene=filled_scene, request=request_text, settings=settings, **extra)
        # 代码兜底 2：装配约束只保留 coaxial、fixed、offset，去掉 contains 等关系。
        candidate, _ = filter_assembly_constraints(result.value)
        checked = check_plan(candidate)
        if checked["errors"]:
            raise _PlanInvalid()
        # check_plan 只校验，不改写。normalize_plan 按计划的阵列展开推算实体数期望值，
        # 并补上包含检查。跳过它会让模型写的错误期望原样进入节点。
        plan = normalize_plan(checked["plan"], filled_scene)["plan"]
        # 布局预检只提示，不拦截建模，也不改计划。在任务标为完成前写入记录，轮询到完成时一定能读到。
        # 依次是：放不进容器、关系要求相连却分开了（P3a）、部件尺寸与 Scene 对不上（P4）。
        holder["record"].layout_warnings = [
            *layout_conflicts(plan),
            *connectivity_conflicts(plan, filled_scene),
            *component_size_conflicts(plan, filled_scene),
        ]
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
    # 交付格式的导出等预览自评放行后再提交（复盘 P5）。第一批只有建模、渲染、校验和查看器用的 GLB。
    run_plan, deferred = split_exports(build_plan)
    cut = deferred[0] if deferred else len(run_plan["steps"])
    storage = getattr(request.app.state, "storage", None)

    async def work() -> dict[str, Any]:
        steps = [(step["tool"], step["arguments"]) for step in run_plan["steps"][:cut]]
        _, jobs = await node_jobs.submit_steps(client, data_root, steps)
        result = await _wait_for_jobs(client, data_root, jobs, on_queue=lambda ahead: setattr(holder["record"], "queue_ahead", ahead))
        current = holder["record"]
        if result["ok"] and current.pending_export is not None:
            # 建模成功后自动自评，放行后自动导出。标记在任务标为完成之前写入，轮询到完成时一定能看到“正在自评”。
            # 后台工作在本任务结束后才开始运行，那时 record.result 已经是这次的结果。
            current.reviewing = True
            registry.spawn(lambda: _review_then_export(registry, current, settings, repo, storage))
        return result

    holder: dict[str, Any] = {}
    record = registry.start(session_id, work, _build_fail_message, kind="build")
    holder["record"] = record
    record.client = client_addr
    record.plan = run_plan
    record.document = document
    record.pending_export = cut if deferred else None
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
            last = _last_review(record)
            return {
                "task_id": record.task_id,
                "status": record.status,
                "plan": record.plan,
                "steps": steps,
                "failure": describe_failure(steps, record.plan),
                "ok": record.result.get("ok"),
                "error": None,
                "gate": review_gate(last, record.review_decision)["status"],
                "review": last,
                "exported": record.pending_export is None,
                "reviewing": record.reviewing,
                "exporting": record.exporting,
                "review_error": record.review_error,
                "export_error": record.export_error,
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


def _last_review(record: Any) -> dict[str, Any] | None:
    """最近一次自评结论。reviews 里每条还带 views，这里只给结论字段，与 /review 的返回一致。"""
    if not record.reviews:
        return None
    return {k: v for k, v in record.reviews[-1].items() if k != "views"}


def _gate_of(record: Any) -> str:
    return review_gate(_last_review(record), record.review_decision)["status"]


async def _run_review(
    record: Any,
    settings: Settings,
    repo: Any,
    storage: Any | None,
    session_id: str,
) -> tuple[bool, str | None]:
    """读预览图，连同用户原图一起做视觉自评，结论记入任务。返回 (是否完成, 没完成的原因)。

    原图放在第一张（复盘 P5）：只看渲染图时，弧形耳挂变成方棒阶梯也看不出和原图不一样。
    原图读不到时退回只看渲染图，不让自评因此失败。
    """
    steps = _build_steps(record)
    files = _render_files(record)
    if not files:
        return False, "还没有渲染过预览，先渲染预览再检查"
    render_index = max(s["index"] for s in steps if s.get("tool") == "cad_render_preview" and s.get("state") == "COMPLETED")
    if repair_flow.stale_render(steps, render_index):
        return False, "预览之后模型又被修改过，这些图已经过时，请重新渲染预览"
    client = SshSandboxClient(_node_target(settings))
    data_root = _node_data_root()

    async def read(path: str) -> bytes:
        return await node_jobs.read_file(client, path)

    images = await load_preview_images(read, data_root, files, sniff_media_type)
    if not images:
        return False, "预览文件读不到或不是有效的 PNG，请重新渲染预览"
    references = await reference_images(repo, storage, session_id)
    try:
        out = await repair_flow.review(
            request=record.request, scene=_scene_of(record), images=images, references=references, settings=settings
        )
    except repair_flow.ReviewRejected as exc:
        return False, str(exc)
    except LLMError as exc:
        return False, str(exc) or _PLAN_FAILED_MESSAGE
    entry = {"views": out["views"], **out["review"]}
    record.reviews = [*record.reviews, entry][-10:]
    return True, None


async def _submit_export(record: Any, settings: Settings) -> None:
    """提交延后的导出步骤并等它们结束，结果并入任务的步骤列表。失败时记 export_error，不影响已建好的模型。"""
    cut = record.pending_export
    if cut is None or record.plan is None:
        return
    client = SshSandboxClient(_node_target(settings))
    data_root = _node_data_root()
    pending = record.plan["steps"][cut:]
    steps = [(step["tool"], step["arguments"]) for step in pending]
    try:
        _, jobs = await node_jobs.submit_steps(client, data_root, steps)
        # 导出批的步骤序号接在第一批后面，与 plan["steps"] 的下标一一对应。
        for job in jobs:
            job["index"] += cut
        out = await _wait_for_jobs(client, data_root, jobs)
    except (SandboxError, TimeoutError) as exc:
        record.export_error = _build_fail_message(exc)
        return
    result = record.result if isinstance(record.result, dict) else {"ok": True, "steps": []}
    record.result = {"ok": result["ok"] and out["ok"], "steps": [*result["steps"], *out["steps"]]}
    if out["ok"]:
        record.pending_export = None
        record.export_error = None
    else:
        record.export_error = "导出没有全部完成，可以重试导出"


async def _export_if_open(registry: AnalysisTaskRegistry, record: Any, settings: Settings) -> None:
    """闸门放行且还有导出没做时，提交导出。同一任务同时只有一个导出在跑。"""
    if record.exporting or record.pending_export is None or not review_gate(_last_review(record), record.review_decision)["open"]:
        return
    record.exporting = True
    try:
        await _submit_export(record, settings)
    finally:
        record.exporting = False
        registry.persist(record)


async def _review_then_export(
    registry: AnalysisTaskRegistry,
    record: Any,
    settings: Settings,
    repo: Any,
    storage: Any | None,
) -> None:
    """建模成功后的后台工作：自评，通过则导出；不通过则停在闸门，等用户决定。"""
    try:
        record.review_error = None
        done, reason = await _run_review(record, settings, repo, storage, record.session_id)
        if not done:
            record.review_error = reason
            return
        await _export_if_open(registry, record, settings)
    except Exception:
        logger.exception("建模任务 %s 自动自评失败", record.task_id)
        record.review_error = "自评没有完成，请重试"
    finally:
        record.reviewing = False
        registry.persist(record)


@router.post("/{session_id}/build/{task_id}/review", response_model=ReviewOut)
async def review_preview_route(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=BUILD_TASK_ID_PATTERN)],
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> dict[str, Any]:
    """对建模结果的预览图做视觉自评，经 check_review 校验后记入任务记录。

    建模成功后后台会自动自评一次；这个接口用于自动自评没完成时重试，或用户想再评一次。
    自评通过且还有导出没做时，同时触发导出。导出闸门由 gate 字段给出。
    """
    await require_active_session(repo, session_id)
    record = _build_record(request, session_id, task_id)
    if record.status != COMPLETED or record.plan is None:
        raise HTTPException(status_code=409, detail="请等建模完成后再做预览检查")
    if record.reviewing:
        raise HTTPException(status_code=409, detail="正在自评，请稍候")
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    storage = getattr(request.app.state, "storage", None)
    record.reviewing = True
    try:
        done, reason = await _run_review(record, settings, repo, storage, session_id)
    finally:
        record.reviewing = False
    record.review_error = None if done else reason
    gate = _gate_of(record)
    if not done:
        return {"ok": False, "task_id": record.task_id, "gate": review_gate(None, record.review_decision)["status"], "error": reason}
    registry.spawn(lambda: _export_if_open(registry, record, settings))
    return {"ok": True, "task_id": record.task_id, "review": _last_review(record), "gate": gate}


@router.post("/{session_id}/build/{task_id}/review-decision", response_model=ReviewOut)
async def review_decision_route(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=BUILD_TASK_ID_PATTERN)],
    body: ReviewDecisionIn,
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> dict[str, Any]:
    """用户对预览自评的决定：accepted 接受现状，skipped 跳过检查。两者都放行导出闸门，并触发导出。"""
    await require_active_session(repo, session_id)
    record = _build_record(request, session_id, task_id)
    record.review_decision = body.decision
    last = _last_review(record)
    gate = review_gate(last, body.decision)
    if gate["open"]:
        registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
        registry.spawn(lambda: _export_if_open(registry, record, settings))
    return {"ok": True, "task_id": record.task_id, "review": last, "gate": gate["status"]}


@router.post("/{session_id}/build/{task_id}/export", status_code=202, response_model=ReviewOut)
async def export_route(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=BUILD_TASK_ID_PATTERN)],
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> dict[str, Any]:
    """提交交付文件的导出。闸门没放行（没自评、或自评有问题且用户还没决定）返回 409。

    自评放行或用户决定后后台会自动导出，这个接口用于导出失败后重试。已经导出时直接返回。
    """
    await require_active_session(repo, session_id)
    record = _build_record(request, session_id, task_id)
    if record.status != COMPLETED or record.plan is None:
        raise HTTPException(status_code=409, detail="请等建模完成后再导出")
    gate = review_gate(_last_review(record), record.review_decision)
    if record.pending_export is None:
        return {"ok": True, "task_id": record.task_id, "review": _last_review(record), "gate": gate["status"]}
    if not gate["open"]:
        raise HTTPException(status_code=409, detail=EXPORT_BLOCKED_MESSAGE)
    if record.exporting:
        raise HTTPException(status_code=409, detail="正在导出，请稍候")
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    registry.spawn(lambda: _export_if_open(registry, record, settings))
    return {"ok": True, "task_id": record.task_id, "review": _last_review(record), "gate": gate["status"]}


# 公开给其他路由模块（如 app/api/files.py）使用。内部名保留，行为不变。
latest_scene = _latest_scene
build_record = _build_record
node_data_root = _node_data_root
node_target = _node_target
