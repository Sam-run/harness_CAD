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


# ---------------------------------------------------------------- 做不到的部分要先接受（复盘 P1）

CONFIRM_ALL = [
    {"component_id": "NoseCone", "name": "base_diameter", "value": 40},
    {"component_id": "FanBlade", "name": "rotor_diameter", "value": 130},
]


def _scene_with(**extra: Any) -> dict[str, Any]:
    scene = copy.deepcopy(SCENE)
    scene.update(extra)
    return scene


def _confirm_all(test_client: TestClient, sid: str, task: str) -> dict[str, Any]:
    response = test_client.post(f"/api/sessions/{sid}/analyze/{task}/dimensions", json={"confirmations": CONFIRM_ALL})
    assert response.status_code == 200
    return response.json()


def test_有限制且未接受时全部确认后不自动规划(client) -> None:
    test_client, db, registry, planner = client
    scene = _scene_with(limitations=["弯曲耳挂只能用方棒近似"])
    sid, task = _session_with_analysis(test_client, db, registry, scene)

    body = _confirm_all(test_client, sid, task)

    assert body["pending"] == 0
    assert body["planning"] is False
    assert body["reason"] == "limitations_not_accepted"
    assert planner.calls == 0


def test_有限制且未接受时手动规划返回409(client) -> None:
    test_client, db, registry, planner = client
    scene = _scene_with(limitations=["弯曲耳挂只能用方棒近似"])
    sid, task = _session_with_analysis(test_client, db, registry, scene)
    _confirm_all(test_client, sid, task)

    response = test_client.post(f"/api/sessions/{sid}/plan")

    assert response.status_code == 409
    assert "做不到" in response.json()["detail"]
    assert planner.calls == 0


def test_接受后可以规划_并在会话里留下含条目的系统消息(client) -> None:
    test_client, db, registry, _planner = client
    scene = _scene_with(limitations=["弯曲耳挂只能用方棒近似", "左右耳机不能镜像"])
    sid, task = _session_with_analysis(test_client, db, registry, scene)
    _confirm_all(test_client, sid, task)

    accepted = test_client.post(f"/api/sessions/{sid}/accept-limitations")
    plan = test_client.post(f"/api/sessions/{sid}/plan")

    assert accepted.status_code == 200
    assert accepted.json() == {"ok": True, "items": ["弯曲耳挂只能用方棒近似", "左右耳机不能镜像"]}
    assert plan.status_code == 202
    recorded = [m["content"] for m in db.messages if m["role"] == "system" and "已接受" in m["content"]]
    assert len(recorded) == 1
    assert "弯曲耳挂只能用方棒近似" in recorded[0] and "左右耳机不能镜像" in recorded[0]
    assert registry.get(task, sid).limitations_accepted is True


def test_重复接受只写一条系统消息(client) -> None:
    test_client, db, registry, _ = client
    sid, task = _session_with_analysis(test_client, db, registry, _scene_with(limitations=["x"]))
    _confirm_all(test_client, sid, task)

    for _ in range(3):
        test_client.post(f"/api/sessions/{sid}/accept-limitations")

    assert len([m for m in db.messages if m["role"] == "system" and "已接受" in m["content"]]) == 1


def test_没有限制时行为不变_接受接口直接返回空(client) -> None:
    test_client, db, registry, _planner = client
    sid, task = _session_with_analysis(test_client, db, registry, SCENE)

    body = _confirm_all(test_client, sid, task)
    accepted = test_client.post(f"/api/sessions/{sid}/accept-limitations")

    assert body["planning"] is True and body.get("reason") is None
    assert accepted.json() == {"ok": True, "items": []}
    assert not [m for m in db.messages if m["role"] == "system" and "已接受" in m["content"]]


def test_limitations为空但有other组件时同样要接受(client) -> None:
    test_client, db, registry, _planner = client
    scene = _scene_with(limitations=[])
    scene["components"] = [{"id": "NoseCone", "name": "进气锥", "geometry_type": "other"}, scene["components"][1]]
    sid, task = _session_with_analysis(test_client, db, registry, scene)

    body = _confirm_all(test_client, sid, task)
    accepted = test_client.post(f"/api/sessions/{sid}/accept-limitations").json()

    assert body["planning"] is False and body["reason"] == "limitations_not_accepted"
    assert len(accepted["items"]) == 1 and "进气锥" in accepted["items"][0]


def test_任务记录过期后靠系统消息仍算已接受(client) -> None:
    """分析任务只在内存里留一小时。过期后接受记录要从会话消息里认出来，旧会话不能因此永远进不了规划。"""
    test_client, db, registry, _planner = client
    sid, task = _session_with_analysis(test_client, db, registry, _scene_with(limitations=["x"]))
    _confirm_all(test_client, sid, task)
    test_client.post(f"/api/sessions/{sid}/accept-limitations")
    registry._tasks.pop(task)

    assert test_client.post(f"/api/sessions/{sid}/plan").status_code == 202


def test_新分析得到不同限制时旧的接受不算数(client) -> None:
    test_client, db, registry, _planner = client
    sid, task = _session_with_analysis(test_client, db, registry, _scene_with(limitations=["旧限制"]))
    _confirm_all(test_client, sid, task)
    test_client.post(f"/api/sessions/{sid}/accept-limitations")
    # 重新分析：新的 Scene 作为最新的助手消息，限制不同
    db.messages.append(
        {"id": 99, "session_id": sid, "role": "assistant", "content": json.dumps(_scene_with(limitations=["新限制"])), "tool_calls": None, "created_at": "2026-12-07T00:00:00Z"}
    )

    response = test_client.post(f"/api/sessions/{sid}/plan")

    assert response.status_code == 409


def test_没有分析结果时接受返回409(client) -> None:
    test_client, _db, _registry, _ = client
    sid = test_client.post("/api/sessions", json={"title": "t"}).json()["id"]

    assert test_client.post(f"/api/sessions/{sid}/accept-limitations").status_code == 409


def test_旧记录没有limitations_accepted字段时按未接受处理() -> None:
    from app.services.analysis_jobs import AnalysisTask

    old = AnalysisTask.from_dict({"task_id": "ana-aaaaaaaaaaaa", "session_id": "s", "kind": "analysis"})
    assert old.limitations_accepted is False
    assert AnalysisTask.from_dict(old.to_dict()).limitations_accepted is False
    old.limitations_accepted = True
    assert AnalysisTask.from_dict(old.to_dict()).limitations_accepted is True
