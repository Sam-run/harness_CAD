"""异步任务的 PostgreSQL 仓库（表 async_tasks）。

分析、规划、建模三类 HTTP 异步调用的状态持久化在这里。内存中的 AnalysisTaskRegistry 仍是
运行中的权威来源（后台协程只写内存），每次状态变化后用 save 同步到数据库，服务重启后用 load_all 恢复。

record 的字段与 app.services.analysis_jobs.AnalysisTask 一致，整条序列化进 data（jsonb）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from app.db.pool import Database

_UPSERT_SQL = """
INSERT INTO async_tasks (task_id, session_id, kind, status, data, finished_at, updated_at)
VALUES ($1, $2, $3, $4, $5::jsonb, $6, now())
ON CONFLICT (task_id) DO UPDATE SET
    status = EXCLUDED.status,
    data = EXCLUDED.data,
    finished_at = EXCLUDED.finished_at,
    updated_at = now()
"""

_LOAD_SQL = "SELECT data FROM async_tasks"

# 启动时把仍为 running 的任务改成 failed，并写入 error 文案。data 里的 status、error 同步更新。
_MARK_INTERRUPTED_SQL = """
UPDATE async_tasks SET
    status = 'failed',
    finished_at = now(),
    updated_at = now(),
    data = jsonb_set(jsonb_set(data, '{status}', '"failed"'), '{error}', to_jsonb($1::text))
WHERE status = 'running'
"""


def _decode(value: Any) -> dict[str, Any]:
    # asyncpg 默认把 jsonb 返回为字符串；注册了编解码器时直接是 dict。
    return json.loads(value) if isinstance(value, str) else dict(value)


def _finished_at(value: float | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value, tz=UTC)


class PgTaskRepository:
    """异步任务仓库。db 是 asyncpg 连接池。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def save_record(self, record: Any) -> None:
        """注册表回调用：接收 AnalysisTask 对象，序列化后保存。"""
        await self.save(record.to_dict())

    async def save(self, record: dict[str, Any]) -> None:
        """整条记录 upsert。record 必须含 task_id、session_id、kind、status；finished_at 为 Unix 秒或 None。"""
        await self._db.execute(
            _UPSERT_SQL,
            record["task_id"],
            record["session_id"],
            record["kind"],
            record["status"],
            json.dumps(record, ensure_ascii=False, default=str),
            _finished_at(record.get("finished_at")),
        )

    async def load_all(self) -> list[dict[str, Any]]:
        """读出全部任务，用于启动时恢复内存缓存。"""
        rows = await self._db.fetch(_LOAD_SQL)
        return [_decode(row["data"]) for row in rows]

    async def mark_interrupted(self, message: str) -> int:
        """把启动时仍为 running 的任务标为失败。后台协程已随进程消失，不会再有结果。返回受影响的行数。"""
        status = await self._db.execute(_MARK_INTERRUPTED_SQL, message)
        # asyncpg 返回形如 "UPDATE 3" 的状态字符串
        try:
            return int(str(status).rsplit(" ", 1)[-1])
        except ValueError:
            return 0
