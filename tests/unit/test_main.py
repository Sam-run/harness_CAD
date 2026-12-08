"""Tests for the app factory."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app


def test_healthz_returns_ok() -> None:
    client = TestClient(create_app())

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_only_agreed_routes_are_registered() -> None:
    """检查全部路由，包括 include_router 挂载的路由（它们不以 APIRoute 直接出现在 app.routes 里）。

    OpenAPI 路径覆盖所有已注册的 HTTP 路由。这里只允许 /healthz 和 docs/web-migration.md 6.1 中
    已经实现的会话、附件、分析路由，以及对话式建模的 messages、turns、versions 路由（docs/agent-chat-redesign.md 4.5）。沙箱路由不能出现在这里。
    """
    app = create_app()
    operations = {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    }

    assert operations == {
        ("GET", "/healthz"),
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
