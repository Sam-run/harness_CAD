"""真实 PostgreSQL 测试：建表、会话与消息读写、会话软删除。

运行条件：RUN_LIVE_TESTS=1 且 TEST_DATABASE_URL 指向一个可写的测试库。
测试库只能是专用库，测试会向 sessions、messages 等表写入数据，并在结束时删除自己创建的行。
这里不读取 DATABASE_URL，避免误连生产库。
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest

from app.db.pool import apply_schema, create_pool
from app.db.sessions import SessionRepository

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_LIVE_TESTS") != "1" or not DSN,
    reason="需要 RUN_LIVE_TESTS=1 和 TEST_DATABASE_URL",
)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


async def _scenario() -> None:
    pool = await create_pool(dsn=DSN, min_size=1, max_size=4)
    sessions = SessionRepository(pool)
    session_id: str | None = None
    try:
        # 两次建表都必须成功，证明 schema.sql 可以重复执行。
        await apply_schema(pool)
        await apply_schema(pool)

        session = await sessions.create(title="live 测试", sandbox_tool="live")
        session_id = session["id"]
        assert session["deleted_at"] is None

        await sessions.update_sandbox(session_id, sandbox_id="sbx-live", sandbox_state="running")
        after = await sessions.get(session_id)
        assert after is not None and after["sandbox_state"] == "running"

        await sessions.append_message(session_id, role="user", content="第一条")
        await sessions.append_message(
            session_id,
            role="assistant",
            content="第二条",
            tool_calls=[{"name": "cad_create_plan", "args": {"面": "圆形"}}],
        )
        messages = await sessions.list_messages(session_id)
        assert [m["content"] for m in messages] == ["第一条", "第二条"]
        assert messages[1]["tool_calls"] == [{"name": "cad_create_plan", "args": {"面": "圆形"}}]

        # 软删除：行保留，列表不再返回。
        assert await sessions.mark_deleted(session_id) is True
        assert await sessions.mark_deleted(session_id) is True  # 重复删除也成功
        deleted = await sessions.get(session_id)
        assert deleted is not None and deleted["deleted_at"] is not None
        assert all(s["id"] != session_id for s in await sessions.list_sessions())

    finally:
        # 只删除本测试创建的行。sessions 的删除放在最后，因为 messages 引用它。
        async with pool.acquire() as conn, conn.transaction():
            if session_id is not None:
                await conn.execute("DELETE FROM messages WHERE session_id = $1", session_id)
                await conn.execute("DELETE FROM sessions WHERE id = $1", session_id)
        await pool.close()


def test_真实数据库_建表_会话_消息_软删除():
    run(_scenario())
