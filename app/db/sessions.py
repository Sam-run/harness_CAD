"""会话与对话记录的 PostgreSQL 仓库（docs/web-migration.md 6.5）。

删除会话是软删除：mark_deleted 只设置 deleted_at，行和对话记录都保留。
列表（list）只返回未删除的会话；get 会返回已删除的会话，由调用方判断 deleted_at。

仓库绑定一个 owner_id（见 app/api/deps.py 的 get_owner_id）。create 写入它，list_sessions、get、
mark_deleted 只处理这个 owner 的会话，别人的会话按不存在处理。路由都先用 get 检查会话，所以
append_message、list_messages、update_sandbox 不再单独过滤。
"""

from __future__ import annotations

import json
import secrets
from typing import Any

from app.db.pool import Database

_SESSION_COLUMNS = "id, title, sandbox_id, sandbox_tool, sandbox_state, created_at, deleted_at"
_MESSAGE_COLUMNS = "id, session_id, role, content, tool_calls, attachment_ids, created_at"

_CREATE_SQL = f"""
INSERT INTO sessions (id, owner_id, title, sandbox_tool)
VALUES ($1, $2, $3, $4)
RETURNING {_SESSION_COLUMNS}
"""

_GET_SQL = f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE id = $1 AND owner_id = $2"
# 历史记录只读查看：不按 owner 过滤
_GET_ANY_SQL = f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE id = $1"

_LIST_SQL = f"""
SELECT {_SESSION_COLUMNS} FROM sessions
WHERE deleted_at IS NULL AND owner_id = $1
ORDER BY created_at DESC
"""

# COALESCE 保证重复删除时保留第一次的删除时间。
_MARK_DELETED_SQL = """
UPDATE sessions SET deleted_at = COALESCE(deleted_at, now())
WHERE id = $1 AND owner_id = $2
RETURNING id
"""

_UPDATE_SANDBOX_SQL = f"""
UPDATE sessions SET sandbox_id = $2, sandbox_state = $3
WHERE id = $1
RETURNING {_SESSION_COLUMNS}
"""

_APPEND_MESSAGE_SQL = f"""
INSERT INTO messages (session_id, role, content, tool_calls, attachment_ids)
VALUES ($1, $2, $3, $4::jsonb, $5::jsonb)
RETURNING {_MESSAGE_COLUMNS}
"""

_LIST_MESSAGES_SQL = f"""
SELECT {_MESSAGE_COLUMNS} FROM messages
WHERE session_id = $1
ORDER BY id
"""


def new_session_id() -> str:
    return f"sess-{secrets.token_hex(8)}"


def _session(row: Any) -> dict[str, Any]:
    return dict(row)


def _message(row: Any) -> dict[str, Any]:
    record = dict(row)
    # tool_calls、attachment_ids 是 jsonb。asyncpg 默认返回字符串，这里解码成 Python 对象。
    if isinstance(record["tool_calls"], str):
        record["tool_calls"] = json.loads(record["tool_calls"])
    if isinstance(record.get("attachment_ids"), str):
        record["attachment_ids"] = json.loads(record["attachment_ids"])
    return record


class SessionRepository:
    """会话仓库。db 是 asyncpg 连接池或连接，owner_id 是当前使用者的 ID。"""

    # 为 True 时 require_active_session 放行已软删除的会话（见 ReadAnySessionRepository）
    include_deleted = False

    def __init__(self, db: Database, owner_id: str) -> None:
        self._db = db
        self._owner_id = owner_id

    async def create(self, *, title: str = "", sandbox_tool: str | None = None) -> dict[str, Any]:
        """新建属于当前 owner 的会话。沙箱在之后由 update_sandbox 记录。"""
        row = await self._db.fetchrow(_CREATE_SQL, new_session_id(), self._owner_id, title, sandbox_tool)
        return _session(row)

    async def get(self, session_id: str) -> dict[str, Any] | None:
        """返回当前 owner 的会话，包括已软删除的。不存在或属于别人时返回 None。"""
        row = await self._db.fetchrow(_GET_SQL, session_id, self._owner_id)
        return None if row is None else _session(row)

    async def list_sessions(self) -> list[dict[str, Any]]:
        """返回当前 owner 未删除的会话，按创建时间从新到旧排序。"""
        rows = await self._db.fetch(_LIST_SQL, self._owner_id)
        return [_session(row) for row in rows]

    async def mark_deleted(self, session_id: str) -> bool:
        """软删除会话：设置 deleted_at，不删除行。返回 False 表示会话不存在或属于别人。"""
        deleted_id = await self._db.fetchval(_MARK_DELETED_SQL, session_id, self._owner_id)
        return deleted_id is not None

    async def update_sandbox(
        self,
        session_id: str,
        *,
        sandbox_id: str | None,
        sandbox_state: str | None,
    ) -> dict[str, Any] | None:
        """记录会话当前的沙箱 ID 和状态。会话不存在时返回 None。"""
        row = await self._db.fetchrow(_UPDATE_SANDBOX_SQL, session_id, sandbox_id, sandbox_state)
        return None if row is None else _session(row)

    async def append_message(
        self,
        session_id: str,
        *,
        role: str,
        content: str,
        tool_calls: list[Any] | None = None,
        attachment_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """追加一条对话记录。role 必须是 system、user、assistant 或 tool（数据库约束）。

        attachment_ids 是这条消息附带的图片附件 ID，空列表按没有图片处理。
        """
        tool_calls_json = None if tool_calls is None else json.dumps(tool_calls, ensure_ascii=False)
        attachment_json = json.dumps(attachment_ids) if attachment_ids else None
        row = await self._db.fetchrow(
            _APPEND_MESSAGE_SQL, session_id, role, content, tool_calls_json, attachment_json
        )
        return _message(row)

    async def list_messages(self, session_id: str) -> list[dict[str, Any]]:
        """返回会话的全部对话记录，按写入顺序排列。"""
        rows = await self._db.fetch(_LIST_MESSAGES_SQL, session_id)
        return [_message(row) for row in rows]


_READ_ONLY_MESSAGE = "历史记录查看是只读的"


class ReadOnlySessionError(PermissionError):
    """历史记录只读查看时调用了写方法。正常路由不会走到这里，出现说明有 GET 路由在写数据。"""


class ReadAnySessionRepository(SessionRepository):
    """历史记录只读查看用的仓库（app/api/deps.py 的 get_sessions 只在 GET/HEAD 请求里给出它）。

    get 不按 owner 过滤，已软删除的会话也返回（include_deleted）。list_sessions 仍是当前 owner 自己的会话，
    页面顶部的会话下拉用它。写方法一律拒绝。
    """

    include_deleted = True

    async def get(self, session_id: str) -> dict[str, Any] | None:
        row = await self._db.fetchrow(_GET_ANY_SQL, session_id)
        return None if row is None else _session(row)

    async def create(self, *, title: str = "", sandbox_tool: str | None = None) -> dict[str, Any]:
        raise ReadOnlySessionError(_READ_ONLY_MESSAGE)

    async def mark_deleted(self, session_id: str) -> bool:
        raise ReadOnlySessionError(_READ_ONLY_MESSAGE)

    async def update_sandbox(
        self,
        session_id: str,
        *,
        sandbox_id: str | None,
        sandbox_state: str | None,
    ) -> dict[str, Any] | None:
        raise ReadOnlySessionError(_READ_ONLY_MESSAGE)

    async def append_message(
        self,
        session_id: str,
        *,
        role: str,
        content: str,
        tool_calls: list[Any] | None = None,
        attachment_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        raise ReadOnlySessionError(_READ_ONLY_MESSAGE)
