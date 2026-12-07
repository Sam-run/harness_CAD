"""看图分析路由（docs/web-migration.md 6.1，对应 lib/analysis.js 的 analyzeScene）。

POST /api/sessions/{id}/analyze 的请求体是 {"text": str, "attachment_ids": [str, ...]}，
最多 6 个附件 ID（MAX_IMAGES）。每个 ID 按本会话的 COS 键读出内容，重新计算 sha256 与 ID 比对，
再识别图片类型，构造 ImageInput 后交给 analyze_scene。成功后把用户消息和助手消息各写一行 messages，
并返回 MechanicalScene（JSON 对象）。分析失败时不写对话记录，避免留下没有回复的用户消息。

analyze_scene 通过 get_analyzer 依赖取得，测试可以用 app.dependency_overrides 替换，不需要调用模型。
"""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, StringConstraints

from app.api.deps import (
    ATTACHMENT_ID_PATTERN,
    ATTACHMENT_ID_PREFIX,
    MAX_IMAGES,
    SessionId,
    SessionRepo,
    SettingsDep,
    StorageDep,
    require_active_session,
)
from app.config import Settings
from app.contracts import apply_confirmations, pending_confirmations
from app.llm import ImageInput, analyze_scene, reestimate_scene
from app.llm.client import MAX_ATTEMPTS, require_config
from app.llm.errors import LLMError
from app.services.analysis_jobs import COMPLETED, RUNNING, AnalysisTaskRegistry
from app.services.limitations import (
    accepted_in_messages,
    accepted_message,
    limitation_items,
    pending_limitations,
)
from app.services.reestimate import reestimate_and_merge
from app.storage.attachments import attachment_id, sniff_media_type
from app.storage.errors import ObjectNotFound
from app.storage.keys import session_attachment_key

_ATTACHMENT_NOT_FOUND_MESSAGE = "附件不存在或不属于本会话，请先上传到本会话"
_ATTACHMENT_MISMATCH_MESSAGE = "附件内容与记录的 ID 不一致，请重新上传"
_ATTACHMENT_TYPE_MESSAGE = "附件不是支持的图片格式（PNG、JPEG、WebP）"
_TASK_NOT_FOUND_MESSAGE = "分析任务不存在，或不属于本会话"
_ANALYSIS_FAILED_MESSAGE = "分析失败，请稍后重试"
# 分析任务 ID 形如 ana-<12 位十六进制>，与 app/services/analysis_jobs.py 一致。
ANALYSIS_TASK_ID_PATTERN = r"^ana-[0-9a-f]{12}$"

router = APIRouter(prefix="/api/sessions", tags=["analysis"])

AttachmentId = Annotated[str, StringConstraints(pattern=ATTACHMENT_ID_PATTERN)]

Analyzer = Callable[..., Awaitable[Any]]


def _fail_message(exc: Exception) -> str:
    """后台分析失败的用户文案。LLMError 的消息只含中文说明，可直接给用户；其他异常只给固定文案。"""
    if isinstance(exc, LLMError):
        return str(exc) or _ANALYSIS_FAILED_MESSAGE
    return _ANALYSIS_FAILED_MESSAGE


class AnalysisTaskOut(BaseModel):
    """提交分析后的响应。"""

    task_id: str
    status: str


class AnalysisTaskStatus(BaseModel):
    """分析任务的状态。completed 时 result 有值，failed 时 error 有值。"""

    task_id: str
    status: str
    result: Any = None
    error: str | None = None
    # 运行中的阶段：model（模型生成）、validating（校验）、saving（保存）。结束后为 None。
    stage: str | None = None
    # 当前是第几次模型调用，最多 max_attempts 次；大于 1 说明上一次没有通过校验。
    attempt: int = 1
    max_attempts: int = MAX_ATTEMPTS
    # 完成后的用时和用量，没有数据时为 None。
    stats: dict[str, Any] | None = None
    # 用户是否已接受 Scene 里做不到的部分（复盘 P1）。
    limitations_accepted: bool = False


class AnalyzeIn(BaseModel):
    """分析请求。text 去掉首尾空白后不能为空；attachment_ids 最多 6 个。"""

    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    attachment_ids: list[AttachmentId] = Field(default_factory=list, max_length=MAX_IMAGES)


def get_analyzer() -> Analyzer:
    """返回分析函数。测试通过 dependency_overrides 替换成假函数。"""
    return analyze_scene


def _require_llm_config(settings: Settings) -> None:
    """检查 Kimi 的必填配置。缺少时返回 503，文案只列出变量名。"""
    try:
        require_config(settings)
    except LLMError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


def _read_attachment(storage: Any, session_id: str, attachment_id_value: str) -> bytes:
    """从 COS 读取附件字节。阻塞调用，由调用方放到线程池中运行。"""
    key = session_attachment_key(session_id, attachment_id_value[len(ATTACHMENT_ID_PREFIX) :])
    try:
        return storage.get_bytes(key)
    except ObjectNotFound:
        raise HTTPException(status_code=422, detail=_ATTACHMENT_NOT_FOUND_MESSAGE) from None


async def _load_image(storage: Any, session_id: str, expected_id: str) -> ImageInput:
    """读取一个附件并构造 ImageInput。内容与 ID 不一致或不是支持的图片时拒绝。"""
    data = await run_in_threadpool(_read_attachment, storage, session_id, expected_id)
    if attachment_id(data) != expected_id:
        # 存储中的内容和记录的 ID 不一致，属于存储故障，按 502 处理。
        raise HTTPException(status_code=502, detail=_ATTACHMENT_MISMATCH_MESSAGE)
    media_type = sniff_media_type(data)
    if media_type is None:
        raise HTTPException(status_code=422, detail=_ATTACHMENT_TYPE_MESSAGE)
    return ImageInput(media_type=media_type, data=data)


async def load_original_request(repo: Any, storage: Any | None, session_id: str) -> tuple[str, list[ImageInput]]:
    """会话里第一条用户消息的需求原文和附图。重新估算需要和首次分析看同样的材料。

    storage 为 None（未配置对象存储）时不带图片，只用文字。
    """
    messages = await repo.list_messages(session_id)
    original = next((m for m in messages if m["role"] == "user"), None)
    if original is None:
        return "", []
    attachment_ids = list(original.get("attachment_ids") or [])
    if storage is None:
        return str(original["content"]), []
    images = [await _load_image(storage, session_id, aid) for aid in attachment_ids]
    return str(original["content"]), images


async def reference_images(repo: Any, storage: Any | None, session_id: str) -> list[ImageInput]:
    """用户最初上传的原图，给规划（P3b）和预览自评（P5）做参照。

    读不到时返回空列表，不让规划或自评因此失败：原图只是参照，缺了仍能按 Scene 继续。
    """
    if storage is None:
        return []
    try:
        _, images = await load_original_request(repo, storage, session_id)
    except HTTPException:
        return []
    return images


@router.post("/{session_id}/analyze", status_code=202, response_model=AnalysisTaskOut)
async def analyze(
    session_id: SessionId,
    body: AnalyzeIn,
    request: Request,
    repo: SessionRepo,
    storage: StorageDep,
    settings: SettingsDep,
    analyzer: Annotated[Analyzer, Depends(get_analyzer)],
) -> dict[str, Any]:
    """提交看图分析，立即返回任务 ID（202）。结果用 GET .../analyze/{task_id} 轮询。

    前置校验同步完成并返回原有错误码：会话不存在 404；Kimi 未配置 503；附件不存在、
    不属于本会话或内容不符 422。模型调用和结果写入对话记录在后台进行。
    后台失败不改变本次 HTTP 状态，而是在轮询结果里以 status=failed 返回固定文案。
    """
    await require_active_session(repo, session_id)
    _require_llm_config(settings)
    images = [await _load_image(storage, session_id, aid) for aid in body.attachment_ids]
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks

    record: Any = None

    def progress(event: str) -> None:
        """agent 回调：校验开始或校验未通过。record 在任务启动后才赋值，回调只会在那之后触发。"""
        if record is None:
            return
        if event == "validating":
            record.stage = "validating"
        elif event == "retry":
            record.attempt += 1
            record.stage = "model"

    async def work() -> Any:
        started = time.monotonic()
        record.stage = "model"
        result = await analyzer(request=body.text, images=images, settings=settings, progress=progress)
        record.stage = "saving"
        record.stats = {
            "elapsed_s": round(time.monotonic() - started, 1),
            "attempts": getattr(result, "attempts", None),
            "input_tokens": getattr(result, "input_tokens", None),
            "output_tokens": getattr(result, "output_tokens", None),
        }
        await repo.append_message(
            session_id, role="user", content=body.text, attachment_ids=body.attachment_ids
        )
        await repo.append_message(
            session_id,
            role="assistant",
            content=json.dumps(result.value, ensure_ascii=False),
        )
        return result.value

    record = registry.start(session_id, work, _fail_message)
    return {"task_id": record.task_id, "status": record.status}


@router.get("/{session_id}/analyze/{task_id}", response_model=AnalysisTaskStatus)
async def get_analysis(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=ANALYSIS_TASK_ID_PATTERN)],
    request: Request,
    repo: SessionRepo,
) -> dict[str, Any]:
    """查询分析任务。completed 时返回 result（MechanicalScene）；failed 时返回 error 文案。"""
    await require_active_session(repo, session_id)
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    record = registry.get(task_id, session_id)
    if record is None:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND_MESSAGE)
    return {
        "task_id": record.task_id,
        "status": record.status,
        "result": record.result if record.status == COMPLETED else None,
        "error": record.error,
        "stage": record.stage if record.status == RUNNING else None,
        "attempt": record.attempt,
        "stats": record.stats if record.status == COMPLETED else None,
        "limitations_accepted": record.limitations_accepted,
    }


class EnvelopeIn(BaseModel):
    """用户给的整体包络（mm）。三项都可选，至少给一项；值必须是正数且不超过 100000。"""

    length: float | None = Field(default=None, gt=0, le=100_000)
    width: float | None = Field(default=None, gt=0, le=100_000)
    height: float | None = Field(default=None, gt=0, le=100_000)

    def given(self) -> dict[str, float]:
        return {axis: v for axis in ("length", "width", "height") if (v := getattr(self, axis)) is not None}


class TargetIn(BaseModel):
    component_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)


class ReestimateIn(BaseModel):
    """重新估算请求。envelope 和 only 至少给一个。

    envelope：整体包络，写入 Scene 后作为约束。
    only：只估算这几项（用户点“推荐一个值”）；不给就估算 Scene 里全部仍待确认的尺寸。
    """

    envelope: EnvelopeIn | None = None
    only: list[TargetIn] | None = Field(default=None, min_length=1, max_length=50)


class ReestimateOut(BaseModel):
    task_id: str
    status: str


_REESTIMATE_NOTHING_MESSAGE = "没有需要估算的尺寸"
_REESTIMATE_EMPTY_MESSAGE = "请至少给出一项整体尺寸，或指定要估算的尺寸"
_REESTIMATE_FAILED_MESSAGE = "重新估算失败，请稍后重试"


def _reestimate_fail_message(exc: Exception) -> str:
    if isinstance(exc, LLMError):
        return str(exc) or _REESTIMATE_FAILED_MESSAGE
    return _REESTIMATE_FAILED_MESSAGE


@router.post("/{session_id}/analyze/{task_id}/reestimate", status_code=202, response_model=ReestimateOut)
async def reestimate(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=ANALYSIS_TASK_ID_PATTERN)],
    body: ReestimateIn,
    request: Request,
    repo: SessionRepo,
    storage: StorageDep,
    settings: SettingsDep,
) -> dict[str, Any]:
    """基于用户给的整体包络（长宽高）和已确认的尺寸，重新估算仍待确认的尺寸，合并回 Scene。

    提交后立即返回新任务 ID（202），用 GET .../analyze/{新任务 ID} 轮询。任务完成时 result 是合并后的 Scene，
    页面刷新后从消息里读到的也是这一份。已经确认的尺寸不会被覆盖；估算失败时原 Scene 不变。
    """
    await require_active_session(repo, session_id)
    _require_llm_config(settings)
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    source = registry.get(task_id, session_id)
    if source is None:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND_MESSAGE)
    if source.status != COMPLETED or not isinstance(source.result, dict):
        raise HTTPException(status_code=409, detail="分析尚未完成，不能重新估算")
    envelope = body.envelope.given() if body.envelope else {}
    if not envelope and not body.only:
        raise HTTPException(status_code=422, detail=_REESTIMATE_EMPTY_MESSAGE)

    scene = source.result
    pending = pending_confirmations(scene)
    if body.only:
        wanted = {(t.component_id, t.name) for t in body.only}
        targets = [p for p in pending if (p["component_id"], p["name"]) in wanted]
        if len(targets) != len(wanted):
            raise HTTPException(status_code=422, detail="指定的尺寸不在待确认列表里")
    else:
        targets = pending
    if not targets:
        raise HTTPException(status_code=409, detail=_REESTIMATE_NOTHING_MESSAGE)
    request_text, images = await load_original_request(repo, storage, session_id)

    record: Any = None

    def progress(event: str) -> None:
        if record is None:
            return
        if event == "validating":
            record.stage = "validating"
        elif event == "retry":
            record.attempt += 1
            record.stage = "model"

    async def work() -> Any:
        started = time.monotonic()
        record.stage = "model"
        # 包络里没给的轴沿用 Scene 里已有的；估算期间用户确认的值以完成这一刻的 Scene 为准，不会被覆盖。
        result, merged = await reestimate_and_merge(
            estimate=reestimate_scene,
            source=source,
            targets=targets,
            new_envelope=envelope,
            request_text=request_text,
            images=images,
            settings=settings,
        )
        record.stage = "saving"
        new_scene = merged["scene"]
        record.stats = {
            "elapsed_s": round(time.monotonic() - started, 1),
            "attempts": getattr(result, "attempts", None),
            "input_tokens": getattr(result, "input_tokens", None),
            "output_tokens": getattr(result, "output_tokens", None),
            "reestimated": merged["applied"],
        }
        await repo.append_message(session_id, role="assistant", content=json.dumps(new_scene, ensure_ascii=False))
        await repo.append_message(
            session_id,
            role="system",
            content=f"已按{'整体包络' if envelope else '你的要求'}重新估算 {merged['applied']} 项尺寸，待确认 {len(pending_confirmations(new_scene))} 项。",
        )
        # 后续的确认、对话和规划都读这条新任务；旧任务的结果同步更新，防止页面仍持有旧任务 ID 时写回旧值。
        # 深拷贝：新旧任务各持一份，之后任一边的确认写回不会牵连另一边。
        source.result = copy.deepcopy(new_scene)
        registry.persist(source)
        return new_scene

    record = registry.start(session_id, work, _reestimate_fail_message)
    return {"task_id": record.task_id, "status": record.status}


class DimensionConfirmation(BaseModel):
    """一项尺寸的确认值。与 app/contracts/checks.py 的 apply_confirmations 输入一致。"""

    component_id: str
    name: str
    value: float | None


class DimensionsIn(BaseModel):
    """页面写回的尺寸。value 为 null 的项不写入（用户没有填数值）。"""

    confirmations: list[DimensionConfirmation] = Field(min_length=1, max_length=200)


class DimensionsOut(BaseModel):
    """写回结果。errors 非空时 scene 为空，任务的 Scene 不变。pending 为仍待确认的尺寸数。"""

    ok: bool
    errors: list[str] = Field(default_factory=list)
    pending: int = 0
    planning: bool = False
    task_id: str | None = None
    # 尺寸已清零但没有自动规划时的原因。limitations_not_accepted：做不到的部分还没被接受。
    reason: str | None = None


@router.post("/{session_id}/analyze/{task_id}/dimensions", response_model=DimensionsOut)
async def confirm_dimensions_route(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=ANALYSIS_TASK_ID_PATTERN)],
    body: DimensionsIn,
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> dict[str, Any]:
    """把页面上确认的尺寸写回分析结果（Scene）。

    写回后 Scene 追加为一条助手消息，后续规划读取的就是新值。待确认尺寸全部清零时，
    后端自动开始规划（不需要用户再点击），规划任务 ID 在 task_id 字段返回。
    """
    await require_active_session(repo, session_id)
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    record = registry.get(task_id, session_id)
    if record is None:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND_MESSAGE)
    if record.status != COMPLETED or not isinstance(record.result, dict):
        raise HTTPException(status_code=409, detail="分析尚未完成，不能确认尺寸")

    confirmations = [c.model_dump() for c in body.confirmations if c.value is not None]
    outcome = apply_confirmations(record.result, confirmations)
    if outcome["errors"]:
        return {"ok": False, "errors": outcome["errors"], "pending": len(pending_confirmations(record.result))}

    scene = outcome["scene"]
    pending = pending_confirmations(scene)
    # 写回的 Scene 作为新的助手消息保存，规划从最近的助手消息读取。
    await repo.append_message(session_id, role="assistant", content=json.dumps(scene, ensure_ascii=False))
    await repo.append_message(
        session_id,
        role="system",
        content=f"用户在页面确认了 {len(confirmations)} 项尺寸，待确认 {len(pending)} 项。",
    )
    record.result = scene
    # 写回后同步到数据库，服务重启时分析结果保持写回后的版本。
    registry.persist(record)

    if pending:
        return {"ok": True, "errors": [], "pending": len(pending), "planning": False, "task_id": None}

    # 做不到的部分还没被接受：不自动规划，页面据 reason 展示限制卡片（复盘 P1）。
    messages = await repo.list_messages(session_id)
    if pending_limitations(scene, registry.latest_analysis_record(session_id), messages):
        return {"ok": True, "errors": [], "pending": 0, "planning": False, "task_id": None, "reason": "limitations_not_accepted"}

    # 待确认尺寸已清零：自动开始规划。规划的实际执行与校验在 build 路由中完成。
    from app.api.build import start_plan_for_session

    plan_task_id = await start_plan_for_session(request, repo, session_id, settings)
    return {"ok": True, "errors": [], "pending": 0, "planning": True, "task_id": plan_task_id}


class LimitationsOut(BaseModel):
    """接受限制的结果。items 是被接受的条目。"""

    ok: bool
    items: list[str] = Field(default_factory=list)


@router.post("/{session_id}/accept-limitations", response_model=LimitationsOut)
async def accept_limitations_route(
    session_id: SessionId,
    request: Request,
    repo: SessionRepo,
) -> dict[str, Any]:
    """用户接受 Scene 里做不到或只能近似的部分（复盘 P1），之后才能规划。

    按会话而不是按分析任务：重新打开的旧会话页面上没有分析任务 ID，也要能接受。
    Scene 取会话里最近的一份，和规划用的是同一份。接受记录写成一条系统消息（内容含被接受的条目），
    最近的分析任务还在时同时标记 limitations_accepted 并持久化。没有需要接受的条目时直接返回 ok。
    """
    from app.api.build import latest_scene

    await require_active_session(repo, session_id)
    messages = await repo.list_messages(session_id)
    scene = latest_scene(messages)
    if scene is None:
        raise HTTPException(status_code=409, detail="请先完成看图分析")
    items = limitation_items(scene)
    if not items:
        return {"ok": True, "items": []}
    if not accepted_in_messages(messages, items):
        await repo.append_message(session_id, role="system", content=accepted_message(items))
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    record = registry.latest_analysis_record(session_id)
    if record is not None and limitation_items(record.result) == items:
        record.limitations_accepted = True
        registry.persist(record)
    return {"ok": True, "items": items}

