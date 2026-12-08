"""FastAPI application factory.

Run with: uv run uvicorn app.main:create_app --factory

启动时（lifespan）：
* 配置了 DATABASE_URL 时建立 asyncpg 连接池并执行建表；失败时记录说明，应用仍然启动。
* 初始化 COS 存储；缺配置时记录说明，应用仍然启动。
依赖建立失败时，对应路由返回 503，/healthz 不受影响。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import agent_chat, analysis, attachments, build, chat, files, sessions
from app.api.deps import (
    DB_CONNECT_FAILED_MESSAGE,
    DB_NOT_CONFIGURED_MESSAGE,
    DB_SCHEMA_FAILED_MESSAGE,
    DB_UNAVAILABLE_MESSAGE,
    STORAGE_NOT_CONFIGURED_MESSAGE,
    STORAGE_REQUEST_FAILED_MESSAGE,
    resolve_settings,
)
from app.config import Settings
from app.db.pool import DbError, apply_schema, create_pool
from app.db.tasks import PgTaskRepository
from app.db.turn_events import TurnEventRepository
from app.llm.errors import LLMError
from app.observability import cls as cls_log
from app.services.analysis_jobs import (
    INTERRUPTED_MESSAGE,
    AnalysisTask,
    AnalysisTaskRegistry,
)
from app.services.turns import INTERRUPTED_MESSAGE as TURN_INTERRUPTED_MESSAGE
from app.storage.cos import get_storage
from app.storage.errors import StorageError

logger = logging.getLogger(__name__)

# 单页前端，位于仓库的 web/ 目录。部署包会一起上传。
_INDEX_HTML = Path(__file__).resolve().parent.parent / "web" / "index.html"
_STATIC_DIR = Path(__file__).resolve().parent.parent / "web" / "static"

LLM_FAILED_MESSAGE = "模型调用失败，请稍后重试"

PoolFactory = Callable[[str], Awaitable[Any]]
StorageFactory = Callable[[], Any]


async def _open_database(app: FastAPI, settings: Settings) -> None:
    """建立连接池并建表。任何一步失败都只记录固定文案，不保存异常对象。"""
    dsn = settings.database_url.get_secret_value()
    if not dsn.strip():
        app.state.pool_error = DB_NOT_CONFIGURED_MESSAGE
        return
    try:
        pool = await app.state.pool_factory(dsn)
    except DbError as exc:
        # create_pool 的异常消息已去掉连接串和密码，可以记录。
        logger.error("%s：%s", DB_CONNECT_FAILED_MESSAGE, exc)
        app.state.pool_error = DB_CONNECT_FAILED_MESSAGE
        return
    try:
        await apply_schema(pool)
    except DbError as exc:
        logger.error("%s：%s", DB_SCHEMA_FAILED_MESSAGE, exc)
        await pool.close()
        app.state.pool_error = DB_SCHEMA_FAILED_MESSAGE
        return
    app.state.pool = pool
    app.state.pool_error = None


def _open_storage(app: FastAPI) -> None:
    """初始化 COS 存储。StorageError 的消息只列出变量名，可以直接保存给 503 使用。"""
    try:
        app.state.storage = app.state.storage_factory()
        app.state.storage_error = None
    except StorageError as exc:
        app.state.storage = None
        app.state.storage_error = str(exc) or STORAGE_NOT_CONFIGURED_MESSAGE


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """启动时建立依赖，关闭时释放连接池。

    数据库可用时：把上次进程遗留的 running 任务标为失败，再把全部异步任务恢复进内存注册表，
    之后每次状态变化都同步写回数据库。数据库不可用时，注册表保持纯内存模式。
    配置了 CLS 时启动日志上报；未配置时不做任何事。
    """
    await _open_database(app, resolve_settings(app))
    _open_storage(app)
    if app.state.pool is not None:
        await _restore_tasks(app)
        await _close_interrupted_turns(app)
    reporter = cls_log.configure(resolve_settings(app))
    if reporter is not None:
        cls_log.emit("service_start", version="0.1.0")
    try:
        yield
    finally:
        registry: AnalysisTaskRegistry = app.state.analysis_tasks
        await registry.drain()
        turns = getattr(app.state, "turns", None)
        if turns is not None:
            await turns.drain()
        if reporter is not None:
            reporter.close()
        pool = app.state.pool
        if pool is not None:
            await pool.close()
            app.state.pool = None


async def _restore_tasks(app: FastAPI) -> None:
    """启动恢复。失败只记录，不阻止应用启动；此时注册表仍是纯内存模式。"""
    repo = PgTaskRepository(app.state.pool)
    try:
        interrupted = await repo.mark_interrupted(INTERRUPTED_MESSAGE)
        if interrupted:
            logger.warning("启动时发现 %d 个未完成的异步任务，已标为失败", interrupted)
        records = [AnalysisTask.from_dict(row) for row in await repo.load_all()]
    except Exception:
        logger.exception("恢复异步任务失败，服务以空任务表启动")
        return
    app.state.analysis_tasks.restore(records)
    app.state.analysis_tasks.set_on_change(repo.save_record)


async def _close_interrupted_turns(app: FastAPI) -> None:
    """上次进程退出时还在跑的对话轮次没有终态事件，补一个 error，页面重放时显示"被中断，可以重新发送"。"""
    try:
        count = await TurnEventRepository(app.state.pool).close_unfinished(TURN_INTERRUPTED_MESSAGE)
    except Exception:
        logger.exception("标记中断的对话轮次失败")
        return
    if count:
        logger.warning("启动时发现 %d 个未完成的对话轮次，已标为中断", count)


async def _llm_error_handler(_: Request, exc: LLMError) -> JSONResponse:
    """模型调用失败返回 502。LLMError 的消息只含中文说明，不含密钥或网关地址。"""
    return JSONResponse(status_code=502, content={"detail": str(exc) or LLM_FAILED_MESSAGE})


async def _storage_error_handler(_: Request, exc: StorageError) -> JSONResponse:
    """对象存储失败返回 502。不返回异常消息，避免泄露对象键或签名地址。"""
    return JSONResponse(status_code=502, content={"detail": STORAGE_REQUEST_FAILED_MESSAGE})


async def _db_error_handler(_: Request, exc: Exception) -> JSONResponse:
    """数据库失败返回 503。不返回异常消息、SQL 或参数。"""
    return JSONResponse(status_code=503, content={"detail": DB_UNAVAILABLE_MESSAGE})


def _register_error_handlers(app: FastAPI) -> None:
    """注册错误映射。asyncpg 在执行查询时抛出的异常也按数据库错误处理。"""
    app.add_exception_handler(LLMError, _llm_error_handler)
    app.add_exception_handler(StorageError, _storage_error_handler)
    app.add_exception_handler(DbError, _db_error_handler)
    try:
        import asyncpg
    except ImportError:
        return
    app.add_exception_handler(asyncpg.PostgresError, _db_error_handler)
    app.add_exception_handler(asyncpg.InterfaceError, _db_error_handler)


async def _create_pool(dsn: str) -> Any:
    """默认的连接池工厂。测试可以通过 create_app 的参数替换。"""
    return await create_pool(dsn=dsn)


def create_app(
    settings: Settings | None = None,
    *,
    pool_factory: PoolFactory | None = None,
    storage_factory: StorageFactory | None = None,
) -> FastAPI:
    """构建 FastAPI 应用。

    settings 为 None 时，启动时读取进程环境。pool_factory 和 storage_factory 默认使用真实的
    连接池和 COS 存储；测试传入假对象，此时不会访问数据库或网络。
    """
    app = FastAPI(title="AI CAD", version="0.1.0", lifespan=_lifespan)
    app.state.settings = settings
    app.state.pool_factory = pool_factory or _create_pool
    app.state.storage_factory = storage_factory or get_storage
    # 在生命周期函数运行之前（例如未进入 TestClient 上下文时），路由也能读到这些属性。
    app.state.pool = None
    app.state.pool_error = DB_NOT_CONFIGURED_MESSAGE
    app.state.storage = None
    app.state.storage_error = STORAGE_NOT_CONFIGURED_MESSAGE
    app.state.analysis_tasks = AnalysisTaskRegistry()

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index() -> HTMLResponse:
        """单页前端。只做上传、分析、规划、建模和结果展示，调用本应用已有的 /api 接口。"""
        return HTMLResponse(_INDEX_HTML.read_text(encoding="utf-8"))

    # 3D 查看器的打包文件（web/static/viewer.js，由 web/src/viewer-entry.js 构建）。
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    app.include_router(sessions.router)
    app.include_router(attachments.router)
    app.include_router(analysis.router)
    app.include_router(build.router)
    app.include_router(chat.router)
    app.include_router(files.router)
    app.include_router(agent_chat.router)
    _register_error_handlers(app)
    return app
