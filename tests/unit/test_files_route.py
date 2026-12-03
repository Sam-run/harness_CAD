"""建模结果文件路由：GET /api/sessions/{id}/build/{task_id}/files/{fmt}。

覆盖：格式白名单、只读导出清单里的文件、路径越界被拒绝、节点文件不存在返回 404。
节点读取用假函数替换，不访问 SSH。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.api.files as files_api
from app.main import create_app
from app.sandbox.client import KIND_NOT_FOUND, SandboxError
from app.services.analysis_jobs import COMPLETED, AnalysisTask
from tests.unit.test_api import FakeDb, FakeStorage, make_settings

DATA_ROOT = "/opt/freecad-node/data/freecad"
TASK = "build-aaaaaaaaaaaa"
GLB_PATH = f"{DATA_ROOT}/models/exports/Part.glb"


def _steps(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"index": 0, "tool": "cad_export", "state": "COMPLETED", "result": {"files": files}}]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, FakeDb, dict[str, bytes], list[str]]]:
    from app import main as app_main

    async def fake_pool_factory(dsn: str) -> FakeDb:
        return db

    async def fake_apply_schema(pool: Any) -> None:
        return None

    db = FakeDb()
    # 节点上的文件内容，以及读取时收到的路径（用来确认路由没有读到其他文件）
    nodefs: dict[str, bytes] = {GLB_PATH: b"glTF-bytes"}
    read_paths: list[str] = []

    async def fake_read(client: Any, path: str) -> bytes:
        read_paths.append(path)
        if path not in nodefs:
            raise SandboxError(f"read failed: {path} not found", kind=KIND_NOT_FOUND)
        return nodefs[path]

    monkeypatch.setattr(app_main, "apply_schema", fake_apply_schema)
    monkeypatch.setattr(files_api.node_jobs, "read_file", fake_read)
    monkeypatch.setattr(files_api, "node_target", lambda settings: object())
    # 不构造真实的 SSH 客户端：读取已由 fake_read 替换，客户端只作为占位参数传入。
    monkeypatch.setattr(files_api, "SshSandboxClient", lambda target: object())
    application = create_app(
        make_settings(database=True, llm=True),
        pool_factory=fake_pool_factory,
        storage_factory=lambda: FakeStorage(),
    )
    with TestClient(application) as test_client:
        registry = application.state.analysis_tasks
        yield test_client, db, nodefs, read_paths
        registry._tasks.clear()


def _build_task(application_registry: Any, sid: str, files: list[dict[str, Any]]) -> None:
    record = AnalysisTask(task_id=TASK, session_id=sid, kind="build", status=COMPLETED)
    record.result = {"ok": True, "steps": _steps(files)}
    application_registry._tasks[TASK] = record


def _session(test_client: TestClient) -> str:
    return test_client.post("/api/sessions", json={"title": "f"}).json()["id"]


def test_返回导出清单里的_glb_文件(client) -> None:
    test_client, _db, _nodefs, read_paths = client
    sid = _session(test_client)
    registry = test_client.app.state.analysis_tasks
    _build_task(registry, sid, [{"format": "GLB", "path": GLB_PATH, "bytes": 11}])
    response = test_client.get(f"/api/sessions/{sid}/build/{TASK}/files/GLB")
    assert response.status_code == 200
    assert response.content == b"glTF-bytes"
    assert response.headers["content-type"] == "model/gltf-binary"
    assert read_paths == [GLB_PATH]


def test_格式不在白名单返回422(client) -> None:
    test_client, _db, _nodefs, read_paths = client
    sid = _session(test_client)
    response = test_client.get(f"/api/sessions/{sid}/build/{TASK}/files/exe")
    assert response.status_code == 422
    assert read_paths == []


def test_本次没有导出该格式返回404(client) -> None:
    test_client, _db, _nodefs, read_paths = client
    sid = _session(test_client)
    registry = test_client.app.state.analysis_tasks
    _build_task(registry, sid, [{"format": "GLB", "path": GLB_PATH, "bytes": 11}])
    response = test_client.get(f"/api/sessions/{sid}/build/{TASK}/files/STL")
    assert response.status_code == 404
    assert read_paths == []


@pytest.mark.parametrize(
    "bad_path",
    [
        "/etc/passwd",
        f"{DATA_ROOT}/../../../etc/shadow.glb",
        f"{DATA_ROOT}/jobs/queue/x.glb",
        f"{DATA_ROOT}/models/exports/Part.exe",
        "relative/Part.glb",
    ],
)
def test_越界或错误扩展名的导出记录不会被读取(client, bad_path: str) -> None:
    """清单里的路径不合法时，这个文件被忽略，视为没有导出，不读节点。"""
    test_client, _db, _nodefs, read_paths = client
    sid = _session(test_client)
    registry = test_client.app.state.analysis_tasks
    _build_task(registry, sid, [{"format": "GLB", "path": bad_path, "bytes": 1}])
    response = test_client.get(f"/api/sessions/{sid}/build/{TASK}/files/GLB")
    assert response.status_code == 404
    assert read_paths == []


def test_节点上文件已清理返回404(client) -> None:
    test_client, _db, _nodefs, read_paths = client
    sid = _session(test_client)
    registry = test_client.app.state.analysis_tasks
    missing = f"{DATA_ROOT}/models/exports/Gone.glb"
    _build_task(registry, sid, [{"format": "GLB", "path": missing, "bytes": 1}])
    response = test_client.get(f"/api/sessions/{sid}/build/{TASK}/files/GLB")
    assert response.status_code == 404
    assert read_paths == [missing]


def test_不能读取其他会话的建模文件(client) -> None:
    test_client, _db, _nodefs, read_paths = client
    sid_a = _session(test_client)
    sid_b = _session(test_client)
    registry = test_client.app.state.analysis_tasks
    _build_task(registry, sid_a, [{"format": "GLB", "path": GLB_PATH, "bytes": 11}])
    response = test_client.get(f"/api/sessions/{sid_b}/build/{TASK}/files/GLB")
    assert response.status_code == 404
    assert read_paths == []
