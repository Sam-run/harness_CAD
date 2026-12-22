"""对话式建模接口。

POST /api/sessions/{id}/messages                       发消息，响应是 SSE 事件流
GET  /api/sessions/{id}/turns/{turn_id}/stream         重连：从 Last-Event-ID 之后继续推（SSE）
GET  /api/sessions/{id}/turns/{turn_id}/events?after=  轮询兜底：同样的事件，JSON 列表
POST /api/sessions/{id}/turns/{turn_id}/cancel         停止进行中的轮次，已产出的版本保留
GET  /api/sessions/{id}/process                        已结束各轮的过程（说明文字、每次建模的代码和结果），页面放在最终回复之前
GET  /api/sessions/{id}/versions                       版本列表（不含代码）
GET  /api/sessions/{id}/versions/{n}                   单个版本，含代码
POST /api/sessions/{id}/versions/{n}/restore           设为当前版本
GET  /api/sessions/{id}/versions/{n}/files/{fmt}       下载（FCStd、STEP、STL、GLB、DXF、PNG）

轮次在后台任务里运行，不依赖 HTTP 连接：断线后用 /stream 或 /events 续上。同一会话同一时刻只有一个进行中的轮次，
再发消息返回 409。事件写库，刷新页面后能重放。
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Path, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from app.agent.process import fold_turns
from app.agent.service import NodeBackend, execute_turn, load_images
from app.api.deps import (
    ATTACHMENT_ID_PATTERN,
    MAX_IMAGES,
    PoolDep,
    SessionId,
    SessionRepo,
    SettingsDep,
    StorageDep,
    node_data_root,
    node_target,
    require_active_session,
)
from app.api.versions_view import public_version
from app.db.chat import PgChatRepository
from app.db.turn_events import TurnEventRepository
from app.db.versions import VersionRepository
from app.llm.client import require_config
from app.llm.errors import LLMError
from app.sandbox.ssh import SshSandboxClient
from app.services.turns import BUSY_MESSAGE, TurnBusy, TurnRegistry
from app.storage.errors import ObjectNotFound, StorageError
from app.storage.keys import version_file_key, version_preview_key

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/sessions", tags=["agent-chat"])

TURN_ID_PATTERN = r"^turn-[0-9a-f]{16}$"
EMPTY_MESSAGE = "请输入文字或上传一张图片"
ATTACHMENT_BAD_MESSAGE = "附件读取失败，请重新上传"
TURN_NOT_FOUND_MESSAGE = "这一轮不存在"
VERSION_NOT_FOUND_MESSAGE = "版本不存在"
FILE_NOT_FOUND_MESSAGE = "文件不存在，这个版本没有导出该格式"
CANCEL_NOT_ACTIVE_MESSAGE = "这一轮已经结束，没有可停止的内容"

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}
CONTENT_TYPES = {
    "GLB": "model/gltf-binary",
    "STL": "model/stl",
    "STEP": "application/step",
    "FCStd": "application/octet-stream",
    "DXF": "application/dxf",
    "PNG": "image/png",
}
DOWNLOAD_EXT = {"GLB": "glb", "STL": "stl", "STEP": "step", "FCStd": "FCStd", "DXF": "dxf", "PNG": "png"}

MessageText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]


class MessageIn(BaseModel):
    text: MessageText = ""
    attachment_ids: list[Annotated[str, StringConstraints(pattern=ATTACHMENT_ID_PATTERN)]] = Field(default_factory=list, max_length=MAX_IMAGES)


def get_registry(request: Request) -> TurnRegistry:
    """进程内的轮次注册表。第一次用到时创建，事件写库的出口接到连接池。"""
    registry = getattr(request.app.state, "turns", None)
    if registry is None:
        pool = request.app.state.pool

        async def sink(session_id: str, turn_id: str, seq: int, event: dict[str, Any]) -> None:
            await TurnEventRepository(pool).append(session_id, turn_id, seq, event)

        registry = TurnRegistry(sink=sink)
        request.app.state.turns = registry
    return registry


def sse(seq: int | None, event: dict[str, Any]) -> bytes:
    """一条 SSE 消息。id 是 seq，浏览器断线重连时自动带回 Last-Event-ID。"""
    head = f"id: {seq}\n" if seq is not None else ""
    return f"{head}event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode()


async def _stream(registry: TurnRegistry, turn: Any, after: int, pool: Any) -> AsyncIterator[bytes]:
    repo = TurnEventRepository(pool)
    yield f"retry: 3000\n: turn {turn.turn_id}\n\n".encode()
    async for item in registry.subscribe(turn, after, lambda n: repo.after(turn.turn_id, n)):
        yield b": ping\n\n" if item is None else sse(*item)


def _last_event_id(value: str | None) -> int:
    return int(value) if value and value.isdigit() else 0


@router.post("/{session_id}/messages")
async def post_message(
    session_id: SessionId,
    body: MessageIn,
    request: Request,
    repo: SessionRepo,
    pool: PoolDep,
    storage: StorageDep,
    settings: SettingsDep,
) -> StreamingResponse:
    """发一条消息（文字、图片或两者），响应是这一轮的 SSE 事件流。

    前置校验同步完成：会话 404、空消息 422、模型未配置 503、节点未配置 503、附件读不到 422、已有进行中的轮次 409。
    通过后轮次在后台运行，响应只是它的一个订阅；连接断开不会取消它。
    """
    await require_active_session(repo, session_id)
    if not body.text and not body.attachment_ids:
        raise HTTPException(status_code=422, detail=EMPTY_MESSAGE)
    try:
        require_config(settings)
    except LLMError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    target = node_target(settings)
    registry = get_registry(request)
    if registry.active(session_id) is not None:
        raise HTTPException(status_code=409, detail=BUSY_MESSAGE)
    try:
        images = await load_images(storage, session_id, body.attachment_ids)
    except (ObjectNotFound, ValueError, StorageError):
        raise HTTPException(status_code=422, detail=ATTACHMENT_BAD_MESSAGE) from None

    chat_repo, versions = PgChatRepository(pool), VersionRepository(pool)
    client, data_root = SshSandboxClient(target), node_data_root()

    async def work(emit: Any) -> None:
        backend = NodeBackend(client=client, data_root=data_root, storage=storage, versions=versions, session_id=session_id, turn_id=turn.turn_id)
        await execute_turn(
            settings=settings, emit=emit, session_repo=repo, chat_repo=chat_repo, versions=versions, backend=backend,
            session_id=session_id, text=body.text, images=images, attachment_ids=body.attachment_ids,
        )

    # 上面的 active 检查到这里之间没有 await
    try:
        turn = registry.start(session_id, work)
    except TurnBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return StreamingResponse(_stream(registry, turn, 0, pool), media_type="text/event-stream", headers=SSE_HEADERS)


async def _own_turn(request: Request, repo: Any, pool: Any, session_id: str, turn_id: str) -> Any:
    """确认轮次属于这个会话。返回内存里的轮次（刷新页面后可能已经不在内存，此时为 None）。"""
    await require_active_session(repo, session_id)
    turn = get_registry(request).get(turn_id)
    if turn is not None:
        if turn.session_id != session_id:
            raise HTTPException(status_code=404, detail=TURN_NOT_FOUND_MESSAGE)
        return turn
    if turn_id not in await TurnEventRepository(pool).turn_ids(session_id):
        raise HTTPException(status_code=404, detail=TURN_NOT_FOUND_MESSAGE)
    return None


@router.get("/{session_id}/turns/{turn_id}/stream")
async def stream_turn(
    session_id: SessionId,
    turn_id: Annotated[str, Path(pattern=TURN_ID_PATTERN)],
    request: Request,
    repo: SessionRepo,
    pool: PoolDep,
    last_event_id: Annotated[str | None, Header()] = None,
    after: Annotated[int, Query(ge=0)] = 0,
) -> StreamingResponse:
    """重连一轮的事件流。断点取 Last-Event-ID 请求头，没有时取 after 参数。轮次已结束时把剩余事件发完就关闭。"""
    turn = await _own_turn(request, repo, pool, session_id, turn_id)
    start = _last_event_id(last_event_id) or after
    if turn is not None:
        return StreamingResponse(_stream(get_registry(request), turn, start, pool), media_type="text/event-stream", headers=SSE_HEADERS)

    async def replay() -> AsyncIterator[bytes]:
        yield b"retry: 3000\n\n"
        for seq, event in await TurnEventRepository(pool).after(turn_id, start):
            yield sse(seq, event)

    return StreamingResponse(replay(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/{session_id}/turns/{turn_id}/events")
async def turn_events(
    session_id: SessionId,
    turn_id: Annotated[str, Path(pattern=TURN_ID_PATTERN)],
    request: Request,
    repo: SessionRepo,
    pool: PoolDep,
    after: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """轮询兜底：seq 大于 after 的事件，加上这一轮是否已结束。事件格式和 SSE 相同。"""
    turn = await _own_turn(request, repo, pool, session_id, turn_id)
    rows = await TurnEventRepository(pool).after(turn_id, after)
    last = rows[-1][1] if rows else None
    finished = (turn.finished if turn is not None else True) or (last is not None and last["type"] in ("done", "error"))
    return {"events": [{"seq": seq, **event} for seq, event in rows], "finished": finished}


@router.post("/{session_id}/turns/{turn_id}/cancel", status_code=202)
async def cancel_turn(
    session_id: SessionId,
    turn_id: Annotated[str, Path(pattern=TURN_ID_PATTERN)],
    request: Request,
    repo: SessionRepo,
) -> dict[str, bool]:
    """停止进行中的轮次。已经产出的版本保留，页面会收到一个 cancelled 的 error 事件。"""
    await require_active_session(repo, session_id)
    if not get_registry(request).cancel(session_id, turn_id):
        raise HTTPException(status_code=409, detail=CANCEL_NOT_ACTIVE_MESSAGE)
    return {"cancelling": True}


@router.get("/{session_id}/process")
async def session_process(session_id: SessionId, repo: SessionRepo, pool: PoolDep) -> dict[str, Any]:
    """已正常结束的各轮的过程：中间说明文字，以及每次建模的代码、结果、报错和耗时。页面把它放在对应的最终回复之前。"""
    await require_active_session(repo, session_id)
    return {"turns": fold_turns(await TurnEventRepository(pool).session_events(session_id))}


@router.get("/{session_id}/versions")
async def list_versions(session_id: SessionId, repo: SessionRepo, pool: PoolDep) -> dict[str, Any]:
    await require_active_session(repo, session_id)
    rows = await VersionRepository(pool).list(session_id)
    return {"versions": [public_version(r, with_code=False) for r in rows], "current": next((r["version"] for r in rows if r["is_current"]), None)}


@router.get("/{session_id}/versions/{version}")
async def get_version(session_id: SessionId, version: Annotated[int, Path(ge=1, le=999999)], repo: SessionRepo, pool: PoolDep) -> dict[str, Any]:
    await require_active_session(repo, session_id)
    row = await VersionRepository(pool).get(session_id, version)
    if row is None:
        raise HTTPException(status_code=404, detail=VERSION_NOT_FOUND_MESSAGE)
    return public_version(row, with_code=True)


@router.post("/{session_id}/versions/{version}/restore")
async def restore_version(
    session_id: SessionId, version: Annotated[int, Path(ge=1, le=999999)], request: Request, repo: SessionRepo, pool: PoolDep
) -> dict[str, Any]:
    """把旧版本设为当前版本，下一轮追问基于它的代码。进行中的轮次期间不允许切换，避免和正在产出的版本抢当前位置。"""
    await require_active_session(repo, session_id)
    if get_registry(request).active(session_id) is not None:
        raise HTTPException(status_code=409, detail="有消息正在处理，请等它结束后再切换版本")
    row = await VersionRepository(pool).set_current(session_id, version)
    if row is None:
        raise HTTPException(status_code=404, detail=VERSION_NOT_FOUND_MESSAGE)
    return public_version(row, with_code=True)


@router.get("/{session_id}/versions/{version}/files/{fmt}")
async def get_version_file(
    session_id: SessionId,
    version: Annotated[int, Path(ge=1, le=999999)],
    fmt: Annotated[str, Path(pattern=r"^(GLB|STL|STEP|FCStd|DXF|PNG)$")],
    repo: SessionRepo,
    pool: PoolDep,
    storage: StorageDep,
    view: Annotated[str, Query(pattern=r"^(front|iso|side|top)$")] = "iso",
) -> Response:
    """下载一个版本的文件。PNG 是预览图，用 view 选视角。文件名带会话短 ID 和版本号。"""
    await require_active_session(repo, session_id)
    row = await VersionRepository(pool).get(session_id, version)
    if row is None:
        raise HTTPException(status_code=404, detail=VERSION_NOT_FOUND_MESSAGE)
    if fmt == "PNG":
        key = row["previews"].get(view)
        expected = version_preview_key(session_id, version, view) if key else None
    else:
        key = row["files"].get(fmt)
        expected = version_file_key(session_id, version, fmt) if key else None
    # 键必须是按布局重新算出来的那一个，库里的值被改坏也读不到别处
    if key is None or key != expected:
        raise HTTPException(status_code=404, detail=FILE_NOT_FOUND_MESSAGE)
    try:
        data = await run_in_threadpool(storage.get_bytes, key)
    except ObjectNotFound:
        raise HTTPException(status_code=404, detail=FILE_NOT_FOUND_MESSAGE) from None
    short = session_id.removeprefix("sess-")[:8]
    suffix = f"_{view}" if fmt == "PNG" else ""
    return Response(
        content=data,
        media_type=CONTENT_TYPES[fmt],
        headers={"Cache-Control": "private, max-age=300", "Content-Disposition": f'attachment; filename="cad_{short}_v{version}{suffix}.{DOWNLOAD_EXT[fmt]}"'},
    )

