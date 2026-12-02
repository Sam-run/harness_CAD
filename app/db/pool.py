"""PostgreSQL 连接池与建表（docs/web-migration.md 6.5）。

asyncpg 只在建连接池时才导入，所以导入本模块不需要安装 asyncpg。
连接串来自 app/config.py 的 DATABASE_URL（SecretStr），只在交给 asyncpg 的那一刻取出明文。
本模块不写日志，异常消息里也不包含连接串或密码。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
POOL_MIN_SIZE = 1
POOL_MAX_SIZE = 10
ERROR_TEXT_LIMIT = 200
SECRET_MASK = "***"


class DbError(Exception):
    """数据库相关错误。消息不包含连接串或密码。"""


class Database(Protocol):
    """连接池和连接共用的查询方法。仓库只依赖这些方法；PgJobRepository.locked 另外需要连接池的 acquire。"""

    async def execute(self, query: str, *args: Any) -> str: ...

    async def fetch(self, query: str, *args: Any) -> list[Any]: ...

    async def fetchrow(self, query: str, *args: Any) -> Any: ...

    async def fetchval(self, query: str, *args: Any) -> Any: ...


def _mask_secrets(dsn: str) -> tuple[str, ...]:
    """连接串本身，以及密码的编码形式和解码形式，都需要从错误消息里去掉。

    驱动的错误消息可能输出解码后的密码（如 p@ss），也可能输出 URL 中的编码形式（如 p%40ss）。
    """
    secrets = [dsn]
    try:
        password = urlsplit(dsn).password
    except ValueError:
        password = None
    if password:
        secrets.extend([password, unquote(password)])
    return tuple(sorted({secret for secret in secrets if secret}, key=len, reverse=True))


def _safe_message(exc: BaseException, secrets: tuple[str, ...] = ()) -> str:
    """异常类型名加上截断后的消息，并把所有密钥替换成掩码。"""
    text = str(exc)[:ERROR_TEXT_LIMIT]
    for secret in secrets:
        text = text.replace(secret, SECRET_MASK)
    message = type(exc).__name__
    if text:
        message += f": {text}"
    return message


async def create_pool(*, dsn: str | None = None, min_size: int = POOL_MIN_SIZE, max_size: int = POOL_MAX_SIZE) -> Any:
    """创建 asyncpg 连接池。dsn 默认读取 app.config 中的 DATABASE_URL。

    没有连接串或 asyncpg 未安装时抛出 DbError。连接失败时，异常消息中的连接串和密码都会被掩码。
    异常链被丢弃（from None），因为原始异常的 traceback 可能包含连接串。
    """
    if dsn is None:
        from app.config import get_settings  # 延迟读取：只有真正建池时才读配置

        dsn = get_settings().database_url.get_secret_value()
    if not dsn:
        raise DbError("DATABASE_URL 未设置")
    try:
        import asyncpg  # 延迟导入：见模块说明
    except ImportError:
        raise DbError("asyncpg 未安装") from None
    secrets = _mask_secrets(dsn)
    try:
        return await asyncpg.create_pool(dsn=dsn, min_size=min_size, max_size=max_size)
    except Exception as exc:  # noqa: BLE001 只用于掩码后重新抛出，原异常对象不保留
        raise DbError(f"创建数据库连接池失败：{_safe_message(exc, secrets)}") from None


async def apply_schema(pool: Any) -> None:
    """执行 schema.sql，在一个事务里完成。语句都是 IF NOT EXISTS，可以重复执行。"""
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    try:
        async with pool.acquire() as conn, conn.transaction():
            # 不传参数时 asyncpg 用简单查询协议，可以一次执行多条语句。
            await conn.execute(sql)
    except Exception as exc:  # noqa: BLE001 只用于掩码后重新抛出，原异常对象不保留
        raise DbError(f"建表失败：{_safe_message(exc)}") from None
