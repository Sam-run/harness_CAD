"""一轮对话的事件流仓库（表 turn_events，docs/agent-chat-redesign.md 4.4）。

每个事件有 (turn_id, seq)，seq 从 1 开始。页面刷新后按 seq 重放，SSE 断线重连用 Last-Event-ID 续传。
终态事件是 done 或 error：一个会话最近一轮没有终态事件，说明它还在跑，或者服务重启时被中断了。
"""

from __future__ import annotations

import json
from typing import Any

from app.db.pool import Database

TERMINAL_TYPES = ("done", "error")

_INSERT_SQL = "INSERT INTO turn_events (session_id, turn_id, seq, event) VALUES ($1, $2, $3, $4::jsonb)"
_AFTER_SQL = "SELECT seq, event FROM turn_events WHERE turn_id = $1 AND seq > $2 ORDER BY seq"
_LAST_TURN_SQL = "SELECT turn_id FROM turn_events WHERE session_id = $1 ORDER BY id DESC LIMIT 1"
_SESSION_TURNS_SQL = "SELECT DISTINCT turn_id FROM turn_events WHERE session_id = $1"
_SESSION_EVENTS_SQL = "SELECT turn_id, event FROM turn_events WHERE session_id = $1 ORDER BY id"
# 没有终态事件的轮次：服务重启后它们不会再有后续事件
_UNFINISHED_SQL = """
SELECT t.session_id, t.turn_id, max(t.seq) AS last_seq
FROM turn_events t
GROUP BY t.session_id, t.turn_id
HAVING NOT bool_or(t.event->>'type' IN ('done', 'error'))
"""


def _event(value: Any) -> dict[str, Any]:
    return json.loads(value) if isinstance(value, str) else dict(value)


class TurnEventRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def append(self, session_id: str, turn_id: str, seq: int, event: dict[str, Any]) -> None:
        await self._db.execute(_INSERT_SQL, session_id, turn_id, seq, json.dumps(event, ensure_ascii=False))

    async def after(self, turn_id: str, seq: int = 0) -> list[tuple[int, dict[str, Any]]]:
        """seq 之后的全部事件，按 seq 升序。"""
        return [(row["seq"], _event(row["event"])) for row in await self._db.fetch(_AFTER_SQL, turn_id, seq)]

    async def last_turn_id(self, session_id: str) -> str | None:
        row = await self._db.fetchrow(_LAST_TURN_SQL, session_id)
        return None if row is None else row["turn_id"]

    async def turn_ids(self, session_id: str) -> set[str]:
        """会话里出现过的全部轮次 ID。用来确认请求里的 turn_id 属于这个会话。"""
        return {row["turn_id"] for row in await self._db.fetch(_SESSION_TURNS_SQL, session_id)}

    async def session_events(self, session_id: str) -> list[tuple[str, dict[str, Any]]]:
        """会话里全部轮次的事件，按写入顺序，每项是 (turn_id, 事件)。"""
        return [(row["turn_id"], _event(row["event"])) for row in await self._db.fetch(_SESSION_EVENTS_SQL, session_id)]

    async def close_unfinished(self, message: str) -> int:
        """给所有没有终态事件的轮次补一个 error 事件。启动时调用，返回补了几个。"""
        rows = await self._db.fetch(_UNFINISHED_SQL)
        for row in rows:
            await self.append(row["session_id"], row["turn_id"], row["last_seq"] + 1, {"type": "error", "message": message, "interrupted": True})
        return len(rows)
