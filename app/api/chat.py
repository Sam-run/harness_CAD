"""对话路由：发消息、提交澄清答案（docs/web-migration.md 第 5 步，对话层见 app/services/chat.py）。

POST /api/sessions/{id}/chat          发一条用户消息，运行一轮。返回 status 为 waiting（有澄清问题，
                                      questions 给出选项）或 done（文字回复）。
POST /api/sessions/{id}/chat/answers  提交澄清答案（采用候选值、让 Agent 再估一次 或 跳过），续跑本轮。
                                      选“让 Agent 再估一次”时，续跑前先对这一项重新估算并写回 Scene，新候选值作为工具结果交给模型。

对话状态存在 chat_states 表：history 是 pydantic-ai 的消息历史，waiting_call_ids 非空表示有问题等待作答。
有待答问题时拒绝发送新消息，避免历史里出现没有对应答案的工具调用。

范围：本路由只做对话。建模与规划仍由页面按钮触发；对话里写回的尺寸直接更新分析结果。
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints

from app.api.deps import SessionId, SessionRepo, SettingsDep, require_active_session
from app.config import Settings
from app.contracts import apply_confirmations, pending_confirmations
from app.db.chat import ChatState, PgChatRepository
from app.llm import ImageInput, reestimate_scene
from app.llm.errors import LLMError
from app.services.analysis_jobs import AnalysisTaskRegistry
from app.services.chat import (
    CHOICE_ADOPT,
    CHOICE_REESTIMATE,
    CHOICE_SKIP,
    resume_turn,
    run_turn,
)

router = APIRouter(prefix="/api/sessions", tags=["chat"])

CHAT_FAILED_MESSAGE = "对话失败，请稍后重试"
NO_ANALYSIS_MESSAGE = "请先完成看图分析，再开始对话"
NOT_WAITING_MESSAGE = "当前没有等待作答的问题"
WAITING_MESSAGE = "有问题等待作答，请先回答后再发送新消息"
ANSWER_CHOICES = (CHOICE_ADOPT, CHOICE_REESTIMATE, CHOICE_SKIP)

logger = logging.getLogger(__name__)

ChatText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ChatIn(BaseModel):
    text: ChatText


class AnswerIn(BaseModel):
    """对一个问题的作答。call_id 来自上一轮返回的 questions；answer 只能是两个选项之一。"""

    call_id: str = Field(min_length=1, max_length=200)
    answer: Literal["采用候选值", "让 Agent 再估一次", "跳过"]


class AnswersIn(BaseModel):
    answers: list[AnswerIn] = Field(min_length=1, max_length=20)


class ChatOut(BaseModel):
    status: Literal["waiting", "done"]
    text: str = ""
    questions: list[dict[str, Any]] = Field(default_factory=list)
    confirmed: list[dict[str, Any]] = Field(default_factory=list)


def _pending_of(record: Any) -> list[dict[str, Any]]:
    """分析结果里仍待确认的尺寸。没有分析结果时为空列表。"""
    if record is None or not isinstance(record.result, dict):
        return []
    return pending_confirmations(record.result)


def _apply_confirmed(record: Any, confirmed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把对话里确认的尺寸写回分析结果。返回实际写回的项。"""
    if record is None or not confirmed:
        return []
    outcome = apply_confirmations(record.result, confirmed)
    if outcome["errors"] or outcome["scene"] is None:
        return []
    record.result = outcome["scene"]
    return confirmed


def _require_chat_config(settings: Settings) -> None:
    from app.llm.client import require_config

    try:
        require_config(settings)
    except LLMError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


def _latest_analysis(request: Request, session_id: str) -> Any:
    """本会话最近一次完成的分析任务。没有时返回 None。"""
    registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
    return registry.latest_analysis_record(session_id)


async def _finish(
    repo: Any,
    session_id: str,
    outcome: Any,
    record: Any,
    chat_repo: PgChatRepository,
    request: Request,
) -> dict[str, Any]:
    """把一轮结果落库：对话状态、写回的尺寸、对话记录。"""
    confirmed = _apply_confirmed(record, outcome.confirmations)
    if confirmed and record is not None:
        # 写回后同步到数据库，服务重启时分析结果保持写回后的版本。
        registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
        registry.persist(record)
        await repo.append_message(
            session_id,
            role="assistant",
            content=json.dumps(record.result, ensure_ascii=False),
        )
    if outcome.status == "waiting":
        await chat_repo.save(
            session_id,
            ChatState(
                history_json=outcome.history_json,
                waiting_call_ids=outcome.call_ids,
                waiting_questions=outcome.questions,
            ),
        )
    else:
        await chat_repo.save(session_id, ChatState(history_json=outcome.history_json))
        if outcome.text:
            await repo.append_message(session_id, role="assistant", content=outcome.text)
    return {
        "status": outcome.status,
        "text": outcome.text,
        "questions": outcome.questions,
        "confirmed": confirmed,
    }


def _reestimate_failed_text(reason: str) -> str:
    return f"重新估算失败（{reason}），候选值保持不变。请对同一项再问一次，让用户决定。"


async def _resolve_reestimates(
    *,
    request: Request,
    repo: Any,
    settings: Settings,
    session_id: str,
    record: Any,
    questions: list[dict[str, Any]],
    answers: dict[str, str],
) -> dict[str, str]:
    """把“让 Agent 再估一次”的答案换成工具结果文字，并把新估算合并写回 Scene。

    其余答案原样返回。重估失败不让整个续跑失败：把失败原因作为工具结果交给模型，用户可以再点一次。
    """
    from app.services.reestimate import reestimate_and_merge

    by_call = {q.get("call_id"): q for q in questions}
    resolved = dict(answers)
    for call_id, answer in answers.items():
        if answer != CHOICE_REESTIMATE:
            continue
        question = by_call.get(call_id) or {}
        key = (question.get("component_id"), question.get("name"))
        if record is None or not isinstance(record.result, dict):
            resolved[call_id] = _reestimate_failed_text("没有可用的分析结果")
            continue
        targets = [p for p in pending_confirmations(record.result) if (p["component_id"], p["name"]) == key]
        if not targets:
            resolved[call_id] = "这一项已经确认，不需要再估算。"
            continue
        try:
            text, images = await _original_request(request, repo, session_id)
            _, merged = await reestimate_and_merge(
                estimate=reestimate_scene,
                source=record,
                targets=targets,
                new_envelope=None,
                request_text=text,
                images=images,
                settings=settings,
            )
        except LLMError as exc:
            resolved[call_id] = _reestimate_failed_text(str(exc) or "模型调用失败")
            continue
        except Exception:
            logger.exception("对话中重新估算失败")
            resolved[call_id] = _reestimate_failed_text("服务内部错误")
            continue
        scene = merged["scene"]
        record.result = copy.deepcopy(scene)
        registry: AnalysisTaskRegistry = request.app.state.analysis_tasks
        registry.persist(record)
        await repo.append_message(session_id, role="assistant", content=json.dumps(scene, ensure_ascii=False))
        new = next(d for d in scene["dimensions"] if (d["component_id"], d["name"]) == key)
        resolved[call_id] = (
            f"已重新估算：{key[0]}.{key[1]} 的新候选值是 {new['value']} {new['unit']}（置信度 {new['confidence']}）。"
            "请对同一项再调用一次 ask_user，问题里写出这个新值，让用户决定采用、再估或跳过。不要自己调用 confirm_dimensions。"
        )
    return resolved


async def _original_request(request: Request, repo: Any, session_id: str) -> tuple[str, list[ImageInput]]:
    """需求原文和附图。图片读取失败时退回只用文字，不让重估整体失败。"""
    from app.api.analysis import load_original_request

    storage = getattr(request.app.state, "storage", None)
    try:
        return await load_original_request(repo, storage, session_id)
    except HTTPException:
        text, _ = await load_original_request(repo, None, session_id)
        return text, []


@router.post("/{session_id}/chat", response_model=ChatOut)
async def send_message(
    session_id: SessionId,
    body: ChatIn,
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> dict[str, Any]:
    """发送一条用户消息并运行一轮。有待作答的问题时返回 409。"""
    await require_active_session(repo, session_id)
    _require_chat_config(settings)
    chat_repo = PgChatRepository(request.app.state.pool)
    state = await chat_repo.load(session_id)
    if state.waiting_call_ids:
        raise HTTPException(status_code=409, detail=WAITING_MESSAGE)
    record = _latest_analysis(request, session_id)
    if record is None:
        raise HTTPException(status_code=409, detail=NO_ANALYSIS_MESSAGE)

    await repo.append_message(session_id, role="user", content=body.text)
    try:
        outcome = await run_turn(
            settings=settings,
            session_id=session_id,
            pending=_pending_of(record),
            prompt=body.text,
            history_json=state.history_json,
        )
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc) or CHAT_FAILED_MESSAGE) from None
    return await _finish(repo, session_id, outcome, record, chat_repo, request)


@router.post("/{session_id}/chat/answers", response_model=ChatOut)
async def answer_questions(
    session_id: SessionId,
    body: AnswersIn,
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> dict[str, Any]:
    """提交澄清答案并续跑。答案的 call_id 必须与等待中的问题一一对应。"""
    await require_active_session(repo, session_id)
    _require_chat_config(settings)
    chat_repo = PgChatRepository(request.app.state.pool)
    state = await chat_repo.load(session_id)
    waiting = set(state.waiting_call_ids)
    if not waiting:
        raise HTTPException(status_code=409, detail=NOT_WAITING_MESSAGE)
    given = {a.call_id for a in body.answers}
    if given != waiting:
        raise HTTPException(status_code=422, detail="答案必须覆盖等待中的每一个问题，且不能多给")
    record = _latest_analysis(request, session_id)

    # 跳过的问题不写回任何值；采用候选值的问题由模型调用 confirm_dimensions 写回。
    # 让 Agent 再估一次：先重估并写回 Scene，这样下面传给模型的待确认列表里已经是新候选值。
    answers = await _resolve_reestimates(
        request=request,
        repo=repo,
        settings=settings,
        session_id=session_id,
        record=record,
        questions=state.waiting_questions,
        answers={a.call_id: a.answer for a in body.answers},
    )
    try:
        outcome = await resume_turn(
            settings=settings,
            session_id=session_id,
            pending=_pending_of(record),
            history_json=state.history_json,
            answers=answers,
        )
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc) or CHAT_FAILED_MESSAGE) from None
    return await _finish(repo, session_id, outcome, record, chat_repo, request)
