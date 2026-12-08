"""版本记录的对外形态。会话详情和版本接口共用，保证两边字段一致。"""

from __future__ import annotations

from typing import Any


def public_version(row: dict[str, Any], *, with_code: bool) -> dict[str, Any]:
    """files、previews 只给出有哪些格式和视角，不给对象键；下载走版本文件接口。"""
    out = {
        "version": row["version"],
        "parts": row["parts"],
        "changes": row["changes"],
        "files": sorted(row["files"]),
        "previews": sorted(row["previews"]),
        "is_current": row["is_current"],
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "message_id": row.get("message_id"),
    }
    if with_code:
        out["code"] = row["code"]
    return out
