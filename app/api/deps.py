"""路由共用的依赖、常量和中文提示文案。

连接池和对象存储由 app/main.py 的生命周期函数放到 ``request.app.state`` 上。启动时没有建立成功的依赖
保存为 None，并在 ``pool_error`` / ``storage_error`` 里记下可以展示给用户的说明。依赖函数读取这些值，
缺失时返回 503。文案只写环境变量的名字，不写值。

测试可以直接设置 ``app.state.pool`` 和 ``app.state.storage``，也可以用 ``app.dependency_overrides``
替换 ``get_sessions``。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Path, Request

from app.config import Settings, get_settings
from app.db.sessions import SessionRepository

# 会话 ID 与 app/db/sessions.py 的 new_session_id() 格式一致。pydantic 使用 Rust 正则，$ 只匹配串尾。
SESSION_ID_PATTERN = r"^sess-[0-9a-f]{16}$"
# 附件 ID 形如 sha256:<64 位小写十六进制>，与 app/storage/attachments.py 一致。
ATTACHMENT_ID_PATTERN = r"^sha256:[0-9a-f]{64}$"
ATTACHMENT_ID_PREFIX = "sha256:"
# 一次分析最多的图片数，与 lib/images.js 的 MAX_IMAGES 一致。
MAX_IMAGES = 6

SessionId = Annotated[
    str,
    Path(pattern=SESSION_ID_PATTERN, description="会话 ID，形如 sess-<16 位十六进制>"),
]

DB_NOT_CONFIGURED_MESSAGE = "数据库未配置，请设置环境变量 DATABASE_URL 后重启服务"
DB_CONNECT_FAILED_MESSAGE = "数据库连接失败，请检查 DATABASE_URL 指向的数据库是否可达，然后重启服务"
DB_SCHEMA_FAILED_MESSAGE = "数据库建表失败，请检查数据库账号的权限，然后重启服务"
DB_UNAVAILABLE_MESSAGE = "数据库暂时不可用，请稍后重试"
STORAGE_NOT_CONFIGURED_MESSAGE = (
    "对象存储未配置，请设置环境变量 COS_BUCKET、COS_REGION、COS_SECRET_ID 和 COS_SECRET_KEY 后重启服务"
)
STORAGE_REQUEST_FAILED_MESSAGE = "对象存储请求失败，请稍后重试"
SESSION_NOT_FOUND_MESSAGE = "会话不存在"


def resolve_settings(app: FastAPI) -> Settings:
    """返回应用使用的设置。create_app 传入了 settings 时用它，否则读取进程环境（只读一次）。"""
    settings = app.state.settings
    return settings if settings is not None else get_settings()


def get_app_settings(request: Request) -> Settings:
    """路由用的设置依赖。"""
    return resolve_settings(request.app)


def require_pool(request: Request) -> Any:
    """返回 asyncpg 连接池。启动时没有建立成功，返回 503 并附上启动时记下的说明。"""
    pool = request.app.state.pool
    if pool is None:
        raise HTTPException(status_code=503, detail=request.app.state.pool_error)
    return pool


def require_storage(request: Request) -> Any:
    """返回对象存储句柄。没有配置或初始化失败，返回 503。"""
    storage = request.app.state.storage
    if storage is None:
        raise HTTPException(status_code=503, detail=request.app.state.storage_error)
    return storage


def get_sessions(pool: Annotated[Any, Depends(require_pool)]) -> SessionRepository:
    """会话仓库，建立在连接池上。测试可以用 dependency_overrides 替换。"""
    return SessionRepository(pool)


# 路由参数用的依赖别名。写成 Annotated 而不是默认值，符合 FastAPI 的写法，也避开 B008。
SessionRepo = Annotated[SessionRepository, Depends(get_sessions)]
PoolDep = Annotated[Any, Depends(require_pool)]
StorageDep = Annotated[Any, Depends(require_storage)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]


async def require_active_session(repo: SessionRepository, session_id: str) -> dict[str, Any]:
    """返回未删除的会话。不存在或已软删除时返回 404。"""
    session = await repo.get(session_id)
    if session is None or session.get("deleted_at") is not None:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND_MESSAGE)
    return session
