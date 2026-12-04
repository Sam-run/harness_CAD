"""多人并发的两条保护：会话按 owner cookie 隔离，建模提交有并发准入。

全部用假对象，不访问数据库、节点或模型。建模的后台工作用一个不会结束的协程替代，
这样任务保持 running，准入计数才能数到它。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.api.build as build_api
from app.api.deps import OWNER_COOKIE
from app.main import create_app
from app.services.analysis_jobs import AnalysisTaskRegistry
from app.services.build_admission import (
    CLIENT_BUSY_MESSAGE,
    NODE_BUSY_MESSAGE,
    SESSION_BUSY_MESSAGE,
    BuildRejected,
    check_build_admission,
)
from tests.unit.test_api import FakeDb, FakeStorage, make_settings

PLAN: dict[str, Any] = {
    "plan_id": "p1",
    "steps": [{"step_id": "s1", "tool": "cad_create_document", "arguments": {"document": "d"}}],
}


def make_app(monkeypatch: pytest.MonkeyPatch, *, max_active: int = 6, max_per_client: int = 3) -> tuple[Any, FakeDb]:
    from app import main as app_main

    db = FakeDb()

    async def fake_pool_factory(dsn: str) -> FakeDb:
        return db

    async def fake_apply_schema(pool: Any) -> None:
        return None

    monkeypatch.setattr(app_main, "apply_schema", fake_apply_schema)
    settings = make_settings(database=True, llm=True)
    settings.build_max_active = max_active
    settings.build_max_per_client = max_per_client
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
    assert bob.post(f"/api/sessions/{sid}/build").status_code == 404
    assert bob.post(f"/api/sessions/{sid}/plan").status_code == 404
    assert bob.post(f"/api/sessions/{sid}/chat", json={"text": "你好"}).status_code == 404
    assert bob.get(f"/api/sessions/{sid}/build/build-0123456789ab/files/GLB").status_code == 404
    assert db.sessions[sid]["deleted_at"] is None
    assert alice.get(f"/api/sessions/{sid}").status_code == 200


def test_清掉_cookie_后看不到原来的会话(app_and_db) -> None:
    application, _ = app_and_db
    browser = new_client(application)
    sid = browser.post("/api/sessions", json={}).json()["id"]

    browser.cookies.clear()

    assert browser.get("/api/sessions").json() == []
    assert browser.get(f"/api/sessions/{sid}").status_code == 404


# ---------------------------------------------------------------- 建模准入（单元）


async def _hang() -> None:
    await asyncio.Event().wait()


def _start_builds(registry: AnalysisTaskRegistry, specs: list[tuple[str, str]]) -> list[Any]:
    """启动若干个不会结束的建模任务。specs 是 (session_id, client)。"""
    records = []
    for session_id, client in specs:
        record = registry.start(session_id, _hang, lambda exc: "failed", kind="build")
        record.client = client
        records.append(record)
    return records


def admit(registry: AnalysisTaskRegistry, *, session_id: str, client: str, max_active: int = 6, max_per_client: int = 3) -> None:
    check_build_admission(registry, session_id=session_id, client=client, max_active=max_active, max_per_client=max_per_client)


def run_with_registry(body) -> None:
    async def main() -> None:
        registry = AnalysisTaskRegistry()
        try:
            await body(registry)
        finally:
            for handle in list(registry._handles):
                handle.cancel()
            await asyncio.gather(*list(registry._handles), return_exceptions=True)

    asyncio.run(main())


def test_没有运行中的建模时放行() -> None:
    async def body(registry: AnalysisTaskRegistry) -> None:
        admit(registry, session_id="s1", client="1.1.1.1")

    run_with_registry(body)


def test_同一会话已有建模在跑时返回_409() -> None:
    async def body(registry: AnalysisTaskRegistry) -> None:
        _start_builds(registry, [("s1", "1.1.1.1")])
        with pytest.raises(BuildRejected) as info:
            admit(registry, session_id="s1", client="2.2.2.2")
        assert info.value.status_code == 409
        assert info.value.detail == SESSION_BUSY_MESSAGE
        assert info.value.retry_after_s is None

    run_with_registry(body)


def test_同一客户端超过上限返回_429_其他客户端不受影响() -> None:
    async def body(registry: AnalysisTaskRegistry) -> None:
        _start_builds(registry, [("s1", "1.1.1.1"), ("s2", "1.1.1.1")])
        with pytest.raises(BuildRejected) as info:
            admit(registry, session_id="s3", client="1.1.1.1", max_per_client=2)
        assert info.value.status_code == 429
        assert info.value.detail == CLIENT_BUSY_MESSAGE
        assert info.value.retry_after_s
        admit(registry, session_id="s3", client="2.2.2.2", max_per_client=2)

    run_with_registry(body)


def test_全局超过上限返回_503() -> None:
    async def body(registry: AnalysisTaskRegistry) -> None:
        _start_builds(registry, [("s1", "1.1.1.1"), ("s2", "2.2.2.2")])
        with pytest.raises(BuildRejected) as info:
            admit(registry, session_id="s3", client="3.3.3.3", max_active=2)
        assert info.value.status_code == 503
        assert info.value.detail == NODE_BUSY_MESSAGE
        assert info.value.retry_after_s

    run_with_registry(body)


def test_任务结束后名额释放() -> None:
    async def body(registry: AnalysisTaskRegistry) -> None:
        async def quick() -> None:
            return None

        record = registry.start("s1", quick, lambda exc: "failed", kind="build")
        record.client = "1.1.1.1"
        await asyncio.gather(*list(registry._handles))
        admit(registry, session_id="s1", client="1.1.1.1", max_active=1, max_per_client=1)

    run_with_registry(body)


def test_失败的建模也释放名额() -> None:
    async def body(registry: AnalysisTaskRegistry) -> None:
        async def boom() -> None:
            raise RuntimeError("节点不可用")

        record = registry.start("s1", boom, lambda exc: "failed", kind="build")
        record.client = "1.1.1.1"
        await asyncio.gather(*list(registry._handles), return_exceptions=True)
        assert record.status == "failed"
        admit(registry, session_id="s1", client="1.1.1.1", max_active=1, max_per_client=1)

    run_with_registry(body)


def test_分析和规划任务不占建模名额() -> None:
    async def body(registry: AnalysisTaskRegistry) -> None:
        registry.start("s1", _hang, lambda exc: "failed", kind="analysis")
        registry.start("s1", _hang, lambda exc: "failed", kind="plan")
        admit(registry, session_id="s1", client="1.1.1.1", max_active=1, max_per_client=1)

    run_with_registry(body)


def test_会话判断先于客户端和全局() -> None:
    """三项同时超限时，返回最具体的那个（同一会话），让页面提示最有用的原因。"""

    async def body(registry: AnalysisTaskRegistry) -> None:
        _start_builds(registry, [("s1", "1.1.1.1")])
        with pytest.raises(BuildRejected) as info:
            admit(registry, session_id="s1", client="1.1.1.1", max_active=1, max_per_client=1)
        assert info.value.status_code == 409

    run_with_registry(body)


# ---------------------------------------------------------------- 建模准入（HTTP）


@pytest.fixture
def build_app(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, TestClient, list[str]]]:
    """节点配置和提交都用假的：提交后任务停在 running，不访问节点。"""
    application, _ = make_app(monkeypatch, max_active=2, max_per_client=2)
    submitted: list[str] = []

    async def fake_submit(client: Any, data_root: str, steps: Any) -> tuple[str, list[dict[str, Any]]]:
        submitted.append(data_root)
        return "batch-00000000", [{"job_id": "fc-000000000001", "tool": "cad_create_document", "index": 0}]

    async def fake_wait(client: Any, data_root: str, jobs: Any, on_queue: Any = None) -> dict[str, Any]:
        await asyncio.Event().wait()
        return {"ok": True, "steps": []}

    monkeypatch.setattr(build_api, "_node_target", lambda settings: object())
    monkeypatch.setattr(build_api, "SshSandboxClient", lambda target: object())
    monkeypatch.setattr(build_api.node_jobs, "submit_steps", fake_submit)
    monkeypatch.setattr(build_api, "_wait_for_jobs", fake_wait)
    with TestClient(application) as test_client:
        yield application, test_client, submitted
        for handle in list(application.state.analysis_tasks._handles):
            handle.cancel()


def _session_with_plan(application: Any, browser: TestClient) -> str:
    sid = browser.post("/api/sessions", json={}).json()["id"]
    application.state.analysis_tasks.add_completed(sid, "plan", PLAN)
    return sid


def test_提交建模后同一会话再提交返回_409_并带说明(build_app) -> None:
    application, browser, _ = build_app
    sid = _session_with_plan(application, browser)

    first = browser.post(f"/api/sessions/{sid}/build")
    second = browser.post(f"/api/sessions/{sid}/build")

    assert first.status_code == 202
    assert second.status_code == 409
    assert second.json() == {"detail": SESSION_BUSY_MESSAGE}
    assert "retry-after" not in second.headers


def test_同一客户端的会话数超过上限返回_429_并带_Retry_After(build_app) -> None:
    application, browser, _ = build_app
    sids = [_session_with_plan(application, browser) for _ in range(3)]

    codes = [browser.post(f"/api/sessions/{sid}/build") for sid in sids]

    assert [r.status_code for r in codes] == [202, 202, 429]
    assert codes[2].json() == {"detail": CLIENT_BUSY_MESSAGE}
    assert codes[2].headers["retry-after"] == "30"


def test_被拒绝的提交不会启动任务(build_app) -> None:
    application, browser, _ = build_app
    sid = _session_with_plan(application, browser)
    browser.post(f"/api/sessions/{sid}/build")
    registry = application.state.analysis_tasks

    browser.post(f"/api/sessions/{sid}/build")

    assert registry.count_running("build") == 1


def test_建模任务记录了发起客户端(build_app) -> None:
    application, browser, _ = build_app
    sid = _session_with_plan(application, browser)

    task_id = browser.post(f"/api/sessions/{sid}/build").json()["task_id"]

    assert application.state.analysis_tasks.get(task_id, sid).client == "testclient"


def test_客户端地址不写入数据库序列化() -> None:
    from app.services.analysis_jobs import AnalysisTask

    record = AnalysisTask(task_id="build-0123456789ab", session_id="s", kind="build", client="9.9.9.9")

    assert "client" not in record.to_dict()
