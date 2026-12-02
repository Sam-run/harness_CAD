"""图片附件的存取（docs/web-migration.md 5：lib/images.js 对应 app/services/attachments.py）。

附件 ID 的形式是 ``sha256:<64 位小写十六进制>``，由字节的 sha256 在本地算出。
同一个字节内容在同一会话里只上传一次：对象已存在时直接返回 ID，不重复上传。

与 lib/images.js 的规则保持一致：
- 从文件头识别格式（PNG、JPEG、WebP），不信任调用方声明的 media_type。
  声明与文件头不符时拒绝，避免模型读到的内容和用户声明的不一样。
- 读取时会核对 sha256，所以上传时存入的字节必须与 ID 的哈希一致。
"""

from __future__ import annotations

import hashlib
from typing import Protocol

from app.storage.cos import get_storage
from app.storage.errors import InvalidStorageInput
from app.storage.keys import session_attachment_key

# 单个附件的大小上限（字节）。
# 与 lib/images.js 的 MAX_IMAGE_BYTES（12 MiB）保持一致：超过这个值的附件读取时会被拒绝，
# 所以入库时也拒绝。这是 @coordinator 的决定（2026-12-02）。docs/web-migration.md 没有给出
# 附件大小限制，这个值是否合适仍待确认。本轮不做压缩。
MAX_ATTACHMENT_BYTES = 12 * 1024 * 1024

# 允许的图片类型。键是 media_type，值是文件头识别出的类型，两者必须相同。
ALLOWED_MEDIA_TYPES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp"}
)

ID_PREFIX = "sha256:"


class AttachmentStore(Protocol):
    """附件需要的存储操作。CosStorage 满足这个协议。"""

    def exists(self, key: str) -> bool: ...

    def put_bytes(self, key: str, data: bytes, content_type: str) -> None: ...


def sniff_media_type(data: bytes) -> str | None:
    """按文件头判断图片类型。与 lib/images.js 的 sniffMediaType 判断依据相同。"""
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def attachment_id(data: bytes) -> str:
    """返回 ``sha256:<hex>`` 形式的附件 ID。"""
    return ID_PREFIX + hashlib.sha256(data).hexdigest()


def put_attachment(
    session_id: str,
    data: bytes,
    media_type: str,
    *,
    storage: AttachmentStore | None = None,
) -> str:
    """保存图片附件到会话，返回附件 ID。

    校验顺序：媒体类型、大小、文件头与声明是否一致，最后才访问存储。
    已存在的对象不再上传（按 sha256 去重）。

    storage 默认使用进程共用的 COS 存储，测试时可以注入假存储。
    """
    if not isinstance(data, (bytes, bytearray)):
        raise InvalidStorageInput("附件内容必须是字节")
    if media_type not in ALLOWED_MEDIA_TYPES:
        raise InvalidStorageInput("只支持 PNG、JPEG、WebP 图片")
    if len(data) == 0:
        raise InvalidStorageInput("附件内容为空")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise InvalidStorageInput(
            f"附件超过大小上限 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MiB"
        )
    actual = sniff_media_type(bytes(data))
    if actual != media_type:
        raise InvalidStorageInput("文件内容与声明的图片类型不符")

    digest = attachment_id(bytes(data))
    sha = digest[len(ID_PREFIX) :]
    key = session_attachment_key(session_id, sha)

    store = storage if storage is not None else get_storage()
    if not store.exists(key):
        store.put_bytes(key, bytes(data), media_type)
    return digest
