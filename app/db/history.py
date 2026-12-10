"""历史记录页（/?history）的查询：所有使用者的会话，带删除状态和第一条用户消息。

不按 owner 过滤，只给通过口令校验的接口使用（app/api/history.py）。
"""

from __future__ import annotations

import json
from typing import Any, Literal

from app.db.pool import Database

HistoryStatus = Literal["all", "active", "deleted"]

# 列表里“问题”的最大字数。完整内容在会话详情里看。
QUESTION_MAX_CHARS = 200

# 每个会话取第一条用户消息作为“问题”。messages_session_order 索引 (session_id, id) 支撑 LATERAL 子查询。
_LIST_SQL = """
SELECT s.id, s.title, s.created_at, s.deleted_at,
       left(q.content, $4::int) AS question,
       q.attachment_ids AS question_attachments
FROM sessions s
LEFT JOIN LATERAL (
    SELECT m.content, m.attachment_ids FROM messages m
    WHERE m.session_id = s.id AND m.role = 'user'
    ORDER BY m.id
    LIMIT 1
) q ON true
WHERE $1::text = 'all'
   OR ($1::text = 'active' AND s.deleted_at IS NULL)
   OR ($1::text = 'deleted' AND s.deleted_at IS NOT NULL)
ORDER BY s.created_at DESC, s.id DESC
LIMIT $2::int OFFSET $3::int
"""

_COUNTS_SQL = """
SELECT count(*) AS all_count,
       count(*) FILTER (WHERE deleted_at IS NULL) AS active_count,
       count(*) FILTER (WHERE deleted_at IS NOT NULL) AS deleted_count
FROM sessions
"""


def _image_count(value: Any) -> int:
    # attachment_ids 是 jsonb 数组，asyncpg 默认返回字符串；没有图片时为 NULL
    items = json.loads(value) if isinstance(value, str) else value
    return len(items) if isinstance(items, list) else 0


class HistoryRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def list(self, *, status: HistoryStatus, limit: int, offset: int) -> list[dict[str, Any]]:
        """按创建时间从新到旧的一页会话。deleted 表示已软删除，question 为空表示还没有用户消息。"""
        rows = await self._db.fetch(_LIST_SQL, status, limit, offset, QUESTION_MAX_CHARS)
        return [
            {
                "id": row["id"],
                "title": row["title"],
                "question": row["question"],
                "image_count": _image_count(row["question_attachments"]),
                "created_at": row["created_at"],
                "deleted_at": row["deleted_at"],
                "deleted": row["deleted_at"] is not None,
            }
            for row in rows
        ]

    async def counts(self) -> dict[str, int]:
        """全部、未删除、已删除的会话数。"""
        row = await self._db.fetchrow(_COUNTS_SQL)
        return {"all": row["all_count"], "active": row["active_count"], "deleted": row["deleted_count"]}
