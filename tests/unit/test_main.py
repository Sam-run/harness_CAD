"""Tests for the app factory."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app


def test_healthz_returns_ok() -> None:
    client = TestClient(create_app())

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_only_healthz_is_registered() -> None:
    app = create_app()
    paths = {route.path for route in app.routes if hasattr(route, "methods")}

    assert "/healthz" in paths
    assert not any(path.startswith("/api") for path in paths)
