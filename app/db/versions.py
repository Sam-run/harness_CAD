"""CAD 版本的 PostgreSQL 仓库（表 cad_versions，docs/agent-chat-redesign.md 4.4）。

一个会话的版本号从 1 递增，同一时刻只有一个当前版本（部分唯一索引保证）。
分配版本号和切换当前版本都在一个事务里先锁住会话行，所以并发时不会拿到相同版本号，也不会出现两个当前版本。
db 必须是连接池（需要 acquire）。
"""

from __future__ import annotations

import json
from typing import Any

from app.db.pool import Database

_COLUMNS = "id, session_id, version, message_id, parts, changes, files, previews, is_current, created_at"
_FULL_COLUMNS = f"{_COLUMNS}, code"

_LOCK_SESSION_SQL = "SELECT 1 FROM sessions WHERE id = $1 FOR UPDATE"
_NEXT_VERSION_SQL = "SELECT COALESCE(MAX(version), 0) + 1 FROM cad_versions WHERE session_id = $1"
_CLEAR_CURRENT_SQL = "UPDATE cad_versions SET is_current = false WHERE session_id = $1 AND is_current"
_INSERT_SQL = f"""
INSERT INTO cad_versions (session_id, version, message_id, code, parts, changes, files, previews, is_current)
VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7::jsonb, $8::jsonb, true)
RETURNING {_FULL_COLUMNS}
"""
_SET_FILES_SQL = f"""
UPDATE cad_versions SET files = $3::jsonb, previews = $4::jsonb
WHERE session_id = $1 AND version = $2
RETURNING {_FULL_COLUMNS}
"""
_UPDATE_SQL = f"""
UPDATE cad_versions SET code = $3, parts = $4::jsonb, changes = $5::jsonb
WHERE session_id = $1 AND version = $2
RETURNING {_FULL_COLUMNS}
"""
_ATTACH_MESSAGE_SQL = "UPDATE cad_versions SET message_id = $3 WHERE session_id = $1 AND version = ANY($2::int[])"
_LIST_SQL = f"SELECT {_COLUMNS} FROM cad_versions WHERE session_id = $1 ORDER BY version"
_GET_SQL = f"SELECT {_FULL_COLUMNS} FROM cad_versions WHERE session_id = $1 AND version = $2"
_CURRENT_SQL = f"SELECT {_FULL_COLUMNS} FROM cad_versions WHERE session_id = $1 AND is_current"
_SET_CURRENT_SQL = f"UPDATE cad_versions SET is_current = true WHERE session_id = $1 AND version = $2 RETURNING {_FULL_COLUMNS}"


def _json(value: Any) -> Any:
    # asyncpg 默认把 jsonb 返回为字符串；注册了编解码器时已经是 Python 对象
    return json.loads(value) if isinstance(value, str) else value


def _version(row: Any) -> dict[str, Any]:
    data = dict(row)
    for name in ("parts", "changes", "files", "previews"):
        data[name] = _json(data[name])
    return data


class VersionRepository:
    """会话的 CAD 版本。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def create(
        self,
        session_id: str,
        *,
        code: str,
        parts: Any,
        changes: Any,
        message_id: int | None = None,
        files: dict[str, str] | None = None,
        previews: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """新建一个版本并设为当前。返回含代码的版本记录。

        文件的 COS 键含版本号，所以通常先 create（files 为空）拿到版本号，上传后再用 set_files 补上。
        """
        async with self._db.acquire() as conn, conn.transaction():  # type: ignore[attr-defined]
            await conn.execute(_LOCK_SESSION_SQL, session_id)
            number = await conn.fetchval(_NEXT_VERSION_SQL, session_id)
            await conn.execute(_CLEAR_CURRENT_SQL, session_id)
            row = await conn.fetchrow(
                _INSERT_SQL,
                session_id,
                number,
                message_id,
                code,
                json.dumps(parts, ensure_ascii=False),
                json.dumps(changes, ensure_ascii=False),
                json.dumps(files or {}),
                json.dumps(previews or {}),
            )
        return _version(row)

    async def replace(self, session_id: str, version: int, *, code: str, parts: Any, changes: Any) -> dict[str, Any] | None:
        """用同一轮里更新的一次成功运行覆盖这个版本的代码、零件和变化清单。文件另用 set_files 更新。版本不存在返回 None。"""
        row = await self._db.fetchrow(
            _UPDATE_SQL, session_id, version, code, json.dumps(parts, ensure_ascii=False), json.dumps(changes, ensure_ascii=False)
        )
        return None if row is None else _version(row)

    async def set_files(self, session_id: str, version: int, files: dict[str, str], previews: dict[str, str]) -> dict[str, Any] | None:
        row = await self._db.fetchrow(_SET_FILES_SQL, session_id, version, json.dumps(files), json.dumps(previews))
        return None if row is None else _version(row)

    async def attach_message(self, session_id: str, versions: list[int], message_id: int) -> None:
        """把本轮产出的版本关联到助手消息。轮次结束、消息写入之后调用。"""
        if versions:
            await self._db.execute(_ATTACH_MESSAGE_SQL, session_id, versions, message_id)

    async def list(self, session_id: str) -> list[dict[str, Any]]:
        """会话的全部版本，按版本号升序，不含代码（没有 code 键）。"""
        return [_version(row) for row in await self._db.fetch(_LIST_SQL, session_id)]

    async def get(self, session_id: str, version: int) -> dict[str, Any] | None:
        row = await self._db.fetchrow(_GET_SQL, session_id, version)
        return None if row is None else _version(row)

    async def current(self, session_id: str) -> dict[str, Any] | None:
        row = await self._db.fetchrow(_CURRENT_SQL, session_id)
        return None if row is None else _version(row)

    async def set_current(self, session_id: str, version: int) -> dict[str, Any] | None:
        """把 version 设为当前版本（回退）。版本不存在返回 None，原当前版本保持不变。"""
        async with self._db.acquire() as conn, conn.transaction():  # type: ignore[attr-defined]
            await conn.execute(_LOCK_SESSION_SQL, session_id)
            if await conn.fetchrow(_GET_SQL, session_id, version) is None:
                return None
            await conn.execute(_CLEAR_CURRENT_SQL, session_id)
            row = await conn.fetchrow(_SET_CURRENT_SQL, session_id, version)
        return None if row is None else _version(row)
