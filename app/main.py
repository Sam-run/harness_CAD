"""FastAPI application factory.

Run with: uv run uvicorn app.main:create_app --factory
"""

from __future__ import annotations

from fastapi import FastAPI


def create_app() -> FastAPI:
    """Build the FastAPI app. Only the health check is registered for now."""
    app = FastAPI(title="AI CAD", version="0.1.0")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
