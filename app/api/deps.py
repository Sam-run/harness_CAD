"""路由共用的依赖、常量和中文提示文案。

连接池和对象存储由 app/main.py 的生命周期函数放到 ``request.app.state`` 上。启动时没有建立成功的依赖
保存为 None，并在 ``pool_error`` / ``storage_error`` 里记下可以展示给用户的说明。依赖函数读取这些值，
缺失时返回 503。文案只写环境变量的名字，不写值。

测试可以直接设置 ``app.state.pool`` 和 ``app.state.storage``，也可以用 ``app.dependency_overrides``
替换 ``get_sessions``。

没有登录，使用者靠 cookie ``aicad_owner`` 区分（``get_owner_id``）。会话仓库按它过滤，所以所有
会话路由只能访问自己创建的会话。cookie 只在响应正常返回时写入；路由直接返回 Response 对象或抛出
HTTPException 时不会带上它，而第一次请求（列表或新建会话）都是正常返回。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Path, Request, Response

from app.config import Settings, get_settings
from app.db.sessions import ReadAnySessionRepository, SessionRepository
from app.sandbox.ssh import NodeTarget

# 会话 ID 与 app/db/sessions.py 的 new_session_id() 格式一致。pydantic 使用 Rust 正则，$ 只匹配串尾。
SESSION_ID_PATTERN = r"^sess-[0-9a-f]{16}$"
# 附件 ID 形如 sha256:<64 位小写十六进制>，与 app/storage/attachments.py 一致。
ATTACHMENT_ID_PATTERN = r"^sha256:[0-9a-f]{64}$"
ATTACHMENT_ID_PREFIX = "sha256:"
# 一次分析最多的图片数，与 lib/images.js 的 MAX_IMAGES 一致。
MAX_IMAGES = 6

OWNER_COOKIE = "aicad_owner"
OWNER_ID_PATTERN = re.compile(r"own-[0-9a-f]{32}")
OWNER_COOKIE_MAX_AGE_S = 365 * 24 * 3600

# 历史记录页（/?history）登录后写入的 cookie。值由口令派生（history_token），不是口令本身。
HISTORY_COOKIE = "aicad_history"
HISTORY_COOKIE_MAX_AGE_S = 7 * 24 * 3600
_HISTORY_TOKEN_SALT = b"aicad-history-v1"
# 历史记录查看者只在这些请求方法下绕过 owner 过滤，写操作仍然只能作用于自己的会话。
_READ_METHODS = frozenset({"GET", "HEAD"})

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
NODE_NOT_CONFIGURED_MESSAGE = (
    "FreeCAD 节点未配置，请设置 FREECAD_NODE_HOST、FREECAD_NODE_KEY_PATH、FREECAD_NODE_KNOWN_HOSTS 后重启服务"
)
# 节点上 worker 的数据根，与 deploy/freecad-node/guard.py 的 AICAD_DATA_DIR 默认值一致。
DEFAULT_NODE_DATA_ROOT = "/opt/freecad-node/data/freecad"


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


def get_owner_id(request: Request, response: Response) -> str:
    """当前使用者的 ID。cookie 缺失或格式不对时生成新的，并写入响应。

    ID 是 128 位随机数，只用来区分使用者，不代表身份：清掉 cookie 就看不到原来的会话。
    https 访问时加 Secure。uvicorn 默认信任本机反向代理的 X-Forwarded-Proto，所以 Caddy 后面能识别出 https。
    """
    current = request.cookies.get(OWNER_COOKIE, "")
    if OWNER_ID_PATTERN.fullmatch(current):
        return current
    owner_id = f"own-{secrets.token_hex(16)}"
    response.set_cookie(
        OWNER_COOKIE,
        owner_id,
        max_age=OWNER_COOKIE_MAX_AGE_S,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return owner_id


def history_passcode(settings: Settings) -> str:
    """历史记录页的口令（环境变量 HISTORY_PASSCODE），去掉首尾空白。为空表示这个功能关闭。"""
    return settings.history_passcode.get_secret_value().strip()


def history_token(passcode: str) -> str:
    """登录成功后写进 cookie 的值。由口令派生，cookie 里不出现口令；改口令后旧 cookie 自动失效。"""
    return hmac.new(passcode.encode(), _HISTORY_TOKEN_SALT, hashlib.sha256).hexdigest()


def is_history_viewer(request: Request) -> bool:
    """请求带着有效的历史记录 cookie。口令没有配置时一律为 False。"""
    passcode = history_passcode(resolve_settings(request.app))
    if not passcode:
        return False
    given = request.cookies.get(HISTORY_COOKIE, "")
    return hmac.compare_digest(given.encode(), history_token(passcode).encode())


def get_sessions(
    request: Request,
    pool: Annotated[Any, Depends(require_pool)],
    owner_id: Annotated[str, Depends(get_owner_id)],
) -> SessionRepository:
    """当前使用者的会话仓库，建立在连接池上。测试可以用 dependency_overrides 替换。

    历史记录查看者发出的 GET/HEAD 请求换成 ReadAnySessionRepository：能读任何人的会话，包括已删除的，
    用于只读查看。其他请求方法仍按 owner 过滤，所以查看者不能给别人的会话发消息、删除或切换版本。
    """
    if request.method in _READ_METHODS and is_history_viewer(request):
        return ReadAnySessionRepository(pool, owner_id)
    return SessionRepository(pool, owner_id)

# 路由参数用的依赖别名。写成 Annotated 而不是默认值，符合 FastAPI 的写法，也避开 B008。
SessionRepo = Annotated[SessionRepository, Depends(get_sessions)]
PoolDep = Annotated[Any, Depends(require_pool)]
StorageDep = Annotated[Any, Depends(require_storage)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]


def node_target(settings: Settings) -> NodeTarget:
    """FreeCAD 节点的 SSH 目标。三项必填配置缺任何一项返回 503，文案只列变量名。"""
    target = NodeTarget(
        host=settings.freecad_node_host,
        key_path=settings.freecad_node_key_path,
        known_hosts=settings.freecad_node_known_hosts,
        user=settings.freecad_node_user,
    )
    if target.missing():
        raise HTTPException(status_code=503, detail=NODE_NOT_CONFIGURED_MESSAGE)
    return target


def node_data_root() -> str:
    """节点上的数据根目录。环境变量 AICAD_NODE_DATA_DIR 优先，没有则用默认值。"""
    return os.environ.get("AICAD_NODE_DATA_DIR") or DEFAULT_NODE_DATA_ROOT


async def require_active_session(repo: SessionRepository, session_id: str) -> dict[str, Any]:
    """返回未删除的会话。不存在或已软删除时返回 404。

    仓库的 include_deleted 为 True 时（历史记录只读查看），已删除的会话也返回。
    """
    session = await repo.get(session_id)
    deleted_hidden = session is not None and session.get("deleted_at") is not None and not getattr(repo, "include_deleted", False)
    if session is None or deleted_hidden:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND_MESSAGE)
    return session
