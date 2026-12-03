"""对话状态的 PostgreSQL 仓库（表 chat_states）。

每个会话一行：history 是 pydantic-ai 的消息历史（整条 JSON），waiting_call_ids 与 waiting_questions
记录尚未作答的澄清问题。waiting_call_ids 为空表示可以发送新消息。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from app.db.pool import Database

_GET_SQL = "SELECT history, waiting_call_ids, waiting_questions FROM chat_states WHERE session_id = $1"

_UPSERT_SQL = """
INSERT INTO chat_states (session_id, history, waiting_call_ids, waiting_questions, updated_at)
VALUES ($1, $2::jsonb, $3::jsonb, $4::jsonb, now())
ON CONFLICT (session_id) DO UPDATE SET
    history = EXCLUDED.history,
    waiting_call_ids = EXCLUDED.waiting_call_ids,
    waiting_questions = EXCLUDED.waiting_questions,
    updated_at = now()
"""


@dataclass
class ChatState:
    history_json: str = "[]"
    waiting_call_ids: list[str] = field(default_factory=list)
    waiting_questions: list[dict[str, Any]] = field(default_factory=list)


def _as_json_value(value: Any) -> Any:
    # asyncpg 对 jsonb 默认返回字符串；注册了编解码器时已经是 Python 对象。
    return json.loads(value) if isinstance(value, str) else value


class PgChatRepository:
    """对话状态仓库。db 是 asyncpg 连接池。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def load(self, session_id: str) -> ChatState:
        row = await self._db.fetchrow(_GET_SQL, session_id)
        if row is None:
            return ChatState()
        # history 是 JSON 数组，decode 后再 dumps，得到与写入时等价的文本。
        history = _as_json_value(row["history"])
        return ChatState(
            history_json=json.dumps(history, ensure_ascii=False),
            waiting_call_ids=list(_as_json_value(row["waiting_call_ids"]) or []),
            waiting_questions=list(_as_json_value(row["waiting_questions"]) or []),
        )

    async def save(self, session_id: str, state: ChatState) -> None:
        await self._db.execute(
            _UPSERT_SQL,
            session_id,
            state.history_json,
            json.dumps(state.waiting_call_ids),
            json.dumps(state.waiting_questions, ensure_ascii=False),
        )
