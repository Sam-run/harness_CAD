"""图片附件路由（docs/web-migration.md 6.1、6.6）。

POST /api/sessions/{id}/attachments 接收原始图片字节，不支持 multipart。Content-Type 只允许
image/png、image/jpeg、image/webp，大小上限 12 MiB。内容交给 put_attachment 写入 COS，
键为 sessions/{id}/attachments/{sha256}，然后在 attachments 表记录一行，并在后台生成缩略图。
GET 加 ?size=thumb 返回最长边 480px 的 WebP 缩略图，对话里的小图用它，点击放大才取原图。

attachments 表的 id 是全局唯一的。同样的图片被另一个会话上传时，ON CONFLICT 保留第一次的记录。
本会话的对象仍写在本会话的键下，读取也只按会话键。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
)
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from app.api.deps import (
    ATTACHMENT_ID_PATTERN,
    ATTACHMENT_ID_PREFIX,
    PoolDep,
    SessionId,
    SessionRepo,
    StorageDep,
    require_active_session,
)
from app.storage.attachments import (
    ALLOWED_MEDIA_TYPES,
    MAX_ATTACHMENT_BYTES,
    put_attachment,
    sniff_media_type,
)
from app.storage.attachments import attachment_id as content_attachment_id
from app.storage.errors import InvalidStorageInput, ObjectNotFound
from app.storage.keys import session_attachment_key, session_attachment_thumb_key
from app.storage.thumbnails import (
    THUMB_MEDIA_TYPE,
    ThumbnailError,
    build_thumbnail,
    ensure_thumbnail,
)

_INSERT_ATTACHMENT_SQL = """
INSERT INTO attachments (id, cos_key, media_type, size)
VALUES ($1, $2, $3, $4)
ON CONFLICT (id) DO NOTHING
"""

_MAX_MIB = MAX_ATTACHMENT_BYTES // (1024 * 1024)
_TOO_LARGE_MESSAGE = f"附件超过 {_MAX_MIB} MiB 上限"
_BAD_TYPE_MESSAGE = "只支持 PNG、JPEG、WebP 图片，Content-Type 须为 image/png、image/jpeg 或 image/webp"
_MISMATCH_MESSAGE = "文件内容与声明的图片类型不符"
_NOT_FOUND_MESSAGE = "附件不存在或不属于本会话，请先上传到本会话"
_STORED_MISMATCH_MESSAGE = "附件内容与记录的 ID 不一致，请重新上传"
_STORED_TYPE_MESSAGE = "附件不是支持的图片格式（PNG、JPEG、WebP）"

router = APIRouter(prefix="/api/sessions", tags=["attachments"])


class AttachmentOut(BaseModel):
    """上传成功的响应。id 是 sha256:... 形式。"""

    id: str
    media_type: str
    size: int


def _declared_media_type(request: Request) -> str:
    """读取 Content-Type 中的媒体类型（去掉参数，转小写）。不在允许列表中返回 415。"""
    raw = request.headers.get("content-type", "")
    media_type = raw.split(";", 1)[0].strip().lower()
    if media_type not in ALLOWED_MEDIA_TYPES:
        raise HTTPException(status_code=415, detail=_BAD_TYPE_MESSAGE)
    return media_type


async def _read_limited(request: Request) -> bytes:
    """读取请求体，超过上限立即停止并返回 413，不把超大的内容全部读进内存。"""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail=_TOO_LARGE_MESSAGE)
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_ATTACHMENT_BYTES:
            raise HTTPException(status_code=413, detail=_TOO_LARGE_MESSAGE)
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/{session_id}/attachments", status_code=201, response_model=AttachmentOut)
async def upload_attachment(
    session_id: SessionId,
    request: Request,
    repo: SessionRepo,
    pool: PoolDep,
    storage: StorageDep,
    background: BackgroundTasks,
) -> dict[str, Any]:
    """上传一张图片到会话，返回 id、media_type 和 size。

    检查顺序：会话存在（404）、媒体类型（415）、大小（413）、非空（422）、
    文件头与声明的类型一致（415）。
    """
    await require_active_session(repo, session_id)
    media_type = _declared_media_type(request)
    data = await _read_limited(request)
    if not data:
        raise HTTPException(status_code=422, detail="附件内容为空")

    try:
        attachment_id = await run_in_threadpool(
            put_attachment, session_id, data, media_type, storage=storage
        )
    except InvalidStorageInput:
        # 类型、大小和空内容已在上面检查过，这里剩下的只可能是文件头与声明不一致。
        raise HTTPException(status_code=415, detail=_MISMATCH_MESSAGE) from None

    sha = attachment_id[len(ATTACHMENT_ID_PREFIX) :]
    cos_key = session_attachment_key(session_id, sha)
    await pool.execute(_INSERT_ATTACHMENT_SQL, attachment_id, cos_key, media_type, len(data))
    # 缩略图在响应发出后再生成，不拖慢上传。失败只记日志，读取时会再试一次。
    background.add_task(ensure_thumbnail, storage, session_id, sha, data)
    return {"id": attachment_id, "media_type": media_type, "size": len(data)}


async def _load_image(storage: Any, session_id: str, expected_id: str) -> tuple[bytes, str]:
    """读本会话的一张附件，返回（字节，媒体类型）。

    不存在或不属于本会话返回 422；存储里的内容和 ID 对不上按存储故障返回 502；不是支持的图片返回 422。
    """
    key = session_attachment_key(session_id, expected_id[len(ATTACHMENT_ID_PREFIX) :])
    try:
        data = await run_in_threadpool(storage.get_bytes, key)
    except ObjectNotFound:
        raise HTTPException(status_code=422, detail=_NOT_FOUND_MESSAGE) from None
    if content_attachment_id(data) != expected_id:
        raise HTTPException(status_code=502, detail=_STORED_MISMATCH_MESSAGE)
    media_type = sniff_media_type(data)
    if media_type is None:
        raise HTTPException(status_code=422, detail=_STORED_TYPE_MESSAGE)
    return data, media_type


def _image_response(data: bytes, media_type: str) -> Response:
    return Response(
        content=data,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )


async def _thumbnail_response(storage: Any, session_id: str, expected_id: str) -> Response:
    """返回缩略图。没有就读原图现场生成并写回；原图无法缩小（损坏、像素过多）时返回原图。"""
    sha = expected_id[len(ATTACHMENT_ID_PREFIX) :]
    try:
        thumb = await run_in_threadpool(storage.get_bytes, session_attachment_thumb_key(session_id, sha))
    except ObjectNotFound:
        data, media_type = await _load_image(storage, session_id, expected_id)
        try:
            thumb = await run_in_threadpool(build_thumbnail, storage, session_id, sha, data)
        except ThumbnailError:
            return _image_response(data, media_type)
    return _image_response(thumb, THUMB_MEDIA_TYPE)


@router.get("/{session_id}/attachments/{attachment_id}")
async def get_attachment(
    session_id: SessionId,
    attachment_id: Annotated[str, Path(pattern=ATTACHMENT_ID_PATTERN)],
    repo: SessionRepo,
    storage: StorageDep,
    size: Annotated[Literal["thumb"] | None, Query()] = None,
) -> Response:
    """返回本会话的一张附件图片，用于页面回显。不属于本会话或不存在时返回 422。

    size=thumb 返回缩略图（WebP），不带参数返回原图。
    """
    await require_active_session(repo, session_id)
    if size == "thumb":
        return await _thumbnail_response(storage, session_id, attachment_id)
    data, media_type = await _load_image(storage, session_id, attachment_id)
    return _image_response(data, media_type)
