"""PostgreSQL 持久化层：SQL 参数、save 与历史记录、软删除、错误信息不含密码。

没有运行中的 PostgreSQL，因此用 FakeDb 代替连接池和连接。测试不读取 DATABASE_URL。
真实数据库测试在 tests/live/test_db_live.py 中，由 RUN_LIVE_TESTS 控制。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import sys
import types
from datetime import UTC, datetime
from typing import Any

import pytest

from app.db.jobs import PgJobRepository
from app.db.pool import SCHEMA_PATH, DbError, apply_schema, create_pool
from app.db.sessions import SessionRepository
from app.services.jobs import JobRepository

SECRET_PASSWORD = "s3cr3t-P@ss"
DSN = f"postgresql://aicad:{SECRET_PASSWORD}@db.internal.example:5432/harness"


def run(coro):
    return asyncio.run(coro)


class _Transaction:
    def __init__(self, db: FakeDb) -> None:
        self._db = db

    async def __aenter__(self) -> None:
        self._db.log.append(("transaction", "BEGIN", ()))

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self._db.log.append(("transaction", "ROLLBACK" if exc_type else "COMMIT", ()))
        return False


class _Acquire:
    def __init__(self, db: FakeDb) -> None:
        self._db = db

    async def __aenter__(self) -> FakeDb:
        return self._db

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class FakeDb:
    """同时代替连接池和连接：acquire() 返回自身，transaction() 记录 BEGIN、COMMIT 或 ROLLBACK。

    log 按顺序记录每次调用：(方法名, SQL 文本, 参数元组)。
    rows、row、value 是调用方预设的返回值。
    """

    def __init__(self) -> None:
        self.log: list[tuple[str, str, tuple[Any, ...]]] = []
        self.rows: list[Any] = []
        self.row: Any = None
        self.value: Any = None

    async def execute(self, query: str, *args: Any) -> str:
        self.log.append(("execute", query, args))
        return "OK"

    async def fetch(self, query: str, *args: Any) -> list[Any]:
        self.log.append(("fetch", query, args))
        return self.rows

    async def fetchrow(self, query: str, *args: Any) -> Any:
        self.log.append(("fetchrow", query, args))
        return self.row

    async def fetchval(self, query: str, *args: Any) -> Any:
        self.log.append(("fetchval", query, args))
        return self.value

    def acquire(self) -> _Acquire:
        return _Acquire(self)

    def transaction(self) -> _Transaction:
        return _Transaction(self)

    def sql(self) -> list[str]:
        return [query for _, query, _ in self.log]


def job_record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "job_id": "job-0123456789ab",
        "session_id": "sess-1",
        "state": "CREATED",
        "request": "做一个法兰，内径 20 毫米",
        "updated_at": "2026-12-02T10:40:09.123Z",
        "history": [{"at": "2026-12-02T10:40:09.123Z", "state": "CREATED"}],
    }
    record.update(overrides)
    return record


# ---------------------------------------------------------------- 结构与协议


def test_schema_包含全部表且可重复执行():
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    for table in ("sessions", "messages", "jobs", "job_history", "attachments", "artifacts", "async_tasks", "chat_states"):
        assert f"CREATE TABLE IF NOT EXISTS {table} (" in sql
    assert "DROP " not in sql.upper()
    assert "DELETE " not in sql.upper()


def test_schema_在查询用到的列上有索引():
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    assert "ON sessions (created_at DESC)" in sql
    assert "WHERE deleted_at IS NULL" in sql
    assert "ON messages (session_id, id)" in sql
    assert "ON jobs (session_id)" in sql
    assert "ON job_history (job_id, id)" in sql
    assert "ON async_tasks (session_id, kind, status)" in sql


def test_PgJobRepository_方法签名与协议一致():
    for name in ("get", "save", "append_history", "list"):
        protocol_params = list(inspect.signature(getattr(JobRepository, name)).parameters)
        impl_params = list(inspect.signature(getattr(PgJobRepository, name)).parameters)
        assert protocol_params == impl_params, name
        assert inspect.iscoroutinefunction(getattr(PgJobRepository, name)), name


# ---------------------------------------------------------------- 任务：保存与读取


def test_save_是_upsert_并按位置传参():
    db = FakeDb()
    repo = PgJobRepository(db)
    run(repo.save(job_record()))

    (kind, query, args), = db.log
    assert kind == "execute"
    assert "ON CONFLICT (job_id) DO UPDATE" in query
    assert args[0] == "job-0123456789ab"
    assert args[1] == "sess-1"
    assert args[2] == "CREATED"
    assert args[4] == datetime(2026, 12, 2, 10, 40, 9, 123000, tzinfo=UTC)


def test_save_整条记录写入_data_且中文不转义():
    db = FakeDb()
    run(PgJobRepository(db).save(job_record()))
    data = json.loads(db.log[0][2][3])
    assert data["request"] == "做一个法兰，内径 20 毫米"
    assert "做一个法兰" in db.log[0][2][3]


def test_save_无_session_id_时传_None():
    db = FakeDb()
    run(PgJobRepository(db).save(job_record(session_id=None)))
    assert db.log[0][2][1] is None


def test_任务_get_不存在时返回_None():
    db = FakeDb()
    assert run(PgJobRepository(db).get("job-0123456789ab")) is None
    assert db.log[0][2] == ("job-0123456789ab",)


def test_get_解码字符串形式的_jsonb():
    db = FakeDb()
    db.row = {"data": json.dumps(job_record())}
    job = run(PgJobRepository(db).get("job-0123456789ab"))
    assert job is not None
    assert job["state"] == "CREATED"
    assert job["request"] == "做一个法兰，内径 20 毫米"


def test_get_接受已解码的_dict():
    db = FakeDb()
    db.row = {"data": job_record()}
    assert run(PgJobRepository(db).get("job-0123456789ab"))["session_id"] == "sess-1"


def test_list_按_updated_at_倒序查询():
    db = FakeDb()
    db.rows = [{"data": json.dumps(job_record())}, {"data": job_record(job_id="job-aaaaaaaaaaaa")}]
    jobs = run(PgJobRepository(db).list())
    assert "ORDER BY updated_at DESC" in db.log[0][1]
    assert [job["job_id"] for job in jobs] == ["job-0123456789ab", "job-aaaaaaaaaaaa"]


# ---------------------------------------------------------------- 任务：历史记录


def test_append_history_写入_job_history_且_from_state_由数据库推导():
    db = FakeDb()
    entry = {"at": "2026-12-02T10:41:00.000Z", "state": "ANALYZING", "note": "开始分析"}
    run(PgJobRepository(db).append_history("job-0123456789ab", entry))

    (_kind, query, args), = db.log
    assert "INSERT INTO job_history" in query
    # 上一次转换的 to_state 在同一条语句里取得，不需要先读。
    assert "ORDER BY h.id DESC LIMIT 1" in query
    assert args == (
        "job-0123456789ab",
        "ANALYZING",
        datetime(2026, 12, 2, 10, 41, 0, tzinfo=UTC),
        "开始分析",
    )


def test_append_history_无_note_时传_None():
    db = FakeDb()
    run(PgJobRepository(db).append_history("job-0123456789ab", {"at": "2026-12-02T10:41:00Z", "state": "ANALYZING"}))
    assert db.log[0][2][3] is None


def test_append_history_不在应用层先读取上一状态():
    db = FakeDb()
    run(PgJobRepository(db).append_history("job-0123456789ab", {"at": "2026-12-02T10:41:00Z", "state": "ANALYZING"}))
    assert [kind for kind, _, _ in db.log] == ["execute"]


# ---------------------------------------------------------------- 读改写的行锁


def test_locked_在事务里对任务行加_FOR_UPDATE_锁():
    db = FakeDb()
    repo = PgJobRepository(db)

    async def scenario() -> None:
        async with repo.locked("job-0123456789ab") as locked_repo:
            await locked_repo.save(job_record())

    run(scenario())
    kinds = [(kind, query) for kind, query, _ in db.log]
    assert kinds[0] == ("transaction", "BEGIN")
    assert kinds[1][0] == "execute" and "FOR UPDATE" in kinds[1][1]
    assert kinds[2][0] == "execute" and "ON CONFLICT" in kinds[2][1]
    assert kinds[-1] == ("transaction", "COMMIT")
    assert db.log[1][2] == ("job-0123456789ab",)


def test_locked_块内异常会回滚():
    db = FakeDb()
    repo = PgJobRepository(db)

    async def scenario() -> None:
        async with repo.locked("job-0123456789ab") as locked_repo:
            await locked_repo.save(job_record())
            raise RuntimeError("模型输出不合法")

    with pytest.raises(RuntimeError):
        run(scenario())
    assert db.log[-1] == ("transaction", "ROLLBACK", ())


def test_locked_产出的仓库使用同一连接():
    db = FakeDb()
    repo = PgJobRepository(db)

    async def scenario() -> PgJobRepository:
        async with repo.locked("job-0123456789ab") as locked_repo:
            return locked_repo

    locked_repo = run(scenario())
    assert locked_repo is not repo
    assert locked_repo._db is db


# ---------------------------------------------------------------- 会话


def test_create_session_使用参数化查询():
    db = FakeDb()
    db.row = {"id": "sess-x", "title": "t", "sandbox_id": None, "sandbox_tool": "ai-cad", "sandbox_state": None,
              "created_at": datetime.now(UTC), "deleted_at": None}
    session = run(SessionRepository(db, "own-a").create(title="法兰", sandbox_tool="ai-cad"))
    query, args = db.log[0][1], db.log[0][2]
    assert "INSERT INTO sessions" in query
    assert args[0].startswith("sess-") and len(args[0]) == len("sess-") + 16
    assert args[1:] == ("own-a", "法兰", "ai-cad")
    assert session["sandbox_tool"] == "ai-cad"


def test_用户输入只出现在参数里_不拼进_SQL():
    evil = "x'); DROP TABLE sessions; --"
    db = FakeDb()
    repo = SessionRepository(db, "own-a")
    db.row = message_row(content=evil)
    run(repo.create(title=evil))
    run(repo.append_message("sess-1", role="user", content=evil))
    run(repo.get(evil))
    run(repo.update_sandbox(evil, sandbox_id=evil, sandbox_state=evil))
    run(repo.list_messages(evil))
    for _, query, args in db.log:
        assert evil not in query
        assert "DROP" not in query
    assert any(evil in args for _, _, args in db.log)


def test_get_返回已软删除的会话():
    db = FakeDb()
    db.row = {"id": "sess-1", "title": "", "sandbox_id": None, "sandbox_tool": None, "sandbox_state": None,
              "created_at": datetime.now(UTC), "deleted_at": datetime.now(UTC)}
    session = run(SessionRepository(db, "own-a").get("sess-1"))
    assert session is not None
    assert session["deleted_at"] is not None


def test_会话_get_不存在时返回_None():
    db = FakeDb()
    assert run(SessionRepository(db, "own-a").get("sess-missing")) is None


def test_get_只按当前_owner_查询():
    db = FakeDb()
    run(SessionRepository(db, "own-a").get("sess-1"))
    query, args = db.log[0][1], db.log[0][2]
    assert "owner_id = $2" in query
    assert args == ("sess-1", "own-a")


def test_list_sessions_只查未删除的会话():
    db = FakeDb()
    run(SessionRepository(db, "own-a").list_sessions())
    query = db.log[0][1]
    assert "WHERE deleted_at IS NULL" in query
    assert "owner_id = $1" in query
    assert "ORDER BY created_at DESC" in query
    assert db.log[0][2] == ("own-a",)


def test_mark_deleted_是软删除_不执行_DELETE():
    db = FakeDb()
    db.value = "sess-1"
    assert run(SessionRepository(db, "own-a").mark_deleted("sess-1")) is True
    (kind, query, args), = db.log
    assert kind == "fetchval"
    assert query.lstrip().startswith("UPDATE sessions SET deleted_at")
    assert re.search(r"\bDELETE\b", query.upper()) is None
    assert "owner_id = $2" in query
    assert args == ("sess-1", "own-a")


def test_mark_deleted_重复删除保留第一次的时间():
    db = FakeDb()
    run(SessionRepository(db, "own-a").mark_deleted("sess-1"))
    assert "COALESCE(deleted_at, now())" in db.log[0][1]


def test_mark_deleted_会话不存在时返回_False():
    db = FakeDb()
    db.value = None
    assert run(SessionRepository(db, "own-a").mark_deleted("sess-missing")) is False


def test_update_sandbox_设置_id_和状态():
    db = FakeDb()
    db.row = {"id": "sess-1", "title": "", "sandbox_id": "sbx-1", "sandbox_tool": "ai-cad",
              "sandbox_state": "running", "created_at": datetime.now(UTC), "deleted_at": None}
    session = run(SessionRepository(db, "own-a").update_sandbox("sess-1", sandbox_id="sbx-1", sandbox_state="running"))
    assert db.log[0][2] == ("sess-1", "sbx-1", "running")
    assert session is not None and session["sandbox_id"] == "sbx-1"


def test_update_sandbox_会话不存在时返回_None():
    db = FakeDb()
    assert run(SessionRepository(db, "own-a").update_sandbox("sess-x", sandbox_id=None, sandbox_state=None)) is None


def message_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": 1,
        "session_id": "sess-1",
        "role": "user",
        "content": "",
        "tool_calls": None,
        "created_at": datetime.now(UTC),
    }
    row.update(overrides)
    return row


def test_append_message_tool_calls_编码为_jsonb():
    db = FakeDb()
    db.row = message_row(role="assistant", content="好的")
    calls = [{"name": "cad_create_plan", "args": {"面": "圆形"}}]
    run(SessionRepository(db, "own-a").append_message("sess-1", role="assistant", content="好的", tool_calls=calls))
    args = db.log[0][2]
    assert args[:3] == ("sess-1", "assistant", "好的")
    assert json.loads(args[3]) == calls
    assert "圆形" in args[3]


def test_append_message_无_tool_calls_时为_NULL():
    db = FakeDb()
    db.row = message_row(content="你好")
    run(SessionRepository(db, "own-a").append_message("sess-1", role="user", content="你好"))
    assert db.log[0][2][3] is None


def test_append_message_角色由数据库约束检查():
    # 角色只能是 system、user、assistant、tool（schema.sql 的 CHECK）。这里确认插入语句不改写角色。
    db = FakeDb()
    db.row = message_row(role="tool", content="ok")
    run(SessionRepository(db, "own-a").append_message("sess-1", role="tool", content="ok"))
    assert db.log[0][2][1] == "tool"
    assert "CHECK (role IN ('system', 'user', 'assistant', 'tool'))" in SCHEMA_PATH.read_text(encoding="utf-8")


def test_list_messages_按写入顺序查询():
    db = FakeDb()
    db.rows = [
        {"id": 1, "session_id": "sess-1", "role": "user", "content": "a", "tool_calls": None, "created_at": None},
        {"id": 2, "session_id": "sess-1", "role": "assistant", "content": "b",
         "tool_calls": json.dumps([{"name": "t"}]), "created_at": None},
    ]
    messages = run(SessionRepository(db, "own-a").list_messages("sess-1"))
    assert "ORDER BY id" in db.log[0][1]
    assert db.log[0][2] == ("sess-1",)
    assert [m["content"] for m in messages] == ["a", "b"]
    assert messages[1]["tool_calls"] == [{"name": "t"}]


# ---------------------------------------------------------------- 建表


def test_apply_schema_在一个事务里执行_schema_sql():
    db = FakeDb()
    run(apply_schema(db))
    kinds = [kind for kind, _, _ in db.log]
    assert kinds == ["transaction", "execute", "transaction"]
    assert db.log[0][1] == "BEGIN"
    assert db.log[-1][1] == "COMMIT"
    assert db.log[1][1] == SCHEMA_PATH.read_text(encoding="utf-8")


def test_apply_schema_失败时只保留异常类型和截断的消息():
    # apply_schema 不知道连接串，它只读取 schema.sql。这里确认错误消息被截断，并且没有异常链。
    class BrokenDb(FakeDb):
        async def execute(self, query: str, *args: Any) -> str:
            raise RuntimeError("syntax error at line 3 " + "x" * 500)

    with pytest.raises(DbError) as info:
        run(apply_schema(BrokenDb()))
    text = str(info.value)
    assert text.startswith("建表失败：RuntimeError: syntax error at line 3")
    assert len(text) < 300
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True



# ---------------------------------------------------------------- 连接池与错误信息


@pytest.fixture
def fake_asyncpg(monkeypatch):
    """替换 asyncpg 模块，不建立真实连接。create_pool 的参数记录在 module.calls 里。"""
    module = types.ModuleType("asyncpg")
    module.calls = []

    async def create_pool(**kwargs: Any) -> object:
        module.calls.append(kwargs)
        raise OSError(f"could not connect to {kwargs['dsn']}")

    module.create_pool = create_pool
    monkeypatch.setitem(sys.modules, "asyncpg", module)
    return module


def test_create_pool_错误信息不含密码和连接串(fake_asyncpg):
    with pytest.raises(DbError) as info:
        run(create_pool(dsn=DSN))
    text = str(info.value)
    assert SECRET_PASSWORD not in text
    assert DSN not in text
    assert "***" in text
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True


def test_create_pool_掩码_URL_编码后的密码(monkeypatch):
    encoded = "p%40ss%2Fword"
    dsn = f"postgresql://u:{encoded}@host/db"

    module = types.ModuleType("asyncpg")

    async def fake_create_pool(**kwargs: Any) -> object:
        raise OSError(f"auth failed for {encoded} and {'p@ss/word'}")

    module.create_pool = fake_create_pool
    monkeypatch.setitem(sys.modules, "asyncpg", module)
    with pytest.raises(DbError) as info:
        run(create_pool(dsn=dsn))
    assert encoded not in str(info.value)
    assert "p@ss/word" not in str(info.value)


def test_create_pool_传入连接参数(fake_asyncpg):
    with pytest.raises(DbError):
        run(create_pool(dsn=DSN, min_size=2, max_size=4))
    assert fake_asyncpg.calls == [{"dsn": DSN, "min_size": 2, "max_size": 4}]


def test_create_pool_没有连接串时报错_不读取环境变量(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://should-not-be-read")
    with pytest.raises(DbError) as info:
        run(create_pool(dsn=""))
    assert "should-not-be-read" not in str(info.value)


def test_create_pool_asyncpg_未安装时报错(monkeypatch):
    monkeypatch.setitem(sys.modules, "asyncpg", None)  # 导入 None 会抛出 ImportError
    with pytest.raises(DbError, match="asyncpg 未安装"):
        run(create_pool(dsn=DSN))


def test_导入_app_db_不需要_asyncpg(monkeypatch):
    monkeypatch.setitem(sys.modules, "asyncpg", None)
    for name in [m for m in sys.modules if m == "app.db" or m.startswith("app.db.")]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    import importlib

    module = importlib.import_module("app.db")
    assert module.PgJobRepository is not None
