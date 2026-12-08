"""PostgreSQL 持久化层：连接池、建表和各类仓库（docs/web-migration.md 6.5）。

导入本包不需要 asyncpg。只有调用 create_pool 时才会导入它。
"""

from app.db.pool import DbError, apply_schema, create_pool
from app.db.sessions import SessionRepository

__all__ = [
    "DbError",
    "SessionRepository",
    "apply_schema",
    "create_pool",
]
