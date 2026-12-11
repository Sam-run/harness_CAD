"""附件缩略图。

对话里的图片只显示成 160px 高，但接口原先返回上传的原图（可达 12 MiB），历史会话打开时下载很慢。
这里把原图缩成最长边 480px 的 WebP，存到 sessions/{sid}/thumbnails/{sha}.webp，
对话里用它，点击放大时才取原图。

两个生成时机：
- 上传后在后台生成（app/api/attachments.py）。
- 请求缩略图时发现没有就当场生成并写回，这样上线前已有的历史图片不需要迁移。

生成失败（图片损坏、像素过多）不是错误：调用方回退到原图。
"""

from __future__ import annotations

import io
import logging
from typing import Protocol

from PIL import Image, ImageOps

from app.storage.errors import StorageError
from app.storage.keys import session_attachment_thumb_key

logger = logging.getLogger(__name__)

# 最长边。对话里缩略图最大显示 160px 高，480 留出 2 倍屏和横竖图的余量。
THUMB_MAX_EDGE = 480
THUMB_QUALITY = 80
THUMB_MEDIA_TYPE = "image/webp"

# 原图像素数上限。PNG 要整张解码成 RGBA，6400 万像素约占 256 MB 内存，再大的图不生成缩略图。
# 手机主摄（4800 万像素）在这个范围内。
MAX_SOURCE_PIXELS = 64_000_000


class ThumbnailError(Exception):
    """无法为这张图片生成缩略图。调用方应回退到原图。"""


class ThumbStore(Protocol):
    """缩略图需要的存储操作。CosStorage 满足这个协议。"""

    def exists(self, key: str) -> bool: ...

    def put_bytes(self, key: str, data: bytes, content_type: str) -> None: ...


def make_thumbnail(data: bytes) -> bytes:
    """把原图缩成最长边 THUMB_MAX_EDGE 的 WebP 字节。原图不够大时不放大。"""
    try:
        with Image.open(io.BytesIO(data)) as source:
            width, height = source.size
            if width * height > MAX_SOURCE_PIXELS:
                raise ThumbnailError("图片像素过多，不生成缩略图")
            # JPEG 解码时直接按 1/2、1/4、1/8 缩小，大图不必整张解码
            source.draft("RGB", (THUMB_MAX_EDGE, THUMB_MAX_EDGE))
            # 手机照片的方向在 EXIF 里，浏览器显示原图时会应用；缩略图不带 EXIF，所以这里先转正
            image = ImageOps.exif_transpose(source)
        has_alpha = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
        image = image.convert("RGBA" if has_alpha else "RGB")
        image.thumbnail((THUMB_MAX_EDGE, THUMB_MAX_EDGE), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, "WEBP", quality=THUMB_QUALITY)
        return out.getvalue()
    except ThumbnailError:
        raise
    except Exception as exc:
        raise ThumbnailError("图片无法解码，不生成缩略图") from exc


def build_thumbnail(store: ThumbStore, session_id: str, sha: str, data: bytes) -> bytes:
    """生成缩略图、写入存储并返回字节。写入失败只记日志，仍返回生成好的缩略图。

    生成失败抛出 ThumbnailError。
    """
    thumb = make_thumbnail(data)
    try:
        store.put_bytes(session_attachment_thumb_key(session_id, sha), thumb, THUMB_MEDIA_TYPE)
    except StorageError:
        logger.warning("缩略图写入存储失败 session=%s", session_id)
    return thumb


def ensure_thumbnail(store: ThumbStore, session_id: str, sha: str, data: bytes) -> None:
    """上传后的后台任务：缩略图不存在时生成。任何失败都只记日志，不影响上传。"""
    try:
        if store.exists(session_attachment_thumb_key(session_id, sha)):
            return
        build_thumbnail(store, session_id, sha, data)
    except (ThumbnailError, StorageError):
        logger.warning("上传后生成缩略图失败 session=%s", session_id, exc_info=True)
