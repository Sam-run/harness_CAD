"""PostgreSQL 持久化层：连接池、建表、任务仓库和会话仓库（docs/web-migration.md 6.5）。

导入本包不需要 asyncpg。只有调用 create_pool 时才会导入它。
"""

from app.db.jobs import PgJobRepository
from app.db.pool import DbError, apply_schema, create_pool
from app.db.sessions import SessionRepository

__all__ = [
    "DbError",
    "PgJobRepository",
    "SessionRepository",
    "apply_schema",
    "create_pool",
]
