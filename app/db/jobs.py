"""PostgreSQL 版任务仓库，实现 app/services/jobs.py 中的 JobRepository 协议。

jobs.data 保存整条任务记录，job_history 保存每次状态转换。

并发说明（多进程部署）：
    save 是一条 upsert 语句，单独执行时是原子的，但它不能防止丢失更新。
    jobs.mutate_job 的读改写分成两步：get 读出记录，改完后 save 写回。两步之间另一个进程可能已经写入。
    因此读改写必须放在 locked(job_id) 块里执行：它开启事务，对 jobs 行加 FOR UPDATE 行锁，
    块内的 get、save、append_history 都使用同一个连接，直到事务提交才释放锁。
    jobs.py 里的 asyncio 锁只在一个进程内有效，不能代替行锁。

    调用方式（把 locked 产出的仓库传给 mutate_job，不要传连接池）：
        async with repo.locked(job_id) as tx_repo:
            await mutate_job(tx_repo, job_id, fn)
    fn 应当只做内存计算。持有行锁期间不要调用模型或沙箱，否则会长时间占用连接和锁。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from app.db.pool import Database

_GET_SQL = "SELECT data FROM jobs WHERE job_id = $1"

_UPSERT_SQL = """
INSERT INTO jobs (job_id, session_id, state, data, updated_at)
VALUES ($1, $2, $3, $4::jsonb, $5)
ON CONFLICT (job_id) DO UPDATE SET
    session_id = EXCLUDED.session_id,
    state = EXCLUDED.state,
    data = EXCLUDED.data,
    updated_at = EXCLUDED.updated_at
"""

# from_state 取自同一任务的最后一行 to_state，在同一条语句里完成，不需要先读再写。
_HISTORY_SQL = """
INSERT INTO job_history (job_id, from_state, to_state, at, note)
VALUES (
    $1,
    (SELECT h.to_state FROM job_history h WHERE h.job_id = $1 ORDER BY h.id DESC LIMIT 1),
    $2,
    $3,
    $4
)
"""

_LIST_SQL = "SELECT data FROM jobs ORDER BY updated_at DESC"

_LOCK_SQL = "SELECT 1 FROM jobs WHERE job_id = $1 FOR UPDATE"


def _timestamp(value: Any) -> datetime:
    """把任务记录里的 ISO 字符串（如 2026-12-02T10:40:09.123Z）转成带时区的 datetime。"""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise TypeError("时间字段必须是 ISO 字符串")
    return datetime.fromisoformat(value)


def _decode(value: Any) -> dict[str, Any]:
    # asyncpg 默认把 jsonb 返回为字符串；如果连接上注册了 jsonb 编解码器，则直接是 dict。
    return json.loads(value) if isinstance(value, str) else dict(value)


class PgJobRepository:
    """任务仓库。db 是 asyncpg 连接池或连接，只使用它们共有的查询方法。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, job_id: str) -> dict[str, Any] | None:
        row = await self._db.fetchrow(_GET_SQL, job_id)
        return None if row is None else _decode(row["data"])

    async def save(self, job: dict[str, Any]) -> None:
        # 读改写的并发保护见模块说明。这里的 upsert 本身是原子的，但要想不丢更新，
        # 调用方必须在 locked(job_id) 块里完成 get 和 save。
        await self._db.execute(
            _UPSERT_SQL,
            job["job_id"],
            job.get("session_id"),
            job["state"],
            json.dumps(job, ensure_ascii=False),
            _timestamp(job["updated_at"]),
        )

    async def append_history(self, job_id: str, entry: dict[str, Any]) -> None:
        # 参数顺序与 _HISTORY_SQL 的 VALUES 列一致：$2 是 to_state，$3 是 at，$4 是 note。
        await self._db.execute(
            _HISTORY_SQL,
            job_id,
            entry["state"],
            _timestamp(entry["at"]),
            entry.get("note"),
        )

    async def list(self) -> list[dict[str, Any]]:
        rows = await self._db.fetch(_LIST_SQL)
        return [_decode(row["data"]) for row in rows]

    @asynccontextmanager
    async def locked(self, job_id: str) -> AsyncIterator[PgJobRepository]:
        """在一个事务里锁住任务行，并产出绑定到该事务连接的仓库。

        只能对连接池调用（需要 acquire）。块内抛出的异常会回滚事务，因此未保存的修改不会落库。
        任务不存在时，FOR UPDATE 不锁定任何行，调用方的 get 会得到 None。
        """
        async with self._db.acquire() as conn, conn.transaction():  # type: ignore[attr-defined]
            await conn.execute(_LOCK_SQL, job_id)
            yield PgJobRepository(conn)
