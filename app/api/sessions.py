"""会话路由（docs/web-migration.md 6.1）。

* POST /api/sessions：新建会话，返回 id、title、created_at。
* GET /api/sessions：未删除的会话列表，按创建时间从新到旧排列。
* GET /api/sessions/{id}：会话和全部对话记录，按写入顺序排列。
* DELETE /api/sessions/{id}：软删除，只设置 deleted_at，行和对话记录都保留。

范围说明：本路由不创建沙箱，DELETE 也不销毁沙箱、不把文件导出到 COS。
这两件事属于沙箱功能，在那之后再加。
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Response
from pydantic import BaseModel, StringConstraints

from app.api.deps import SessionId, SessionRepo, require_active_session

TITLE_MAX_LENGTH = 200


class SessionCreate(BaseModel):
    """新建会话的请求体。title 可以为空。"""

    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=TITLE_MAX_LENGTH)] = ""


class SessionOut(BaseModel):
    """会话的摘要字段。"""

    id: str
    title: str
    created_at: datetime


class MessageOut(BaseModel):
    """一条对话记录。"""

    id: int
    role: str
    content: str
    tool_calls: list[Any] | None = None
    attachment_ids: list[str] | None = None
    created_at: datetime


class SessionDetail(SessionOut):
    """会话详情，包含全部对话记录。"""

    messages: list[MessageOut]


router = APIRouter(prefix="/api/sessions", tags=["sessions"])


@router.post("", status_code=201, response_model=SessionOut)
async def create_session(
    body: SessionCreate,
    repo: SessionRepo,
) -> dict[str, Any]:
    """新建会话，返回 id、title 和 created_at。"""
    return await repo.create(title=body.title)


@router.get("", response_model=list[SessionOut])
async def list_sessions(repo: SessionRepo) -> list[dict[str, Any]]:
    """列出未删除的会话，最新的在前。"""
    return await repo.list_sessions()


@router.get("/{session_id}", response_model=SessionDetail)
async def get_session(
    session_id: SessionId,
    repo: SessionRepo,
) -> dict[str, Any]:
    """返回会话和全部对话记录。会话不存在或已删除时返回 404。"""
    session = await require_active_session(repo, session_id)
    messages = await repo.list_messages(session_id)
    return {**session, "messages": messages}


@router.delete("/{session_id}", status_code=204, response_model=None)
async def delete_session(
    session_id: SessionId,
    repo: SessionRepo,
) -> Response:
    """软删除会话（设置 deleted_at），返回 204。

    不销毁沙箱，也不把文件导出到 COS。这两步在沙箱功能完成后再加。
    已删除或不存在的会话返回 404。
    """
    await require_active_session(repo, session_id)
    await repo.mark_deleted(session_id)
    return Response(status_code=204)
