"""COS 对象键的生成与校验（docs/web-migration.md 6.6）。

所有键都由这里的函数生成。每个输入先过格式校验，再拼成键，所以键里不会出现斜杠、
空路径段、“.”或“..”。
"""

from __future__ import annotations

import re

from app.storage.errors import InvalidStorageInput

# 会话 ID 格式与 app/db/sessions.py 的 new_session_id() 一致：sess- 加 8 字节的十六进制（16 位）。
SESSION_ID_PATTERN = re.compile(r"sess-[0-9a-f]{16}")

# 旧流程的任务 ID 格式。新流程不再产生这种键，保留它是为了仍能读写 COS 里已有的旧布局对象。
JOB_ID_PATTERN = re.compile(r"job-[0-9a-f]{12}")

# 附件的 sha256：64 位小写十六进制。
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")

# 模型文件名（不含扩展名）：字母或数字开头，之后允许字母、数字、下划线、连字符，最长 64 位。
# 不允许点号，文件名无法带上额外后缀，也无法构造“..”。
NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")

# 模型文件扩展名。大小写必须完全一致。
MODEL_EXTENSIONS: tuple[str, ...] = ("FCStd", "STEP", "STL", "GLB", "DXF")

# 预览图的视角，与 contracts/cad-tools.json 中 cad_render_preview 的 views 枚举一致。
PREVIEW_VIEWS: tuple[str, ...] = ("iso", "front", "side", "top")


# 版本号：从 1 开始的正整数，不带前导零，最多 6 位（一个会话不会有一百万个版本）。
VERSION_PATTERN = re.compile(r"[1-9][0-9]{0,5}")


def _require(pattern: re.Pattern[str], value: object, label: str) -> str:
    """值必须是字符串，且整体匹配 pattern。fullmatch 不接受结尾换行。"""
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise InvalidStorageInput(f"{label} 格式不对")
    return value


def shared_attachment_key(sha256: object) -> str:
    """不分会话的附件键：attachments/{sha256}。"""
    return f"attachments/{_require(SHA256_PATTERN, sha256, '附件 sha256')}"


def session_attachment_key(session_id: object, sha256: object) -> str:
    """会话内的附件键：sessions/{session_id}/attachments/{sha256}。上传时使用这一种。"""
    sid = _require(SESSION_ID_PATTERN, session_id, "会话 ID")
    return (
        f"sessions/{sid}/attachments/{_require(SHA256_PATTERN, sha256, '附件 sha256')}"
    )


def session_attachment_thumb_key(session_id: object, sha256: object) -> str:
    """会话内附件的缩略图键：sessions/{session_id}/thumbnails/{sha256}.webp。

    sha256 是原图的哈希，不是缩略图自己的。缩略图按会话存放，别的会话读不到。
    """
    sid = _require(SESSION_ID_PATTERN, session_id, "会话 ID")
    return f"sessions/{sid}/thumbnails/{_require(SHA256_PATTERN, sha256, '附件 sha256')}.webp"


def model_file_key(
    session_id: object, job_id: object, name: object, ext: object
) -> str:
    """模型文件键：sessions/{session_id}/jobs/{job_id}/models/{name}.{ext}。

    扩展名必须是 MODEL_EXTENSIONS 中的一个。
    """
    sid = _require(SESSION_ID_PATTERN, session_id, "会话 ID")
    jid = _require(JOB_ID_PATTERN, job_id, "任务 ID")
    fname = _require(NAME_PATTERN, name, "模型文件名")
    if not isinstance(ext, str) or ext not in MODEL_EXTENSIONS:
        raise InvalidStorageInput("模型文件扩展名不在允许列表中")
    return f"sessions/{sid}/jobs/{jid}/models/{fname}.{ext}"


def preview_key(session_id: object, job_id: object, view: object) -> str:
    """预览图键：sessions/{session_id}/jobs/{job_id}/previews/{view}.png。"""
    sid = _require(SESSION_ID_PATTERN, session_id, "会话 ID")
    jid = _require(JOB_ID_PATTERN, job_id, "任务 ID")
    if not isinstance(view, str) or view not in PREVIEW_VIEWS:
        raise InvalidStorageInput("预览视角不在允许列表中")
    return f"sessions/{sid}/jobs/{jid}/previews/{view}.png"


def version_file_key(session_id: object, version: object, ext: object) -> str:
    """版本的模型文件键：sessions/{session_id}/versions/{n}/model.{ext}。扩展名必须是 MODEL_EXTENSIONS 之一。"""
    sid = _require(SESSION_ID_PATTERN, session_id, "会话 ID")
    n = _require(VERSION_PATTERN, str(version) if isinstance(version, int) and not isinstance(version, bool) else version, "版本号")
    if not isinstance(ext, str) or ext not in MODEL_EXTENSIONS:
        raise InvalidStorageInput("模型文件扩展名不在允许列表中")
    return f"sessions/{sid}/versions/{n}/model.{ext}"


def version_preview_key(session_id: object, version: object, view: object) -> str:
    """版本的预览图键：sessions/{session_id}/versions/{n}/preview_{view}.png。"""
    sid = _require(SESSION_ID_PATTERN, session_id, "会话 ID")
    n = _require(VERSION_PATTERN, str(version) if isinstance(version, int) and not isinstance(version, bool) else version, "版本号")
    if not isinstance(view, str) or view not in PREVIEW_VIEWS:
        raise InvalidStorageInput("预览视角不在允许列表中")
    return f"sessions/{sid}/versions/{n}/preview_{view}.png"


# 合法的键必须匹配下面七种之一。底层存储接收的键都要先过这一关，
# 所以即使调用方自己拼键，也写不出布局之外的对象。
_KEY_RE = re.compile(
    "|".join(
        [
            rf"attachments/{SHA256_PATTERN.pattern}",
            rf"sessions/{SESSION_ID_PATTERN.pattern}/attachments/{SHA256_PATTERN.pattern}",
            rf"sessions/{SESSION_ID_PATTERN.pattern}/thumbnails/{SHA256_PATTERN.pattern}\.webp",
            (
                rf"sessions/{SESSION_ID_PATTERN.pattern}/jobs/{JOB_ID_PATTERN.pattern}/models/"
                rf"{NAME_PATTERN.pattern}\.(?:{'|'.join(MODEL_EXTENSIONS)})"
            ),
            (
                rf"sessions/{SESSION_ID_PATTERN.pattern}/jobs/{JOB_ID_PATTERN.pattern}/previews/"
                rf"(?:{'|'.join(PREVIEW_VIEWS)})\.png"
            ),
            rf"sessions/{SESSION_ID_PATTERN.pattern}/versions/{VERSION_PATTERN.pattern}/model\.(?:{'|'.join(MODEL_EXTENSIONS)})",
            (
                rf"sessions/{SESSION_ID_PATTERN.pattern}/versions/{VERSION_PATTERN.pattern}/"
                rf"preview_(?:{'|'.join(PREVIEW_VIEWS)})\.png"
            ),
        ]
    )
)


def validate_key(key: object) -> str:
    """确认键属于存储布局之一，返回原值。不符合则抛出 InvalidStorageInput。"""
    if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
        raise InvalidStorageInput("对象键不符合存储布局")
    return key
