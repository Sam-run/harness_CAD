"""尺寸写回路由：POST /api/sessions/{id}/analyze/{task_id}/dimensions。

覆盖三个分支：写回后仍有待确认项（不规划）、全部清零（自动规划）、校验失败（不改 Scene）。
规划使用假的 create_plan，不访问模型、数据库或 FreeCAD 节点。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api import analysis, build
from app.config import Settings
from app.main import create_app
from app.services.analysis_jobs import AnalysisTaskRegistry
from tests.unit.test_api import FakeDb, FakeStorage, make_settings

SCENE = {
    "machine_type": "fan",
    "components": [{"id": "NoseCone", "name": "进气锥"}, {"id": "FanBlade", "name": "风扇叶片"}],
    "dimensions": [
        {"component_id": "NoseCone", "name": "base_diameter", "unit": "mm", "value": 40, "source": "estimated", "confidence": 0.5},
        {"component_id": "FanBlade", "name": "rotor_diameter", "unit": "mm", "value": 130, "source": "estimated", "confidence": 0.5},
        {"component_id": "assembly", "name": "fan_diameter", "unit": "mm", "value": 140, "source": "given", "confidence": 1},
    ],
    "relations": [],
    "notes": [],
}


class _FakePlanner:
    """假的规划函数：记录调用，返回一个固定的 plan 输出。"""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, *, scene: dict[str, Any], request: str, settings: Settings) -> Any:
        self.calls += 1

        return SimpleNamespace(value={"steps": [], "document": "TestDoc"})


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, FakeDb, AnalysisTaskRegistry, _FakePlanner]]:
    from app import main as app_main

    async def fake_pool_factory(dsn: str) -> FakeDb:
        return db

    async def fake_apply_schema(pool: Any) -> None:
        return None

    db = FakeDb()
    monkeypatch.setattr(app_main, "apply_schema", fake_apply_schema)
    application = create_app(
        make_settings(database=True, llm=True),
        pool_factory=fake_pool_factory,
        storage_factory=lambda: FakeStorage(),
    )
    planner = _FakePlanner()
    application.dependency_overrides[analysis.get_analyzer] = lambda: None
    monkeypatch.setattr(build, "create_plan", planner)
    with TestClient(application) as test_client:
        registry: AnalysisTaskRegistry = application.state.analysis_tasks
        yield test_client, db, registry, planner


def _session_with_analysis(client: TestClient, db: FakeDb, registry: AnalysisTaskRegistry, scene: dict[str, Any]) -> tuple[str, str]:
    """建会话，写入一条分析结果（助手消息）和一条已完成的分析任务。返回 (session_id, task_id)。"""
    sid = client.post("/api/sessions", json={"title": "t"}).json()["id"]
    record = registry.add_completed(sid, "analysis", copy.deepcopy(scene))
    return sid, record.task_id


def test_写回后仍有待确认项时不自动规划(client) -> None:
    test_client, db, registry, planner = client
    sid, task = _session_with_analysis(test_client, db, registry, SCENE)
    response = test_client.post(
        f"/api/sessions/{sid}/analyze/{task}/dimensions",
        json={"confirmations": [{"component_id": "NoseCone", "name": "base_diameter", "value": 40}]},
    )
    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is True
    assert body["pending"] == 1
    assert body["planning"] is False
    assert planner.calls == 0


def test_全部确认后自动开始规划(client) -> None:
    test_client, db, registry, _planner = client
    sid, task = _session_with_analysis(test_client, db, registry, SCENE)
    response = test_client.post(
        f"/api/sessions/{sid}/analyze/{task}/dimensions",
        json={
            "confirmations": [
                {"component_id": "NoseCone", "name": "base_diameter", "value": 40},
                {"component_id": "FanBlade", "name": "rotor_diameter", "value": 130},
            ]
        },
    )
    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is True
    assert body["pending"] == 0
    assert body["planning"] is True
    assert body["task_id"].startswith("plan-")


def test_写回的值作为助手消息保存_并记录系统消息(client) -> None:
    test_client, db, registry, _ = client
    sid, task = _session_with_analysis(test_client, db, registry, SCENE)
    test_client.post(
        f"/api/sessions/{sid}/analyze/{task}/dimensions",
        json={"confirmations": [{"component_id": "NoseCone", "name": "base_diameter", "value": 45}]},
    )
    assistant = [m for m in db.messages if m["role"] == "assistant"]
    system = [m for m in db.messages if m["role"] == "system"]
    assert assistant, "写回后应新增一条助手消息"
    saved = json.loads(assistant[-1]["content"])
    nose = next(d for d in saved["dimensions"] if d["component_id"] == "NoseCone" and d["name"] == "base_diameter")
    assert nose["value"] == 45
    assert nose["source"] == "user_input"
    assert system and "1 项尺寸" in system[-1]["content"]


def test_校验失败时返回错误且不改动_scene(client) -> None:
    test_client, db, registry, planner = client
    sid, task = _session_with_analysis(test_client, db, registry, SCENE)
    before = copy.deepcopy(registry.get(task, sid).result)
    response = test_client.post(
        f"/api/sessions/{sid}/analyze/{task}/dimensions",
        json={"confirmations": [{"component_id": "NoseCone", "name": "not_a_dimension", "value": 5}]},
    )
    body = response.json()
    assert response.status_code == 200
    assert body["ok"] is False
    assert body["errors"]
    assert registry.get(task, sid).result == before
    assert planner.calls == 0
    assert not [m for m in db.messages if m["role"] == "assistant"]


def test_未知任务返回404(client) -> None:
    test_client, _db, _registry, _ = client
    sid = test_client.post("/api/sessions", json={"title": "t"}).json()["id"]
    response = test_client.post(
        f"/api/sessions/{sid}/analyze/ana-aaaaaaaaaaaa/dimensions",
        json={"confirmations": [{"component_id": "NoseCone", "name": "base_diameter", "value": 40}]},
    )
    assert response.status_code == 404


def test_不能用其他会话的任务写回(client) -> None:
    """任务属于会话 A，用会话 B 访问时视为不存在（404），与 GET 分析结果的行为一致。"""
    test_client, db, registry, _ = client
    _sid_a, task = _session_with_analysis(test_client, db, registry, SCENE)
    sid_b = test_client.post("/api/sessions", json={"title": "b"}).json()["id"]
    response = test_client.post(
        f"/api/sessions/{sid_b}/analyze/{task}/dimensions",
        json={"confirmations": [{"component_id": "NoseCone", "name": "base_diameter", "value": 40}]},
    )
    assert response.status_code == 404


def test_空确认列表返回422(client) -> None:
    test_client, db, registry, _ = client
    sid, task = _session_with_analysis(test_client, db, registry, SCENE)
    response = test_client.post(f"/api/sessions/{sid}/analyze/{task}/dimensions", json={"confirmations": []})
    assert response.status_code == 422
