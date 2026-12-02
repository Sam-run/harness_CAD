"""看图分析路由（docs/web-migration.md 6.1，对应 lib/analysis.js 的 analyzeScene）。

POST /api/sessions/{id}/analyze 的请求体是 {"text": str, "attachment_ids": [str, ...]}，
最多 6 个附件 ID（MAX_IMAGES）。每个 ID 按本会话的 COS 键读出内容，重新计算 sha256 与 ID 比对，
再识别图片类型，构造 ImageInput 后交给 analyze_scene。成功后把用户消息和助手消息各写一行 messages，
并返回 MechanicalScene（JSON 对象）。分析失败时不写对话记录，避免留下没有回复的用户消息。

analyze_scene 通过 get_analyzer 依赖取得，测试可以用 app.dependency_overrides 替换，不需要调用模型。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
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
from app.llm import ImageInput, analyze_scene
from app.llm.client import require_config
from app.llm.errors import LLMError
from app.storage.attachments import attachment_id, sniff_media_type
from app.storage.errors import ObjectNotFound
from app.storage.keys import session_attachment_key

_ATTACHMENT_NOT_FOUND_MESSAGE = "附件不存在或不属于本会话，请先上传到本会话"
_ATTACHMENT_MISMATCH_MESSAGE = "附件内容与记录的 ID 不一致，请重新上传"
_ATTACHMENT_TYPE_MESSAGE = "附件不是支持的图片格式（PNG、JPEG、WebP）"

router = APIRouter(prefix="/api/sessions", tags=["analysis"])

AttachmentId = Annotated[str, StringConstraints(pattern=ATTACHMENT_ID_PATTERN)]

Analyzer = Callable[..., Awaitable[Any]]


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


@router.post("/{session_id}/analyze")
async def analyze(
    session_id: SessionId,
    body: AnalyzeIn,
    repo: SessionRepo,
    storage: StorageDep,
    settings: SettingsDep,
    analyzer: Annotated[Analyzer, Depends(get_analyzer)],
) -> dict[str, Any]:
    """看图和文字分析，返回 MechanicalScene。

    错误：会话不存在 404；Kimi 未配置 503；附件不存在、不属于本会话或内容不符 422；
    模型或 COS 失败 502（由全局处理器映射）；数据库失败 503。
    """
    await require_active_session(repo, session_id)
    _require_llm_config(settings)

    images = [await _load_image(storage, session_id, aid) for aid in body.attachment_ids]
    result = await analyzer(request=body.text, images=images, settings=settings)

    await repo.append_message(session_id, role="user", content=body.text)
    await repo.append_message(
        session_id,
        role="assistant",
        content=json.dumps(result.value, ensure_ascii=False),
    )
    return result.value
