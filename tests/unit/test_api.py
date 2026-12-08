"""HTTP 路由测试：会话、附件上传、看图分析、启动降级和错误映射。

全部使用假对象：内存数据库（按 SQL 片段分派）、内存 COS、假的分析函数。不访问网络和数据库，
也不读取真实环境变量。Settings 用 model_construct 创建，不经过环境变量解析。
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

import app.main as app_main
from app.api import analysis
from app.api.deps import (
    DB_CONNECT_FAILED_MESSAGE,
    DB_NOT_CONFIGURED_MESSAGE,
    DB_SCHEMA_FAILED_MESSAGE,
    DB_UNAVAILABLE_MESSAGE,
    STORAGE_REQUEST_FAILED_MESSAGE,
)
from app.config import Settings
from app.db.pool import DbError
from app.llm.errors import LLMError
from app.main import create_app
from app.storage.attachments import attachment_id
from app.storage.errors import ObjectNotFound, StorageError

FAKE_KEY = "sk-fake-test-key-0001"
FAKE_DSN = "postgresql://fake-user:fake-pass@fake-host:5432/fake-db"
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
PNG_2 = b"\x89PNG\r\n\x1a\n" + b"\x01" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 16
SESSION_ID_RE = re.compile(r"^sess-[0-9a-f]{16}$")


# ---------------------------------------------------------------- 假对象


class FakeDb:
    """按 SQL 片段分派的内存数据库，只实现路由用到的查询。fail_on 让指定的 SQL 抛出异常。"""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.messages: list[dict[str, Any]] = []
        self.attachments: dict[str, dict[str, Any]] = {}
        self.fail_on: dict[str, Exception] = {}
        self.closed = False
        self._message_id = 0

    def _check(self, query: str) -> None:
        for fragment, exc in self.fail_on.items():
            if fragment in query:
                raise exc

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        """查询只返回 _SESSION_COLUMNS 里的列，不含 owner_id。"""
        return {key: value for key, value in row.items() if key != "owner_id"}

    async def fetchrow(self, query: str, *args: Any) -> Any:
        self._check(query)
        if "INSERT INTO sessions" in query:
            session_id, owner_id, title, sandbox_tool = args
            row = {
                "id": session_id,
                "owner_id": owner_id,
                "title": title,
                "sandbox_id": None,
                "sandbox_tool": sandbox_tool,
                "sandbox_state": None,
                "created_at": NOW,
                "deleted_at": None,
            }
            self.sessions[session_id] = row
            return self._public(row)
        if "FROM sessions WHERE id = $1 AND owner_id = $2" in query:
            row = self.sessions.get(args[0])
            if row is None or row["owner_id"] != args[1]:
                return None
            return self._public(row)
        if "INSERT INTO messages" in query:
            session_id, role, content, tool_calls, attachment_ids = args
            self._message_id += 1
            row = {
                "id": self._message_id,
                "session_id": session_id,
                "role": role,
                "content": content,
                "tool_calls": tool_calls,
                "attachment_ids": json.loads(attachment_ids) if attachment_ids else None,
                "created_at": NOW,
            }
            self.messages.append(row)
            return dict(row)
        raise AssertionError(f"未处理的 fetchrow：{query[:60]}")

    async def fetchval(self, query: str, *args: Any) -> Any:
        self._check(query)
        if "UPDATE sessions SET deleted_at" in query:
            row = self.sessions.get(args[0])
            if row is None or row["owner_id"] != args[1]:
                return None
            if row["deleted_at"] is None:
                row["deleted_at"] = NOW
            return row["id"]
        raise AssertionError(f"未处理的 fetchval：{query[:60]}")

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self._check(query)
        if "FROM sessions" in query and "deleted_at IS NULL" in query:
            return [self._public(r) for r in self.sessions.values() if r["deleted_at"] is None and r["owner_id"] == args[0]]
        if "FROM messages" in query:
            return [dict(m) for m in self.messages if m["session_id"] == args[0]]
        if "FROM async_tasks" in query:
            # 启动恢复时读取异步任务；测试里没有已保存的任务。
            return []
        if "FROM cad_versions" in query:
            # 会话详情会带上对话式建模的版本；旧流程的测试里没有版本。
            return []
        raise AssertionError(f"未处理的 fetch：{query[:60]}")

    async def execute(self, query: str, *args: Any) -> str:
        self._check(query)
        if "INSERT INTO attachments" in query:
            attachment_id_value, cos_key, media_type, size = args
            self.attachments.setdefault(
                attachment_id_value,
                {"id": attachment_id_value, "cos_key": cos_key, "media_type": media_type, "size": size},
            )
            return "INSERT 0 1"
        if "UPDATE async_tasks" in query:
            # 启动时把遗留的 running 任务标为失败；测试里没有遗留任务。
            return "UPDATE 0"
        raise AssertionError(f"未处理的 execute：{query[:60]}")

    async def close(self) -> None:
        self.closed = True


class FakeStorage:
    """内存 COS。记录写入的键，不发出网络请求。"""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.put_keys: list[str] = []
        self.fail_get: Exception | None = None
        self.fail_put: Exception | None = None

    def exists(self, key: str) -> bool:
        return key in self.objects

    def put_bytes(self, key: str, data: bytes, content_type: str) -> None:
        if self.fail_put is not None:
            raise self.fail_put
        self.put_keys.append(key)
        self.objects[key] = (bytes(data), content_type)

    def get_bytes(self, key: str) -> bytes:
        if self.fail_get is not None:
            raise self.fail_get
        if key not in self.objects:
            raise ObjectNotFound("COS 中没有这个对象")
        return self.objects[key][0]


class FakeAnalyzer:
    """替代 analyze_scene。记录每次调用的参数，返回预设的结果或抛出预设的异常。"""

    def __init__(self, value: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.value = value if value is not None else {"parts": [{"name": "flange"}]}
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, *, request: str, images: Any = (), settings: Any = None, progress: Any = None) -> Any:
        self.calls.append({"request": request, "images": list(images), "settings": settings})
        if self.error is not None:
            raise self.error
        return SimpleNamespace(value=self.value)


def make_settings(*, database: bool = True, llm: bool = True) -> Settings:
    """构造 Settings，不读取环境变量。"""
    return Settings.model_construct(
        llm_base_url="https://kimi.example.invalid/v1" if llm else "",
        llm_model="kimi-test-model" if llm else "",
        llm_api_key=SecretStr(FAKE_KEY if llm else ""),
        database_url=SecretStr(FAKE_DSN if database else ""),
        build_max_active=6,
        build_max_per_client=3,
    )


class Harness:
    """一组假依赖和已创建的测试客户端。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, database: bool = True, llm: bool = True) -> None:
        self.db = FakeDb()
        self.storage = FakeStorage()
        self.analyzer = FakeAnalyzer()
        self.pool_calls: list[str] = []
        self.storage_error: Exception | None = None
        self.pool_error: Exception | None = None
        self.schema_error: Exception | None = None

        async def fake_pool_factory(dsn: str) -> FakeDb:
            self.pool_calls.append(dsn)
            if self.pool_error is not None:
                raise self.pool_error
            return self.db

        async def fake_apply_schema(pool: Any) -> None:
            if self.schema_error is not None:
                raise self.schema_error

        def fake_storage_factory() -> FakeStorage:
            if self.storage_error is not None:
                raise self.storage_error
            return self.storage

        monkeypatch.setattr(app_main, "apply_schema", fake_apply_schema)
        self.app = create_app(
            make_settings(database=database, llm=llm),
            pool_factory=fake_pool_factory,
            storage_factory=fake_storage_factory,
        )
        self.app.dependency_overrides[analysis.get_analyzer] = lambda: self.analyzer
        self.client = TestClient(self.app)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    """完整可用的依赖（数据库、COS、Kimi 配置齐全）。进入 TestClient 上下文，启动生命周期。"""
    h = Harness(monkeypatch)
    with h.client:
        yield h


def create_session(client: TestClient, title: str = "测试会话") -> str:
    response = client.post("/api/sessions", json={"title": title})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def upload(client: TestClient, session_id: str, data: bytes, content_type: str = "image/png") -> Any:
    return client.post(
        f"/api/sessions/{session_id}/attachments",
        content=data,
        headers={"Content-Type": content_type},
    )


def assert_no_secret(response: Any, *secrets: str) -> None:
    """响应体里不能出现密钥、连接串或签名 URL。"""
    body = response.text
    for secret in secrets:
        assert secret not in body


# ---------------------------------------------------------------- 健康检查与启动


def test_healthz_unchanged_without_database(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch, database=False, llm=False)
    with h.client:
        response = h.client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_healthz_without_lifespan() -> None:
    client = TestClient(create_app(make_settings(database=False, llm=False)))

    assert client.get("/healthz").json() == {"status": "ok"}


def test_startup_without_database_url_still_serves_health(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch, database=False)
    with h.client:
        assert h.client.get("/healthz").status_code == 200
        response = h.client.get("/api/sessions")

    assert h.pool_calls == []
    assert response.status_code == 503
    assert response.json() == {"detail": DB_NOT_CONFIGURED_MESSAGE}
    assert "DATABASE_URL" in response.json()["detail"]


def test_startup_database_connect_failure_hides_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch)
    h.pool_error = DbError(f"创建数据库连接池失败：password {FAKE_KEY}")
    with h.client:
        response = h.client.post("/api/sessions", json={"title": "x"})

    assert response.status_code == 503
    assert response.json() == {"detail": DB_CONNECT_FAILED_MESSAGE}
    assert_no_secret(response, FAKE_DSN, "fake-pass", FAKE_KEY)


def test_startup_schema_failure_closes_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch)
    h.schema_error = DbError("建表失败：permission denied")
    with h.client:
        response = h.client.get("/api/sessions")

    assert response.status_code == 503
    assert response.json() == {"detail": DB_SCHEMA_FAILED_MESSAGE}
    assert h.db.closed is True


def test_startup_storage_missing_config_names_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch)
    h.storage_error = StorageError("COS 配置不完整，未设置：COS_BUCKET、COS_SECRET_ID")
    with h.client:
        sid = create_session(h.client)
        response = upload(h.client, sid, PNG)

    assert response.status_code == 503
    assert "COS_BUCKET" in response.json()["detail"]
    assert "COS_SECRET_ID" in response.json()["detail"]


def test_startup_registers_only_the_agreed_routes(harness: Harness) -> None:
    schema = harness.app.openapi()
    api_routes = {
        (method.upper(), path)
        for path, operations in schema["paths"].items()
        if path.startswith("/api")
        for method in operations
    }

    assert api_routes == {
        ("POST", "/api/sessions"),
        ("GET", "/api/sessions"),
        ("GET", "/api/sessions/{session_id}"),
        ("DELETE", "/api/sessions/{session_id}"),
        ("POST", "/api/sessions/{session_id}/attachments"),
        ("GET", "/api/sessions/{session_id}/attachments/{attachment_id}"),
        ("POST", "/api/sessions/{session_id}/analyze"),
        ("GET", "/api/sessions/{session_id}/analyze/{task_id}"),
        ("POST", "/api/sessions/{session_id}/analyze/{task_id}/dimensions"),
        ("POST", "/api/sessions/{session_id}/analyze/{task_id}/reestimate"),
        ("POST", "/api/sessions/{session_id}/chat"),
        ("POST", "/api/sessions/{session_id}/chat/answers"),
        ("GET", "/api/sessions/{session_id}/build/{task_id}/files/{fmt}"),
        ("POST", "/api/sessions/{session_id}/plan"),
        ("POST", "/api/sessions/{session_id}/build"),
        ("GET", "/api/sessions/{session_id}/build/{task_id}"),
        ("POST", "/api/sessions/{session_id}/build/{task_id}/repair"),
        ("POST", "/api/sessions/{session_id}/build/{task_id}/review"),
        ("POST", "/api/sessions/{session_id}/build/{task_id}/review-decision"),
        ("POST", "/api/sessions/{session_id}/build/{task_id}/export"),
        ("POST", "/api/sessions/{session_id}/accept-limitations"),
        ("POST", "/api/sessions/{session_id}/messages"),
        ("GET", "/api/sessions/{session_id}/turns/{turn_id}/stream"),
        ("GET", "/api/sessions/{session_id}/turns/{turn_id}/events"),
        ("POST", "/api/sessions/{session_id}/turns/{turn_id}/cancel"),
        ("GET", "/api/sessions/{session_id}/versions"),
        ("GET", "/api/sessions/{session_id}/versions/{version}"),
        ("POST", "/api/sessions/{session_id}/versions/{version}/restore"),
        ("GET", "/api/sessions/{session_id}/versions/{version}/files/{fmt}"),
    }


# ---------------------------------------------------------------- 会话生命周期


def test_session_lifecycle(harness: Harness) -> None:
    client = harness.client

    created = client.post("/api/sessions", json={"title": "  法兰盘  "})
    assert created.status_code == 201
    body = created.json()
    assert set(body) == {"id", "title", "created_at"}
    assert SESSION_ID_RE.match(body["id"])
    assert body["title"] == "法兰盘"
    sid = body["id"]

    listed = client.get("/api/sessions").json()
    assert [item["id"] for item in listed] == [sid]

    detail = client.get(f"/api/sessions/{sid}")
    assert detail.status_code == 200
    assert detail.json()["id"] == sid
    assert detail.json()["messages"] == []

    deleted = client.delete(f"/api/sessions/{sid}")
    assert deleted.status_code == 204
    assert deleted.content == b""

    assert client.get("/api/sessions").json() == []
    assert client.get(f"/api/sessions/{sid}").status_code == 404
    assert client.delete(f"/api/sessions/{sid}").status_code == 404
    # 软删除：行还在，只设置了 deleted_at。
    assert harness.db.sessions[sid]["deleted_at"] is not None


def test_create_session_accepts_empty_title(harness: Harness) -> None:
    response = harness.client.post("/api/sessions", json={})

    assert response.status_code == 201
    assert response.json()["title"] == ""


def test_create_session_rejects_long_title(harness: Harness) -> None:
    response = harness.client.post("/api/sessions", json={"title": "长" * 201})

    assert response.status_code == 422


def test_unknown_session_returns_404(harness: Harness) -> None:
    response = harness.client.get("/api/sessions/sess-0123456789abcdef")

    assert response.status_code == 404
    assert response.json() == {"detail": "会话不存在"}


@pytest.mark.parametrize("bad_id", ["not-a-session", "sess-XYZ", "sess-0123456789abcdef0"])
def test_invalid_session_id_returns_422(harness: Harness, bad_id: str) -> None:
    response = harness.client.get(f"/api/sessions/{bad_id}")

    assert response.status_code == 422


# ---------------------------------------------------------------- 附件上传


# 已知限制：上传先写 COS，再写 attachments 表，两步不在同一个事务里。
# 如果数据库写入失败，COS 对象会留下，表里没有对应行。重试时 put_attachment 会按 sha256 去重，
# 所以结果仍然正确，只是有一个孤立对象。这里用假对象验证顺序，不需要真实的 COS 或数据库。
def test_upload_png_stores_under_session_key(harness: Harness) -> None:
    sid = create_session(harness.client)

    response = upload(harness.client, sid, PNG)

    expected_id = attachment_id(PNG)
    assert response.status_code == 201
    assert response.json() == {"id": expected_id, "media_type": "image/png", "size": len(PNG)}
    sha = expected_id.removeprefix("sha256:")
    assert harness.storage.put_keys == [f"sessions/{sid}/attachments/{sha}"]
    assert harness.db.attachments[expected_id]["cos_key"] == f"sessions/{sid}/attachments/{sha}"


@pytest.mark.parametrize(("data", "media_type"), [(JPEG, "image/jpeg"), (WEBP, "image/webp")])
def test_upload_jpeg_and_webp(harness: Harness, data: bytes, media_type: str) -> None:
    sid = create_session(harness.client)

    response = upload(harness.client, sid, data, media_type)

    assert response.status_code == 201
    assert response.json()["media_type"] == media_type


def test_upload_accepts_content_type_parameters(harness: Harness) -> None:
    sid = create_session(harness.client)

    response = upload(harness.client, sid, PNG, "IMAGE/PNG; charset=binary")

    assert response.status_code == 201
    assert response.json()["media_type"] == "image/png"


def test_upload_same_bytes_twice_does_not_reupload(harness: Harness) -> None:
    sid = create_session(harness.client)

    first = upload(harness.client, sid, PNG)
    second = upload(harness.client, sid, PNG)

    assert first.json() == second.json()
    assert len(harness.storage.put_keys) == 1


@pytest.mark.parametrize("content_type", ["text/plain", "image/gif", "application/octet-stream", ""])
def test_upload_bad_content_type_returns_415(harness: Harness, content_type: str) -> None:
    sid = create_session(harness.client)

    response = upload(harness.client, sid, PNG, content_type)

    assert response.status_code == 415
    assert harness.storage.put_keys == []


def test_upload_without_content_type_returns_415(harness: Harness) -> None:
    sid = create_session(harness.client)

    response = harness.client.post(f"/api/sessions/{sid}/attachments", content=PNG)

    assert response.status_code == 415


def test_upload_declared_type_must_match_content(harness: Harness) -> None:
    sid = create_session(harness.client)

    response = upload(harness.client, sid, PNG, "image/jpeg")

    assert response.status_code == 415
    assert response.json() == {"detail": "文件内容与声明的图片类型不符"}
    assert harness.storage.put_keys == []


def test_upload_empty_body_returns_422(harness: Harness) -> None:
    sid = create_session(harness.client)

    response = upload(harness.client, sid, b"")

    assert response.status_code == 422


def test_upload_at_size_limit_is_accepted(harness: Harness) -> None:
    sid = create_session(harness.client)
    limit = 12 * 1024 * 1024
    data = PNG + b"\x00" * (limit - len(PNG))

    response = upload(harness.client, sid, data)

    assert response.status_code == 201
    assert response.json()["size"] == limit


def test_upload_over_size_limit_returns_413_by_content_length(harness: Harness) -> None:
    sid = create_session(harness.client)
    data = PNG + b"\x00" * (12 * 1024 * 1024)

    response = upload(harness.client, sid, data)

    assert response.status_code == 413
    assert harness.storage.put_keys == []


def test_upload_over_size_limit_returns_413_when_streamed(harness: Harness) -> None:
    sid = create_session(harness.client)
    limit = 12 * 1024 * 1024

    def chunks() -> Iterator[bytes]:
        # 没有 Content-Length，服务端必须在读取过程中发现超限。
        yield PNG
        for _ in range(limit // (1024 * 1024)):
            yield b"\x00" * (1024 * 1024)
        yield b"\x00" * 16

    response = harness.client.post(
        f"/api/sessions/{sid}/attachments",
        content=chunks(),
        headers={"Content-Type": "image/png"},
    )

    assert response.status_code == 413
    assert harness.storage.put_keys == []


def test_upload_to_unknown_session_returns_404(harness: Harness) -> None:
    response = upload(harness.client, "sess-0123456789abcdef", PNG)

    assert response.status_code == 404


def test_upload_to_deleted_session_returns_404(harness: Harness) -> None:
    sid = create_session(harness.client)
    harness.client.delete(f"/api/sessions/{sid}")

    response = upload(harness.client, sid, PNG)

    assert response.status_code == 404


def test_upload_storage_error_is_502_without_leak(harness: Harness) -> None:
    sid = create_session(harness.client)
    harness.storage.fail_put = StorageError(
        "https://bucket.cos.ap-guangzhou.myqcloud.com/k?q-signature=LEAKSIG"
    )

    response = upload(harness.client, sid, PNG)

    assert response.status_code == 502
    assert response.json() == {"detail": STORAGE_REQUEST_FAILED_MESSAGE}
    assert_no_secret(response, "LEAKSIG", "myqcloud", "q-signature")


def test_upload_database_error_is_503_without_leak(harness: Harness) -> None:
    sid = create_session(harness.client)
    harness.db.fail_on["INSERT INTO attachments"] = DbError("secret-db-detail")

    response = upload(harness.client, sid, PNG)

    assert response.status_code == 503
    assert response.json() == {"detail": DB_UNAVAILABLE_MESSAGE}
    assert_no_secret(response, "secret-db-detail")


# ---------------------------------------------------------------- 看图分析


def analyze(client: TestClient, sid: str, text: str, ids: list[str]) -> Any:
    return client.post(
        f"/api/sessions/{sid}/analyze",
        json={"text": text, "attachment_ids": ids},
    )


def wait_analysis(client: TestClient, sid: str, submit: Any) -> Any:
    """提交后轮询直到任务结束，返回最后一次轮询的响应。"""
    assert submit.status_code == 202, submit.text
    task_id = submit.json()["task_id"]
    for _ in range(200):
        response = client.get(f"/api/sessions/{sid}/analyze/{task_id}")
        assert response.status_code == 200, response.text
        if response.json()["status"] != "running":
            return response
        time.sleep(0.01)
    raise AssertionError("分析任务未在时限内结束")


def test_get_attachment_returns_image_bytes(harness: Harness) -> None:
    client = harness.client
    sid = create_session(client)
    png_id = upload(client, sid, PNG).json()["id"]

    response = client.get(f"/api/sessions/{sid}/attachments/{png_id}")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content == PNG


def test_get_attachment_unknown_id_is_422(harness: Harness) -> None:
    client = harness.client
    sid = create_session(client)
    other = attachment_id(PNG_2)

    response = client.get(f"/api/sessions/{sid}/attachments/{other}")

    assert response.status_code == 422


def test_get_attachment_from_other_session_is_422(harness: Harness) -> None:
    client = harness.client
    sid_a = create_session(client)
    sid_b = create_session(client)
    png_id = upload(client, sid_a, PNG).json()["id"]

    assert client.get(f"/api/sessions/{sid_b}/attachments/{png_id}").status_code == 422


def test_analyze_flow_loads_images_and_records_messages(harness: Harness) -> None:
    client = harness.client
    sid = create_session(client)
    png_id = upload(client, sid, PNG).json()["id"]
    jpeg_id = upload(client, sid, JPEG, "image/jpeg").json()["id"]

    response = wait_analysis(client, sid, analyze(client, sid, "  做一个法兰盘  ", [png_id, jpeg_id]))

    assert response.json()["status"] == "completed"
    assert response.json()["result"] == harness.analyzer.value
    call = harness.analyzer.calls[0]
    assert call["request"] == "做一个法兰盘"
    assert [img.media_type for img in call["images"]] == ["image/png", "image/jpeg"]
    assert call["images"][0].data == PNG
    assert call["images"][1].data == JPEG
    assert call["settings"].llm_model == "kimi-test-model"

    detail = client.get(f"/api/sessions/{sid}").json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][0]["content"] == "做一个法兰盘"
    assert detail["messages"][0]["attachment_ids"] == [png_id, jpeg_id]
    assert detail["messages"][1]["attachment_ids"] is None
    assert json.loads(detail["messages"][1]["content"]) == harness.analyzer.value


def test_analyze_reports_stage_attempt_and_stats(harness: Harness) -> None:
    """分析任务运行中返回 stage 和 attempt，完成后返回用时与用量。"""
    seen: list[tuple[str | None, int]] = []
    gate = threading.Event()

    async def fake(*, request: str, images: Any = (), settings: Any = None, progress: Any = None) -> Any:
        progress("validating")
        progress("retry")
        while not gate.is_set():
            await asyncio.sleep(0.005)
        return SimpleNamespace(value=harness.analyzer.value, attempts=2, input_tokens=100, output_tokens=50)

    harness.app.dependency_overrides[analysis.get_analyzer] = lambda: fake
    client = harness.client
    sid = create_session(client)
    submit = analyze(client, sid, "一个圆柱", [])
    task_id = submit.json()["task_id"]
    for _ in range(200):
        body = client.get(f"/api/sessions/{sid}/analyze/{task_id}").json()
        assert "attempt" in body, body
        if body["attempt"] == 2:
            seen.append((body["stage"], body["attempt"]))
            break
        time.sleep(0.01)
    gate.set()
    done = wait_analysis(client, sid, submit).json()

    assert seen == [("model", 2)]
    assert done["status"] == "completed"
    assert done["stage"] is None
    assert done["max_attempts"] == 2
    assert done["stats"]["attempts"] == 2
    assert done["stats"]["output_tokens"] == 50
    assert done["stats"]["elapsed_s"] >= 0


def test_analyze_text_only(harness: Harness) -> None:
    sid = create_session(harness.client)

    response = wait_analysis(harness.client, sid, analyze(harness.client, sid, "一个圆柱", []))

    assert response.json()["status"] == "completed"
    assert harness.analyzer.calls[0]["images"] == []


def test_analyze_rejects_more_than_six_images(harness: Harness) -> None:
    sid = create_session(harness.client)
    ids = [attachment_id(PNG + bytes([i])) for i in range(7)]

    response = analyze(harness.client, sid, "x", ids)

    assert response.status_code == 422
    assert harness.analyzer.calls == []


def test_analyze_accepts_six_images(harness: Harness) -> None:
    client = harness.client
    sid = create_session(client)
    ids = [upload(client, sid, PNG + bytes([i])).json()["id"] for i in range(6)]

    response = wait_analysis(client, sid, analyze(client, sid, "x", ids))

    assert response.json()["status"] == "completed"
    assert len(harness.analyzer.calls[0]["images"]) == 6


def test_analyze_rejects_empty_text(harness: Harness) -> None:
    sid = create_session(harness.client)

    response = analyze(harness.client, sid, "   ", [])

    assert response.status_code == 422
    assert harness.analyzer.calls == []


@pytest.mark.parametrize("bad_id", ["sha256:abc", "md5:" + "a" * 64, "sha256:" + "A" * 64])
def test_analyze_rejects_malformed_attachment_id(harness: Harness, bad_id: str) -> None:
    sid = create_session(harness.client)

    response = analyze(harness.client, sid, "x", [bad_id])

    assert response.status_code == 422


def test_analyze_unknown_attachment_returns_422(harness: Harness) -> None:
    sid = create_session(harness.client)
    missing = attachment_id(b"never uploaded")

    response = analyze(harness.client, sid, "x", [missing])

    assert response.status_code == 422
    assert harness.analyzer.calls == []


def test_analyze_attachment_from_other_session_is_not_visible(harness: Harness) -> None:
    client = harness.client
    first = create_session(client)
    second = create_session(client)
    png_id = upload(client, first, PNG).json()["id"]

    response = analyze(client, second, "x", [png_id])

    assert response.status_code == 422


def test_analyze_unknown_session_returns_404(harness: Harness) -> None:
    response = analyze(harness.client, "sess-0123456789abcdef", "x", [])

    assert response.status_code == 404


def test_analyze_without_llm_config_returns_503_naming_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch, llm=False)
    with h.client:
        sid = create_session(h.client)
        response = analyze(h.client, sid, "x", [])

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "KIMI_BASE_URL" in detail
    assert "KIMI_MODEL" in detail
    assert "KIMI_API_KEY" in detail
    assert_no_secret(response, FAKE_KEY)
    assert h.analyzer.calls == []


def test_analyze_llm_error_is_502_and_records_nothing(harness: Harness) -> None:
    sid = create_session(harness.client)
    harness.analyzer.error = LLMError("Kimi 连续 2 次输出都没有通过校验")

    response = wait_analysis(harness.client, sid, analyze(harness.client, sid, "x", []))

    assert response.json()["status"] == "failed"
    assert response.json()["error"] == "Kimi 连续 2 次输出都没有通过校验"
    assert response.json()["result"] is None
    assert_no_secret(response, FAKE_KEY, "kimi.example.invalid")
    detail = harness.client.get(f"/api/sessions/{sid}").json()
    assert detail["messages"] == []


def test_analyze_storage_error_is_502_without_leak(harness: Harness) -> None:
    client = harness.client
    sid = create_session(client)
    png_id = upload(client, sid, PNG).json()["id"]
    harness.storage.fail_get = StorageError(
        "https://bucket.cos.ap-guangzhou.myqcloud.com/k?q-signature=LEAKSIG"
    )

    response = analyze(client, sid, "x", [png_id])

    assert response.status_code == 502
    assert response.json() == {"detail": STORAGE_REQUEST_FAILED_MESSAGE}
    assert_no_secret(response, "LEAKSIG", "myqcloud", sid)
    assert harness.analyzer.calls == []


def test_analyze_database_error_is_503_without_leak(harness: Harness) -> None:
    sid = create_session(harness.client)
    harness.db.fail_on["INSERT INTO messages"] = DbError("secret-sql-detail")

    response = wait_analysis(harness.client, sid, analyze(harness.client, sid, "x", []))

    assert response.json()["status"] == "failed"
    assert response.json()["error"] == "分析失败，请稍后重试"
    assert_no_secret(response, "secret-sql-detail")


def test_error_bodies_never_contain_traceback(harness: Harness) -> None:
    sid = create_session(harness.client)
    harness.analyzer.error = LLMError("Kimi 调用失败")

    response = wait_analysis(harness.client, sid, analyze(harness.client, sid, "x", []))

    assert "Traceback" not in response.text
    assert set(response.json()) == {
        "task_id", "status", "result", "error", "stage", "attempt", "max_attempts", "stats", "limitations_accepted",
    }


def test_analyze_uses_get_analyzer_override_only(harness: Harness) -> None:
    """依赖覆盖生效：测试中从未调用真实的 analyze_scene。"""
    sid = create_session(harness.client)

    response = wait_analysis(harness.client, sid, analyze(harness.client, sid, "x", []))

    assert response.json()["status"] == "completed"
    assert len(harness.analyzer.calls) == 1


def test_analysis_task_is_scoped_to_its_session(harness: Harness) -> None:
    """任务只能在提交它的会话里查询；在其他会话里查询按不存在处理。"""
    client = harness.client
    first = create_session(client)
    second = create_session(client)
    submit = analyze(client, first, "x", [])
    task_id = wait_analysis(client, first, submit).json()["task_id"]

    response = client.get(f"/api/sessions/{second}/analyze/{task_id}")

    assert response.status_code == 404
    assert response.json() == {"detail": "分析任务不存在，或不属于本会话"}


def test_unknown_analysis_task_returns_404(harness: Harness) -> None:
    sid = create_session(harness.client)

    response = harness.client.get(f"/api/sessions/{sid}/analyze/ana-0123456789ab")

    assert response.status_code == 404


@pytest.mark.parametrize("bad_id", ["ana-XYZ", "job-0123456789ab", "ana-0123456789abcdef"])
def test_malformed_analysis_task_id_returns_422(harness: Harness, bad_id: str) -> None:
    sid = create_session(harness.client)

    response = harness.client.get(f"/api/sessions/{sid}/analyze/{bad_id}")

    assert response.status_code == 422


# ---------------------------------------------------------------- 根路径页面与规划、建模


def test_root_serves_single_page(harness: Harness) -> None:
    response = harness.client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "AI CAD" in response.text
    assert "/api/sessions" in response.text


def test_plan_without_analysis_returns_409(harness: Harness) -> None:
    sid = create_session(harness.client)

    response = harness.client.post(f"/api/sessions/{sid}/plan")

    assert response.status_code == 409
    assert response.json() == {"detail": "请先完成看图分析，再生成规划"}


def test_build_without_plan_returns_409(harness: Harness) -> None:
    sid = create_session(harness.client)

    response = harness.client.post(f"/api/sessions/{sid}/build")

    assert response.status_code == 409
    assert response.json() == {"detail": "请先生成规划，再开始建模"}


def test_build_without_node_config_returns_503(harness: Harness) -> None:
    """节点配置缺失时，建模直接 503，文案只列出变量名，不含值。"""
    from app.services.analysis_jobs import AnalysisTaskRegistry

    sid = create_session(harness.client)
    registry: AnalysisTaskRegistry = harness.app.state.analysis_tasks
    registry.add_completed(sid, "plan", PLAN_FIXTURE)

    response = harness.client.post(f"/api/sessions/{sid}/build")

    assert response.status_code == 503
    assert "FREECAD_NODE_HOST" in response.json()["detail"]
    assert "FREECAD_NODE_KEY_PATH" in response.json()["detail"]


PLAN_FIXTURE: dict[str, Any] = {
    "plan_id": "p1",
    "steps": [{"step_id": "s1", "tool": "cad_create_document", "arguments": {"document": "d"}}],
}


def test_plan_task_is_scoped_to_its_session(harness: Harness) -> None:
    from app.services.analysis_jobs import AnalysisTaskRegistry

    client = harness.client
    first = create_session(client)
    second = create_session(client)
    registry: AnalysisTaskRegistry = harness.app.state.analysis_tasks
    record = registry.add_completed(first, "plan", PLAN_FIXTURE)

    response = client.get(f"/api/sessions/{second}/build/{record.task_id}")

    assert response.status_code == 404


def _mini_plan() -> dict[str, Any]:
    """与 tests/unit/test_contracts.py 的 sample_plan 同构的小计划：两个圆柱装配，期望 2 个实体。"""
    return {
        "plan_id": "mini",
        "machine_type": "test",
        "units": "mm",
        "steps": [
            {"step_id": "S1", "tool": "cad_create_document", "arguments": {"document": "Mini"}},
            {
                "step_id": "S2",
                "tool": "cad_create_primitive",
                "arguments": {
                    "document": "Mini",
                    "component_name": "A",
                    "primitive_type": "cylinder",
                    "parameters": {"radius": 5, "height": 10},
                },
            },
            {
                "step_id": "S3",
                "tool": "cad_create_primitive",
                "arguments": {
                    "document": "Mini",
                    "component_name": "B",
                    "primitive_type": "cylinder",
                    "parameters": {"radius": 3, "height": 10},
                },
            },
            {
                "step_id": "S4",
                "tool": "cad_assemble",
                "arguments": {
                    "document": "Mini",
                    "assembly_name": "MiniAssembly",
                    "components": ["A", "B"],
                    "mode": "compound",
                },
            },
            {
                "step_id": "S5",
                "tool": "cad_validate",
                "arguments": {"document": "Mini", "component_name": "MiniAssembly", "expect_solids": 5},
            },
            {"step_id": "S6", "tool": "cad_export", "arguments": {"document": "Mini", "formats": ["FCStd"]}},
        ],
        "validation": {"expect_solids": 5},
        "exports": ["FCStd"],
    }


def test_plan_task_normalizes_expected_solids(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """规划必须经过 normalize_plan：模型写错的 expect_solids 要被校正为按装配推算的值（2）。

    回归：之前 build 路由只调用了 check_plan，错误期望原样进入节点，建模校验失败。
    """
    from app.api import build as build_api
    from app.llm.agents import AgentResult

    async def fake_create_plan(*, scene: Any, request: str, settings: Any = None) -> AgentResult:
        return AgentResult(value=_mini_plan(), warnings=(), attempts=1, input_tokens=0, output_tokens=0)

    monkeypatch.setattr(build_api, "create_plan", fake_create_plan)

    client = harness.client
    sid = create_session(client)
    # 规划需要最近一条助手消息里的分析结果（Scene JSON），这里直接写入 FakeDb
    harness.db.messages.append(
        {
            "id": 1,
            "session_id": sid,
            "role": "user",
            "content": "做一个小装配",
            "tool_calls": None,
            "created_at": "2026-12-02T00:00:00Z",
        }
    )
    harness.db.messages.append(
        {
            "id": 2,
            "session_id": sid,
            "role": "assistant",
            "content": json.dumps({"machine_type": "test", "components": [], "dimensions": [], "relations": []}),
            "tool_calls": None,
            "created_at": "2026-12-02T00:00:01Z",
        }
    )

    submit = client.post(f"/api/sessions/{sid}/plan")
    assert submit.status_code == 202, submit.text
    task_id = submit.json()["task_id"]
    for _ in range(200):
        status = client.get(f"/api/sessions/{sid}/build/{task_id}").json()
        if status["status"] != "running":
            break
        time.sleep(0.01)

    assert status["status"] == "completed", status
    validate = next(step for step in status["plan"]["steps"] if step["tool"] == "cad_validate")
    assert validate["arguments"]["expect_solids"] == 2
    assert status["plan"]["validation"]["expect_solids"] == 2


def test_plan_task_applies_fallbacks_for_invalid_model_output(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """模型输出含非法装配约束（contains）时，兜底删除它，规划仍然成功。

    回归：真实运行中两次都因为 assembly_constraints 类型不合法而整次失败。
    """
    from app.api import build as build_api
    from app.llm.agents import AgentResult

    plan = _mini_plan()
    plan["assembly_constraints"] = [{"type": "contains", "components": ["A", "B"]}]

    async def fake_create_plan(*, scene: Any, request: str, settings: Any = None) -> AgentResult:
        return AgentResult(value=plan, warnings=(), attempts=1, input_tokens=0, output_tokens=0)

    monkeypatch.setattr(build_api, "create_plan", fake_create_plan)

    client = harness.client
    sid = create_session(client)
    harness.db.messages.append(
        {"id": 1, "session_id": sid, "role": "user", "content": "x", "tool_calls": None, "created_at": "2026-12-02T00:00:00Z"}
    )
    harness.db.messages.append(
        {
            "id": 2,
            "session_id": sid,
            "role": "assistant",
            "content": json.dumps({"machine_type": "test", "components": [], "dimensions": [], "relations": []}),
            "tool_calls": None,
            "created_at": "2026-12-02T00:00:01Z",
        }
    )

    submit = client.post(f"/api/sessions/{sid}/plan")
    assert submit.status_code == 202, submit.text
    task_id = submit.json()["task_id"]
    for _ in range(200):
        status = client.get(f"/api/sessions/{sid}/build/{task_id}").json()
        if status["status"] != "running":
            break
        time.sleep(0.01)

    assert status["status"] == "completed", status
    assert "assembly_constraints" not in status["plan"]


def _run_plan_task(harness: Harness, monkeypatch: pytest.MonkeyPatch, plan: dict[str, Any], scene: dict[str, Any]) -> dict[str, Any]:
    """用假的规划模型输出 plan，会话里的最近分析结果为 scene，返回规划任务的最终状态。"""
    from app.api import build as build_api
    from app.llm.agents import AgentResult

    async def fake_create_plan(*, scene: Any, request: str, settings: Any = None) -> AgentResult:
        return AgentResult(value=plan, warnings=(), attempts=1, input_tokens=0, output_tokens=0)

    monkeypatch.setattr(build_api, "create_plan", fake_create_plan)

    client = harness.client
    sid = create_session(client)
    harness.db.messages.append(
        {"id": 1, "session_id": sid, "role": "user", "content": "x", "tool_calls": None, "created_at": "2026-12-02T00:00:00Z"}
    )
    harness.db.messages.append(
        {
            "id": 2,
            "session_id": sid,
            "role": "assistant",
            "content": json.dumps(scene),
            "tool_calls": None,
            "created_at": "2026-12-02T00:00:01Z",
        }
    )
    submit = client.post(f"/api/sessions/{sid}/plan")
    assert submit.status_code == 202, submit.text
    task_id = submit.json()["task_id"]
    for _ in range(200):
        status = client.get(f"/api/sessions/{sid}/build/{task_id}").json()
        if status["status"] != "running":
            break
        time.sleep(0.01)
    assert status["status"] == "completed", status
    return status


def _diameter_scene(*dimensions: dict[str, Any]) -> dict[str, Any]:
    return {"machine_type": "test", "components": [], "dimensions": list(dimensions), "relations": []}


def test_plan_task_uses_confirmed_outer_diameter_for_non_fan_machine(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """非风扇机型的外径期望取 Scene 里已确认的整机外径，不用规划模型自己推算的值。

    回归：线上规划写了 424，已确认的整机宽度是 420，建模后包围盒 412 低于下限而失败。
    """
    plan = _mini_plan()
    plan["validation"]["expect_bbox_diameter_mm"] = 424
    next(step for step in plan["steps"] if step["tool"] == "cad_validate")["arguments"]["expect_bbox_diameter_mm"] = 424
    scene = _diameter_scene(
        {"component_id": "assembly", "name": "overall_diameter", "value": 420, "unit": "mm", "source": "user_input", "confidence": 1}
    )

    status = _run_plan_task(harness, monkeypatch, plan, scene)

    validate = next(step for step in status["plan"]["steps"] if step["tool"] == "cad_validate")
    assert validate["arguments"]["expect_bbox_diameter_mm"] == 420
    assert status["plan"]["validation"]["expect_bbox_diameter_mm"] == 420


def test_plan_task_drops_model_outer_diameter_without_confirmed_dimension(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _mini_plan()
    plan["validation"]["expect_bbox_diameter_mm"] = 424
    next(step for step in plan["steps"] if step["tool"] == "cad_validate")["arguments"]["expect_bbox_diameter_mm"] = 424

    status = _run_plan_task(harness, monkeypatch, plan, _diameter_scene())

    validate = next(step for step in status["plan"]["steps"] if step["tool"] == "cad_validate")
    assert "expect_bbox_diameter_mm" not in validate["arguments"]
    assert "expect_bbox_diameter_mm" not in status["plan"]["validation"]


def _plan_with_containment(inner_height: float) -> dict[str, Any]:
    """_mini_plan 加上包含检查：部件 B（圆柱，高 inner_height）必须在部件 A（圆柱，高 10）里面。"""
    plan = _mini_plan()
    within = {"container": ["A"], "components": ["B"]}
    next(step for step in plan["steps"] if step["step_id"] == "S3")["arguments"]["parameters"]["height"] = inner_height
    plan["validation"]["expect_within"] = within
    next(step for step in plan["steps"] if step["tool"] == "cad_validate")["arguments"]["expect_within"] = within
    return plan


def test_plan_task_reports_layout_conflicts_without_changing_the_plan(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """规划完成时做一次布局预检：放不进容器的部件写进 layout_warnings，计划本身不变，规划仍然成功。"""
    status = _run_plan_task(harness, monkeypatch, _plan_with_containment(30), _diameter_scene())

    assert [(w["component"], w["container"], w["axis"]) for w in status["layout_warnings"]] == [("B", "A", "Z")]
    assert status["layout_warnings"][0]["actual"] == [0, 30]
    assert status["layout_warnings"][0]["allowed"] == [0, 10]
    assert "layout_warnings" not in status["plan"]
    validate = next(step for step in status["plan"]["steps"] if step["tool"] == "cad_validate")
    assert validate["arguments"]["expect_within"] == {"container": ["A"], "components": ["B"]}


def test_plan_task_has_no_layout_warnings_when_parts_fit(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    status = _run_plan_task(harness, monkeypatch, _plan_with_containment(8), _diameter_scene())
    assert status["layout_warnings"] == []


def test_plan_task_without_containment_has_no_layout_warnings(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    status = _run_plan_task(harness, monkeypatch, _mini_plan(), _diameter_scene())
    assert status["layout_warnings"] == []


def test_layout_warnings_survive_the_task_record_round_trip() -> None:
    """任务记录会存进 PostgreSQL 再恢复：预检结果只在规划时算一次，重启后不能丢。"""
    from app.services.analysis_jobs import AnalysisTask

    warnings = [{"kind": "axial", "component": "B", "container": "A", "axis": "Z", "actual": [0, 30], "allowed": [0, 10], "message": "x"}]
    record = AnalysisTask(task_id="plan-0123456789ab", session_id="s", kind="plan", layout_warnings=warnings)
    assert AnalysisTask.from_dict(json.loads(json.dumps(record.to_dict()))).layout_warnings == warnings
    assert AnalysisTask.from_dict({"task_id": "plan-0123456789ab", "session_id": "s", "kind": "plan"}).layout_warnings == []


# ---------------------------------------------------------------- 修复与预览自评路由


def _build_task(harness: Harness, sid: str, *, status: str, steps: list[dict[str, Any]], plan: dict[str, Any]) -> str:
    """直接放入一条建模任务记录。add_completed 只支持 plan 与 analysis，所以这里手动构造。

    finished_at 必须是当前时间：_gc 会清理结束超过一小时的记录，设成 0 会被立即清掉。
    """
    import time

    from app.services.analysis_jobs import AnalysisTask

    registry = harness.app.state.analysis_tasks
    task_id = "build-0123456789ab"
    record = AnalysisTask(
        task_id=task_id,
        session_id=sid,
        kind="build",
        status=status,
        result={"ok": status == COMPLETED_STATUS, "steps": steps} if status == COMPLETED_STATUS else None,
        finished_at=time.time(),
    )
    record.plan = plan
    registry._tasks[task_id] = record
    return task_id


COMPLETED_STATUS = "completed"
FAILED_STATUS = "failed"


def test_build_status_describes_the_failed_step(harness: Harness) -> None:
    """建模任务在某一步失败时，状态里带 failure：步骤、逐项原因、已完成和被取消的步数。"""
    sid = create_session(harness.client)
    error = "几何检查未通过：A 在 B 之外：Z 方向 [0, 30] 超出 [0, 10]（单位 mm）；A 的半径过大"
    steps = [
        {"index": 0, "tool": "cad_create_document", "state": "COMPLETED", "error": None, "job_id": "fc-000000000001"},
        {"index": 1, "tool": "cad_validate", "state": "FAILED", "error": error, "job_id": "fc-000000000002"},
        {"index": 2, "tool": "cad_export", "state": "CANCELLED", "error": "前面的步骤失败", "job_id": "fc-000000000003"},
    ]
    plan = {
        "plan_id": "p1",
        "steps": [
            {"step_id": "s1", "tool": "cad_create_document", "arguments": {"document": "d"}},
            {"step_id": "s2", "tool": "cad_validate", "arguments": {"document": "d"}},
            {"step_id": "s3", "tool": "cad_export", "arguments": {"document": "d", "formats": ["FCStd"]}},
        ],
    }
    task_id = _build_task(harness, sid, status=COMPLETED_STATUS, steps=steps, plan=plan)

    body = harness.client.get(f"/api/sessions/{sid}/build/{task_id}").json()

    failure = body["failure"]
    assert failure["tool"] == "cad_validate"
    assert failure["step_index"] == 1
    assert failure["step_id"] == "s2"
    assert failure["items"] == ["A 在 B 之外：Z 方向 [0, 30] 超出 [0, 10]（单位 mm）", "A 的半径过大"]
    assert failure["job_id"] == "fc-000000000002"
    assert (failure["completed"], failure["cancelled"]) == (1, 1)
    assert body["steps"][1]["error"] == error


def test_build_status_has_no_failure_when_every_step_succeeds(harness: Harness) -> None:
    sid = create_session(harness.client)
    steps = [{"index": 0, "tool": "cad_create_document", "state": "COMPLETED", "error": None, "job_id": "fc-000000000001"}]
    task_id = _build_task(harness, sid, status=COMPLETED_STATUS, steps=steps, plan=PLAN_FIXTURE)
    assert harness.client.get(f"/api/sessions/{sid}/build/{task_id}").json()["failure"] is None


def test_build_status_has_no_failure_while_running_or_when_the_task_itself_failed(harness: Harness) -> None:
    sid = create_session(harness.client)
    task_id = _build_task(harness, sid, status=FAILED_STATUS, steps=[], plan=PLAN_FIXTURE)
    assert harness.client.get(f"/api/sessions/{sid}/build/{task_id}").json()["failure"] is None


def test_修复路由只接受失败的建模任务(harness: Harness) -> None:
    sid = create_session(harness.client)
    task_id = _build_task(harness, sid, status=COMPLETED_STATUS, steps=[{"index": 0, "tool": "cad_create_document", "state": "COMPLETED"}], plan=PLAN_FIXTURE)

    response = harness.client.post(f"/api/sessions/{sid}/build/{task_id}/repair")

    assert response.status_code == 409
    assert response.json() == {"detail": "只有失败的建模任务才需要修复"}


def test_自评路由在建模未完成时返回409(harness: Harness) -> None:
    sid = create_session(harness.client)
    task_id = _build_task(harness, sid, status="running", steps=[], plan=PLAN_FIXTURE)

    response = harness.client.post(f"/api/sessions/{sid}/build/{task_id}/review")

    assert response.status_code == 409


def test_修复和自评路由不能跨会话访问(harness: Harness) -> None:
    owner = create_session(harness.client)
    other = create_session(harness.client, title="别人的会话")
    task_id = _build_task(harness, owner, status=FAILED_STATUS, steps=[], plan=PLAN_FIXTURE)

    repair = harness.client.post(f"/api/sessions/{other}/build/{task_id}/repair")
    review = harness.client.post(f"/api/sessions/{other}/build/{task_id}/review")

    assert repair.status_code == 404
    assert review.status_code == 404


def test_自评决定路由记录用户选择并返回闸门状态(harness: Harness) -> None:
    sid = create_session(harness.client)
    task_id = _build_task(harness, sid, status=COMPLETED_STATUS, steps=[], plan=PLAN_FIXTURE)

    response = harness.client.post(f"/api/sessions/{sid}/build/{task_id}/review-decision", json={"decision": "accepted"})

    assert response.status_code == 200
    body = response.json()
    assert body["gate"] == "not_reviewed"
    assert harness.app.state.analysis_tasks.get(task_id, sid).review_decision == "accepted"


def test_自评决定只接受accepted或skipped(harness: Harness) -> None:
    sid = create_session(harness.client)
    task_id = _build_task(harness, sid, status=COMPLETED_STATUS, steps=[], plan=PLAN_FIXTURE)

    response = harness.client.post(f"/api/sessions/{sid}/build/{task_id}/review-decision", json={"decision": "passed"})

    assert response.status_code == 422


def test_建模任务沿用规划时的需求和scene而不是建模后的新消息(harness: Harness) -> None:
    """回归：修复和自评读的需求与 Scene 必须是生成规划时的，建模后用户新发的消息不能替换它们。"""
    import time

    from app.services.analysis_jobs import AnalysisTask

    sid = create_session(harness.client)
    registry = harness.app.state.analysis_tasks
    planned = AnalysisTask(task_id="plan-0123456789ab", session_id=sid, kind="plan", status=COMPLETED_STATUS, result=PLAN_FIXTURE, finished_at=time.time())
    planned.request = "原始需求"
    planned.scene = {"machine_type": "原始类型", "components": [], "dimensions": []}
    registry._tasks[planned.task_id] = planned

    # 建模后用户又发了一条消息，会话里最近的用户消息已经变了
    harness.db.messages.append({"id": 9, "session_id": sid, "role": "user", "content": "后来的新需求", "tool_calls": None, "created_at": "2026-12-03T00:00:00Z"})

    latest = registry.latest_plan_record(sid)
    assert latest is not None
    assert latest.request == "原始需求"
    assert latest.scene["machine_type"] == "原始类型"


def test_建模完成但某步失败时修复路由可以进入流程(harness: Harness) -> None:
    """回归：节点上某一步失败时任务状态仍是 COMPLETED，修复必须按步骤结果判断，不能因为状态不是 FAILED 就拒绝。

    节点未配置时流程会在读取节点前返回 503，说明已通过了状态判断。
    """
    sid = create_session(harness.client)
    steps = [
        {"index": 0, "tool": "cad_create_document", "state": "COMPLETED", "error": None, "job_id": "fc-000000000001"},
        {"index": 1, "tool": "cad_create_primitive", "state": "FAILED", "error": "boom", "job_id": "fc-000000000002"},
    ]
    task_id = _build_task(harness, sid, status=COMPLETED_STATUS, steps=steps, plan=PLAN_FIXTURE)

    response = harness.client.post(f"/api/sessions/{sid}/build/{task_id}/repair")

    assert response.status_code == 503
