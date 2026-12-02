"""规划与建模路由：规划（后台）、提交到 FreeCAD 节点、轮询结果。

流程：
1. POST /api/sessions/{id}/plan：用最近一次分析结果调用 create_plan，经 check_plan 校验，后台运行。
2. POST /api/sessions/{id}/build：把最近一次通过校验的规划按顺序提交到 FreeCAD 节点，后台轮询直到结束。
3. GET  /api/sessions/{id}/build/{task_id}：返回任务状态；规划任务返回 plan，建模任务返回每一步的结果。

状态只保存在进程内（app.state.analysis_tasks），重启后丢失，和分析任务的限制一致。
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, Field

from app.api.deps import SessionId, SessionRepo, SettingsDep, require_active_session
from app.config import Settings
from app.contracts import check_plan, normalize_plan
from app.llm.agents import create_plan
from app.llm.errors import LLMError
from app.sandbox.client import SandboxError
from app.sandbox.ssh import NodeTarget, SshSandboxClient
from app.services import node_jobs
from app.services.analysis_jobs import COMPLETED, FAILED, AnalysisTaskRegistry
from app.services.plan_fallbacks import fill_scene_defaults, filter_assembly_constraints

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
_PLAN_FAILED_MESSAGE = "规划失败，请稍后重试"
_PLAN_INVALID_MESSAGE = "规划没有通过校验，请重新生成"
_BUILD_FAILED_MESSAGE = "建模失败，请稍后重试"
_NODE_FAILED_MESSAGE = "FreeCAD 节点暂时不可用，请稍后重试"
_BUILD_TIMEOUT_MESSAGE = "建模超时，节点可能仍在执行，请稍后查看节点状态"

POLL_INTERVAL_S = 2.0
# 整批建模的总等待上限。单步默认超时 600 秒，这里给一个宽松的上限。
BUILD_MAX_WAIT_S = 60 * 60


class BuildTaskOut(BaseModel):
    task_id: str
    status: str


class BuildTaskStatus(BaseModel):
    task_id: str
    status: str
    plan: dict[str, Any] | None = None
    steps: list[dict[str, Any]] = Field(default_factory=list)
    ok: bool | None = None
    error: str | None = None


class _PlanInvalid(Exception):
    """规划没有通过 check_plan。消息是固定文案，不带模型原文。"""


def _node_target(settings: Settings) -> NodeTarget:
    target = NodeTarget(
        host=settings.freecad_node_host,
        key_path=settings.freecad_node_key_path,
        known_hosts=settings.freecad_node_known_hosts,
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
    messages = await repo.list_messages(session_id)
    scene = _latest_scene(messages)
    if scene is None:
        raise HTTPException(status_code=409, detail=_NO_SCENE_MESSAGE)
    request_text = _latest_user_text(messages)
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks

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
        return normalize_plan(checked["plan"], filled_scene)["plan"]

    record = registry.start(session_id, work, _plan_fail_message, kind="plan")
    return {"task_id": record.task_id, "status": record.status}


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

    async def work() -> dict[str, Any]:
        steps = [(step["tool"], step["arguments"]) for step in plan["steps"]]
        _, jobs = await node_jobs.submit_steps(client, data_root, steps)
        return await _wait_for_jobs(client, data_root, jobs)

    record = registry.start(session_id, work, _build_fail_message, kind="build")
    record.plan = plan
    return {"task_id": record.task_id, "status": record.status}


async def _wait_for_jobs(
    client: SshSandboxClient,
    data_root: str,
    jobs: list[dict[str, Any]],
) -> dict[str, Any]:
    """轮询直到整批每一步都进入终态（COMPLETED、FAILED 或 CANCELLED）。"""
    deadline = time.monotonic() + BUILD_MAX_WAIT_S
    while True:
        steps: list[dict[str, Any]] = []
        for job in jobs:
            raw = await node_jobs.read_result(client, data_root, job["job_id"])
            state = "QUEUED" if raw is None else raw.get("state", "QUEUED")
            step = {
                "index": job["index"],
                "tool": job["tool"],
                "job_id": job["job_id"],
                "state": state,
                "error": None if raw is None else raw.get("error"),
            }
            if state == "FAILED":
                step["log"] = await node_jobs.read_log_tail(client, data_root, job["job_id"])
            steps.append(step)
        if all(s["state"] in node_jobs.TERMINAL_STATES for s in steps):
            return {"ok": all(s["state"] == "COMPLETED" for s in steps), "steps": steps}
        if time.monotonic() > deadline:
            raise TimeoutError("建模超时")
        await asyncio.sleep(POLL_INTERVAL_S)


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
            "error": record.error,
        }
    if record.kind == "build":
        if done and isinstance(record.result, dict):
            return {
                "task_id": record.task_id,
                "status": record.status,
                "plan": record.plan,
                "steps": record.result.get("steps", []),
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
        }
    raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND_MESSAGE)
