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

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, StringConstraints

from app.api.deps import PoolDep, SessionId, SessionRepo, require_active_session
from app.api.versions_view import public_version
from app.db.versions import VersionRepository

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
    """会话详情，包含全部对话记录，以及对话式建模的版本和进行中的轮次（docs/agent-chat-redesign.md 4.5）。

    versions 不含代码；current_version 没有版本时为 None；active_turn 是仍在进行（没有终态事件）的轮次 ID，页面刷新后
    用它接上事件流。没有进行中的轮次或者数据库里还没有这些表时为 None。
    """

    messages: list[MessageOut]
    # 只有历史记录只读查看能读到已删除的会话，此时为删除时间；其他情况为 None
    deleted_at: datetime | None = None
    versions: list[dict[str, Any]] = []
    current_version: int | None = None
    active_turn: str | None = None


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
    request: Request,
    repo: SessionRepo,
    pool: PoolDep,
) -> dict[str, Any]:
    """返回会话和全部对话记录。会话不存在或已删除时返回 404。

    历史记录查看者（见 app/api/history.py）可以读任何人的会话，包括已删除的，此时 deleted_at 是删除时间。
    """
    session = await require_active_session(repo, session_id)
    messages = await repo.list_messages(session_id)
    versions = await VersionRepository(pool).list(session_id)
    turns = getattr(request.app.state, "turns", None)
    running = turns.active(session_id) if turns is not None else None
    return {
        **session,
        "messages": messages,
        "versions": [public_version(v, with_code=False) for v in versions],
        "current_version": next((v["version"] for v in versions if v["is_current"]), None),
        "active_turn": running.turn_id if running is not None else None,
    }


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
