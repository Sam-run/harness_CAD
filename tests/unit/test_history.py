"""历史记录页（app/api/history.py）：口令登录、限流、所有使用者的会话列表、只读查看别人和已删除的会话。

复用 test_agent_chat_api 的假对象（内存数据库、内存 COS、假模型、假节点），只补上历史记录用到的查询。
列表 SQL 本身（LATERAL 取第一条用户消息）在真实 PostgreSQL 上另行验证，这里只测接口和权限。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.deps import HISTORY_COOKIE, history_token
from app.api.history import FailureLimiter
from app.config import Settings
from app.db.history import QUESTION_MAX_CHARS, HistoryRepository
from app.db.sessions import ReadAnySessionRepository, ReadOnlySessionError
from tests.unit import test_agent_chat_api as chat
from tests.unit.test_agent_chat_api import NOW, PNG, scripted_model

PASSCODE = "0047"


class HistoryDb(chat.FakeDb):
    """在对话测试的内存库上补齐：不按 owner 读会话、真实的软删除、历史列表和计数。"""

    async def fetchval(self, query, *args):
        if "UPDATE sessions SET deleted_at" in query:
            row = self.sessions.get(args[0])
            if row is None or row["owner_id"] != args[1]:
                return None
            row["deleted_at"] = row["deleted_at"] or NOW
            return row["id"]
        return await super().fetchval(query, *args)

    async def fetchrow(self, query, *args):
        if query.rstrip().endswith("FROM sessions WHERE id = $1"):
            row = self.sessions.get(args[0])
            return self._pub(row) if row else None
        if "count(*)" in query:
            rows = list(self.sessions.values())
            deleted = sum(1 for r in rows if r["deleted_at"] is not None)
            return {"all_count": len(rows), "active_count": len(rows) - deleted, "deleted_count": deleted}
        return await super().fetchrow(query, *args)

    async def fetch(self, query, *args):
        if "LEFT JOIN LATERAL" in query:
            status, limit, offset, max_chars = args
            rows = [r for r in self.sessions.values() if status == "all" or (status == "active") == (r["deleted_at"] is None)]
            rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
            out = []
            for r in rows[offset : offset + limit]:
                first = next((m for m in self.messages if m["session_id"] == r["id"] and m["role"] == "user"), None)
                attachments = first["attachment_ids"] if first else None
                out.append({
                    **self._pub(r),
                    "question": first["content"][:max_chars] if first else None,
                    # asyncpg 默认把 jsonb 返回为字符串
                    "question_attachments": json.dumps(attachments) if attachments else None,
                })
            return out
        return await super().fetch(query, *args)


def make_harness(monkeypatch: pytest.MonkeyPatch, passcode: str = PASSCODE) -> chat.Harness:
    harness = chat.Harness(monkeypatch)
    harness.db = HistoryDb()
    harness.app.state.settings = harness.app.state.settings.model_copy(update={"history_passcode": SecretStr(passcode)})
    return harness


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Iterator[chat.Harness]:
    harness = make_harness(monkeypatch)
    with harness.client:
        yield harness


def browser(h: chat.Harness) -> TestClient:
    """另一个浏览器：cookie 罐独立，所以是另一个使用者。"""
    return TestClient(h.app)


def login(client: TestClient, passcode: str = PASSCODE) -> Any:
    return client.post("/api/history/login", json={"passcode": passcode})


def new_session(client: TestClient, title: str = "t") -> str:
    r = client.post("/api/sessions", json={"title": title})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_user_message(h: chat.Harness, sid: str, text: str, attachment_ids: list[str] | None = None) -> None:
    """直接写一条用户消息，不跑一轮对话。"""
    h.db._mid += 1
    h.db.messages.append({
        "id": h.db._mid, "session_id": sid, "role": "user", "content": text,
        "tool_calls": None, "attachment_ids": attachment_ids, "created_at": NOW,
    })


def session_with_version(h: chat.Harness) -> tuple[str, str]:
    """h.client 名下一个带图片、带一个版本（含文件）的会话。返回 (会话 ID, 附件 ID)。"""
    sid = h.session()
    aid = h.upload(sid)
    h.model = scripted_model([("tool", "part('Body', box(20,10,10))"), "建好了"])
    assert chat.send(h, sid, "做一个盒子", [aid]).status_code == 200
    return sid, aid


# ---------------------------------------------------------------- 开关与登录


def test_没有配置口令_页面和接口都是_404(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = make_harness(monkeypatch, passcode="  ")
    with harness.client:
        client = harness.client
        assert client.get("/?history").status_code == 404
        assert login(client).status_code == 404
        assert client.get("/api/history/sessions").status_code == 404
        assert client.get("/").status_code == 200


def test_配置口令后_带_history_参数返回历史记录页(h: chat.Harness) -> None:
    page = h.client.get("/?history")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "/api/history/sessions" in page.text
    assert "/api/history" not in h.client.get("/").text


def test_口令错误_401_不写_cookie(h: chat.Harness) -> None:
    r = login(h.client, "1234")
    assert r.status_code == 401 and r.json() == {"detail": "口令不正确"}
    assert HISTORY_COOKIE not in r.headers.get("set-cookie", "")
    assert h.client.get("/api/history/sessions").status_code == 401


def test_口令正确_写入由口令派生的_cookie(h: chat.Harness) -> None:
    r = login(h.client, " 0047 ")  # 首尾空白不算
    assert r.status_code == 200 and r.json() == {"ok": True}
    header = r.headers["set-cookie"]
    assert header.startswith(f"{HISTORY_COOKIE}={history_token(PASSCODE)};")
    assert history_token(PASSCODE) != PASSCODE
    assert "httponly" in header.lower() and "samesite=strict" in header.lower() and "max-age=604800" in header.lower()
    assert h.client.get("/api/history/sessions").status_code == 200


def test_伪造的_cookie_不能用(h: chat.Harness) -> None:
    sid = h.session()
    viewer = browser(h)
    viewer.cookies.set(HISTORY_COOKIE, PASSCODE, domain="testserver.local")
    assert viewer.get("/api/history/sessions").status_code == 401
    assert viewer.get(f"/api/sessions/{sid}").status_code == 404


def test_改口令后旧_cookie_失效(h: chat.Harness) -> None:
    viewer = browser(h)
    assert login(viewer).status_code == 200
    assert viewer.get("/api/history/sessions").status_code == 200
    h.app.state.settings = h.app.state.settings.model_copy(update={"history_passcode": SecretStr("9999")})
    assert viewer.get("/api/history/sessions").status_code == 401


def test_口令从环境变量读取_并且打印设置时被遮住(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HISTORY_PASSCODE", "0047")
    settings = Settings()
    assert settings.history_passcode.get_secret_value() == "0047"
    assert "0047" not in repr(settings) and "0047" not in settings.model_dump_json()


# ---------------------------------------------------------------- 限流


def test_连续输错口令后_429_正确口令也要等(h: chat.Harness) -> None:
    for _ in range(5):
        assert login(h.client, "0000").status_code == 401
    r = login(h.client)
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) > 0 and "分钟后再试" in r.json()["detail"]
    assert HISTORY_COOKIE not in r.headers.get("set-cookie", "")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_限流_单个来源的窗口过去后可以再试_不影响别的来源() -> None:
    clock = Clock()
    limiter = FailureLimiter(per_ip=3, ip_window_s=60, total=100, total_window_s=3600, clock=clock)
    for _ in range(3):
        assert limiter.retry_after("a") == 0
        limiter.record("a")
        clock.now += 1
    assert limiter.retry_after("a") == 57  # 最早一次在 1000，现在 1003
    assert limiter.retry_after("b") == 0
    clock.now = 1060
    assert limiter.retry_after("a") == 0


def test_限流_全站失败数到上限后所有来源都要等() -> None:
    clock = Clock()
    limiter = FailureLimiter(per_ip=100, ip_window_s=60, total=4, total_window_s=3600, clock=clock)
    for i in range(4):
        limiter.record(f"ip{i}")
    assert limiter.retry_after("new") == 3600
    clock.now += 3600
    assert limiter.retry_after("new") == 0


# ---------------------------------------------------------------- 会话列表


def test_列出所有使用者的会话_区分删除状态(h: chat.Harness) -> None:
    other = browser(h)
    sid_a = h.session()
    add_user_message(h, sid_a, "做一个盒子", ["sha256:" + "a" * 64, "sha256:" + "b" * 64])
    add_user_message(h, sid_a, "加厚一点")
    sid_b = new_session(other)
    add_user_message(h, sid_b, "画个齿轮")
    assert other.delete(f"/api/sessions/{sid_b}").status_code == 204
    sid_c = h.session()

    viewer = browser(h)
    assert viewer.get("/api/history/sessions").status_code == 401
    assert login(viewer).status_code == 200

    body = viewer.get("/api/history/sessions").json()
    assert body["counts"] == {"all": 3, "active": 2, "deleted": 1}
    rows = {r["id"]: r for r in body["sessions"]}
    assert set(rows) == {sid_a, sid_b, sid_c}
    assert (rows[sid_a]["question"], rows[sid_a]["image_count"], rows[sid_a]["deleted"]) == ("做一个盒子", 2, False)
    assert (rows[sid_b]["question"], rows[sid_b]["deleted"]) == ("画个齿轮", True)
    assert rows[sid_b]["deleted_at"] is not None and rows[sid_a]["deleted_at"] is None
    assert (rows[sid_c]["question"], rows[sid_c]["image_count"]) == (None, 0)

    deleted = viewer.get("/api/history/sessions?status=deleted").json()["sessions"]
    assert [r["id"] for r in deleted] == [sid_b]
    active = viewer.get("/api/history/sessions?status=active").json()["sessions"]
    assert {r["id"] for r in active} == {sid_a, sid_c}

    first = viewer.get("/api/history/sessions?limit=2&offset=0").json()
    second = viewer.get("/api/history/sessions?limit=2&offset=2").json()
    assert len(first["sessions"]) == 2 and len(second["sessions"]) == 1
    assert {r["id"] for r in first["sessions"] + second["sessions"]} == {sid_a, sid_b, sid_c}


@pytest.mark.parametrize("query", ["status=gone", "limit=0", "limit=201", "offset=-1"])
def test_列表参数不合法_422(h: chat.Harness, query: str) -> None:
    assert login(h.client).status_code == 200
    assert h.client.get(f"/api/history/sessions?{query}").status_code == 422


# ---------------------------------------------------------------- 只读查看


def test_查看者能只读查看别人的会话_包括已删除的(h: chat.Harness) -> None:
    owner = h.client
    sid, aid = session_with_version(h)
    viewer = browser(h)
    # 没登录时别人的会话按不存在处理
    assert viewer.get(f"/api/sessions/{sid}").status_code == 404
    assert login(viewer).status_code == 200

    detail = viewer.get(f"/api/sessions/{sid}").json()
    assert detail["id"] == sid and detail["deleted_at"] is None
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert detail["current_version"] == 1
    assert viewer.get(f"/api/sessions/{sid}/process").json()["turns"]
    assert viewer.get(f"/api/sessions/{sid}/versions").json()["current"] == 1
    assert "code" in viewer.get(f"/api/sessions/{sid}/versions/1").json()
    assert viewer.get(f"/api/sessions/{sid}/versions/1/files/STEP").content == b"STEPDATA"
    assert viewer.get(f"/api/sessions/{sid}/attachments/{aid}").content == PNG

    # 主人删掉之后：主人自己看不到了，查看者仍能看，并且能看出已删除
    assert owner.delete(f"/api/sessions/{sid}").status_code == 204
    assert owner.get(f"/api/sessions/{sid}").status_code == 404
    deleted = viewer.get(f"/api/sessions/{sid}").json()
    assert deleted["deleted_at"] is not None and len(deleted["messages"]) == 2
    assert viewer.get(f"/api/sessions/{sid}/versions/1/files/GLB").content == b"GLBDATA"
    assert viewer.get(f"/api/sessions/{sid}/attachments/{aid}").content == PNG


def test_查看者不能改别人的会话(h: chat.Harness) -> None:
    sid, _ = session_with_version(h)
    messages_before = len(h.db.messages)
    viewer = browser(h)
    assert login(viewer).status_code == 200

    assert viewer.post(f"/api/sessions/{sid}/messages", json={"text": "改一下", "attachment_ids": []}).status_code == 404
    assert viewer.delete(f"/api/sessions/{sid}").status_code == 404
    assert viewer.post(f"/api/sessions/{sid}/versions/1/restore").status_code == 404
    assert viewer.post(f"/api/sessions/{sid}/turns/turn-{'0' * 16}/cancel").status_code == 404
    upload = viewer.post(f"/api/sessions/{sid}/attachments", content=PNG, headers={"Content-Type": "image/png"})
    assert upload.status_code == 404
    assert h.db.sessions[sid]["deleted_at"] is None and len(h.db.messages) == messages_before


def test_查看者自己的会话照常读写(h: chat.Harness) -> None:
    viewer = browser(h)
    assert login(viewer).status_code == 200
    own = new_session(viewer, "我的")
    assert [s["id"] for s in viewer.get("/api/sessions").json()] == [own]  # 顶部下拉仍然只有自己的
    assert viewer.delete(f"/api/sessions/{own}").status_code == 204
    assert viewer.get("/api/sessions").json() == []


def test_只读仓库拒绝写操作() -> None:
    repo = ReadAnySessionRepository(object(), "own-" + "0" * 32)
    calls = [
        repo.create(title="x"),
        repo.mark_deleted("s"),
        repo.update_sandbox("s", sandbox_id=None, sandbox_state=None),
        repo.append_message("s", role="user", content="x"),
    ]
    for call in calls:
        with pytest.raises(ReadOnlySessionError):
            asyncio.run(call)


# ---------------------------------------------------------------- 仓库


class RecordingDb:
    def __init__(self, rows: list[dict[str, Any]], counts: dict[str, int]) -> None:
        self.rows = rows
        self.counts = counts
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((query, args))
        return self.rows

    async def fetchrow(self, query: str, *args: Any) -> dict[str, int]:
        self.calls.append((query, args))
        return self.counts


def test_历史仓库整理附件数和删除状态() -> None:
    base = {"title": "t", "created_at": NOW}
    rows = [
        {**base, "id": "sess-1", "deleted_at": None, "question": "做个盒子", "question_attachments": '["sha256:a", "sha256:b"]'},
        {**base, "id": "sess-2", "deleted_at": NOW, "question": None, "question_attachments": None},
        {**base, "id": "sess-3", "deleted_at": None, "question": "", "question_attachments": ["sha256:c"]},
    ]
    db = RecordingDb(rows, {"all_count": 3, "active_count": 2, "deleted_count": 1})
    repo = HistoryRepository(db)

    out = asyncio.run(repo.list(status="deleted", limit=10, offset=20))
    assert db.calls[0][1] == ("deleted", 10, 20, QUESTION_MAX_CHARS)
    assert [(r["id"], r["image_count"], r["deleted"]) for r in out] == [("sess-1", 2, False), ("sess-2", 0, True), ("sess-3", 1, False)]
    assert "question_attachments" not in out[0]
    assert asyncio.run(repo.counts()) == {"all": 3, "active": 2, "deleted": 1}
