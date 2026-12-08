"""多人使用时的会话隔离：会话按 owner cookie 区分，别人看不到也操作不了。

全部用假对象，不访问数据库、节点或模型。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.deps import OWNER_COOKIE
from app.main import create_app
from tests.unit.test_api import FakeDb, FakeStorage, make_settings


def make_app(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, FakeDb]:
    from app import main as app_main

    db = FakeDb()

    async def fake_pool_factory(dsn: str) -> FakeDb:
        return db

    async def fake_apply_schema(pool: Any) -> None:
        return None

    monkeypatch.setattr(app_main, "apply_schema", fake_apply_schema)
    settings = make_settings(database=True, llm=True)
    application = create_app(settings, pool_factory=fake_pool_factory, storage_factory=lambda: FakeStorage())
    return application, db


@pytest.fixture
def app_and_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, FakeDb]]:
    application, db = make_app(monkeypatch)
    with TestClient(application):
        yield application, db


def new_client(application: Any) -> TestClient:
    """一个没有 cookie 的新浏览器。TestClient 的 cookie 罐按实例保存，互不影响。"""
    return TestClient(application)


# ---------------------------------------------------------------- 会话隔离


def test_第一次请求下发_owner_cookie(app_and_db) -> None:
    application, _ = app_and_db
    browser = new_client(application)

    response = browser.get("/api/sessions")

    assert response.status_code == 200
    cookie = browser.cookies.get(OWNER_COOKIE)
    assert cookie is not None and cookie.startswith("own-") and len(cookie) == len("own-") + 32
    header = response.headers["set-cookie"].lower()
    assert "httponly" in header and "samesite=lax" in header


def test_已有_cookie_时不重复下发(app_and_db) -> None:
    application, _ = app_and_db
    browser = new_client(application)
    browser.get("/api/sessions")

    second = browser.get("/api/sessions")

    assert "set-cookie" not in second.headers


def test_格式不对的_cookie_被替换(app_and_db) -> None:
    application, _ = app_and_db
    browser = new_client(application)
    browser.cookies.set(OWNER_COOKIE, "not-a-valid-owner", domain="testserver.local")

    response = browser.get("/api/sessions")

    assert response.status_code == 200
    assert browser.cookies.get(OWNER_COOKIE, domain="testserver.local").startswith("own-")


def test_别人看不到我的会话(app_and_db) -> None:
    application, _ = app_and_db
    alice, bob = new_client(application), new_client(application)
    sid = alice.post("/api/sessions", json={"title": "alice 的"}).json()["id"]

    assert [s["id"] for s in alice.get("/api/sessions").json()] == [sid]
    assert bob.get("/api/sessions").json() == []


def test_别人不能读取_删除或操作我的会话(app_and_db) -> None:
    application, db = app_and_db
    alice, bob = new_client(application), new_client(application)
    sid = alice.post("/api/sessions", json={"title": "alice 的"}).json()["id"]
    bob.get("/api/sessions")

    assert bob.get(f"/api/sessions/{sid}").status_code == 404
    assert bob.delete(f"/api/sessions/{sid}").status_code == 404
    assert bob.post(f"/api/sessions/{sid}/messages", json={"text": "你好"}).status_code == 404
    assert bob.get(f"/api/sessions/{sid}/versions").status_code == 404
    assert bob.get(f"/api/sessions/{sid}/versions/1/files/GLB").status_code == 404
    assert db.sessions[sid]["deleted_at"] is None
    assert alice.get(f"/api/sessions/{sid}").status_code == 200


def test_清掉_cookie_后看不到原来的会话(app_and_db) -> None:
    application, _ = app_and_db
    browser = new_client(application)
    sid = browser.post("/api/sessions", json={}).json()["id"]

    browser.cookies.clear()

    assert browser.get("/api/sessions").json() == []
    assert browser.get(f"/api/sessions/{sid}").status_code == 404
