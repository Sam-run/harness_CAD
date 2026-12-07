"""导出等预览自评放行（复盘 P5）。

split_exports 是纯函数；构建流程用假节点和假自评替换，不访问 SSH、FreeCAD 或模型。
"""

from __future__ import annotations

import copy
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.api.build as build_api
from app.main import create_app
from app.services import repair_flow
from app.services.analysis_jobs import COMPLETED, AnalysisTask
from app.services.export_gate import split_exports
from tests.unit.test_api import FakeDb, FakeStorage, make_settings

DOC = "Doc"


def step(step_id: str, tool: str, **arguments: Any) -> dict[str, Any]:
    return {"step_id": step_id, "tool": tool, "arguments": {"document": DOC, **arguments}}


def plan_with(export_formats: list[str], *, extra: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "plan_id": "p",
        "steps": [
            step("s0", "cad_create_document"),
            step("s1", "cad_create_primitive", component_name="A"),
            step("s2", "cad_render_preview", views=["iso"]),
            step("s3", "cad_validate"),
            *(extra or []),
            step("s4", "cad_export", formats=export_formats),
        ],
    }


# ---------------------------------------------------------------- split_exports


def test_含交付格式和GLB的导出被拆成_查看用GLB_加_延后的交付格式() -> None:
    out, deferred = split_exports(plan_with(["FCStd", "STEP", "STL", "GLB"]))

    tools = [(s["step_id"], s["tool"], s["arguments"].get("formats")) for s in out["steps"]]
    assert tools[-2:] == [("s4_viewer", "cad_export", ["GLB"]), ("s4", "cad_export", ["FCStd", "STEP", "STL"])]
    assert deferred == [len(out["steps"]) - 1]


def test_只有GLB的导出不延后() -> None:
    out, deferred = split_exports(plan_with(["GLB"]))
    assert deferred == []
    assert out["steps"][-1]["arguments"]["formats"] == ["GLB"]


def test_没有GLB时不插入查看用步骤() -> None:
    out, deferred = split_exports(plan_with(["FCStd"]))
    assert len(out["steps"]) == 5 and deferred == [4]


def test_不改原计划() -> None:
    original = plan_with(["FCStd", "GLB"])
    snapshot = copy.deepcopy(original)
    split_exports(original)
    assert original == snapshot


def test_导出之后还有改几何的步骤时不延后() -> None:
    """导出排在最后一个改几何步骤之前，说明导出的本来就是中间状态；不动它，免得改变语义。"""
    plan = plan_with(["FCStd"])
    plan["steps"].append(step("s5", "cad_move_component", component_names=["A"], offset={"x": 1, "y": 0, "z": 0}))
    _, deferred = split_exports(plan)
    assert deferred == []


def test_查看用步骤的id不与已有步骤冲突() -> None:
    plan = plan_with(["FCStd", "GLB"], extra=[step("s4_viewer", "cad_validate")])
    out, _ = split_exports(plan)
    ids = [s["step_id"] for s in out["steps"]]
    assert len(ids) == len(set(ids))


# ---------------------------------------------------------------- 构建流程

DATA_ROOT = "/opt/freecad-node/data/freecad"
PREVIEW = f"{DATA_ROOT}/models/previews/iso.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


class FakeNode:
    """提交的步骤立即完成。记录每一批提交了哪些工具。"""

    def __init__(self) -> None:
        self.batches: list[list[str]] = []
        self.counter = 0

    async def submit(self, client: Any, data_root: str, steps: Any) -> tuple[str, list[dict[str, Any]]]:
        tools = [tool for tool, _ in steps]
        self.batches.append(tools)
        jobs = []
        for tool, _ in steps:
            self.counter += 1
            jobs.append({"job_id": f"fc-{self.counter:012x}", "tool": tool, "index": len(jobs)})
        return f"batch-{len(self.batches)}", jobs

    async def wait(self, client: Any, data_root: str, jobs: Any, on_queue: Any = None) -> dict[str, Any]:
        steps = []
        for job in jobs:
            result: dict[str, Any] = {}
            if job["tool"] == "cad_render_preview":
                result = {"files": [{"view": "iso", "path": PREVIEW}]}
            steps.append({"index": job["index"], "tool": job["tool"], "job_id": job["job_id"], "state": "COMPLETED", "error": None, "result": result})
        return {"ok": True, "steps": steps}

    async def read_file(self, client: Any, path: str) -> bytes:
        return PNG


class Review:
    """假自评：reviews 依次给出结论，用完后重复最后一个。calls 记录收到的原图数量和预览数量。"""

    def __init__(self, *outcomes: dict[str, Any] | Exception) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[int, int]] = []

    async def __call__(self, *, request: str, scene: Any, images: Any, settings: Any, references: Any = None) -> dict[str, Any]:
        self.calls.append((len(references or []), len(images)))
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return {"review": outcome, "views": [i.view for i in images], "attempts": 1}


PASS = {"matches": True, "confidence": 0.9, "observations": [], "issues": []}
FAIL = {"matches": False, "confidence": 0.9, "observations": [], "issues": [{"view": "all", "severity": "major", "description": "耳挂是方块"}]}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, Any, FakeNode, str]]:
    from app import main as app_main

    db = FakeDb()

    async def fake_pool_factory(dsn: str) -> FakeDb:
        return db

    async def fake_apply_schema(pool: Any) -> None:
        return None

    node = FakeNode()
    monkeypatch.setattr(app_main, "apply_schema", fake_apply_schema)
    monkeypatch.setattr(build_api, "_node_target", lambda settings: object())
    monkeypatch.setattr(build_api, "SshSandboxClient", lambda target: object())
    monkeypatch.setattr(build_api.node_jobs, "submit_steps", node.submit)
    monkeypatch.setattr(build_api.node_jobs, "read_file", node.read_file)
    monkeypatch.setattr(build_api, "_wait_for_jobs", node.wait)
    monkeypatch.setattr(build_api, "load_preview_images", _images)
    application = create_app(make_settings(database=True, llm=True), pool_factory=fake_pool_factory, storage_factory=lambda: FakeStorage())
    with TestClient(application) as client:
        sid = client.post("/api/sessions", json={"title": "t"}).json()["id"]
        application.state.analysis_tasks.add_completed(sid, "plan", plan_with(["FCStd", "STEP", "STL", "GLB"]))
        yield client, application, node, sid
        for handle in list(application.state.analysis_tasks._handles):
            handle.cancel()


async def _images(read: Any, data_root: str, files: Any, sniff: Any) -> list[Any]:
    from app.llm.agents import ImageInput

    return [ImageInput(media_type="image/png", data=PNG, view=f["view"]) for f in files]


def settle(client: TestClient, sid: str, task_id: str, *, until: Any, tries: int = 300) -> dict[str, Any]:
    body: dict[str, Any] = {}
    for _ in range(tries):
        body = client.get(f"/api/sessions/{sid}/build/{task_id}").json()
        if until(body):
            return body
        time.sleep(0.01)
    raise AssertionError(body)


def build(client: TestClient, sid: str) -> str:
    response = client.post(f"/api/sessions/{sid}/build")
    assert response.status_code == 202, response.text
    return response.json()["task_id"]


def test_建模后自评通过_自动提交第二批导出(env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _application, node, sid = env
    review = Review(PASS)
    monkeypatch.setattr(repair_flow, "review_preview", None, raising=False)
    monkeypatch.setattr(build_api.repair_flow, "review", review)

    task = build(client, sid)
    body = settle(client, sid, task, until=lambda b: b["status"] == "completed" and b.get("exported") is True and not b["reviewing"])

    assert body["gate"] == "passed" and body["ok"] is True
    # 第一批没有交付格式；第二批只有导出
    assert node.batches[0][-1] == "cad_export" and len(node.batches) == 2
    assert node.batches[1] == ["cad_export"]
    assert body["plan"]["steps"][-2]["arguments"]["formats"] == ["GLB"]
    assert [s["tool"] for s in body["steps"]].count("cad_export") == 2
    assert [s["index"] for s in body["steps"]] == list(range(len(body["steps"])))


def test_自评不通过时不导出_等用户决定(env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _application, node, sid = env
    monkeypatch.setattr(build_api.repair_flow, "review", Review(FAIL))

    task = build(client, sid)
    body = settle(client, sid, task, until=lambda b: b["status"] == "completed" and not b["reviewing"] and b["gate"] == "blocked")

    assert body["exported"] is False
    assert len(node.batches) == 1
    assert body["review"]["issues"][0]["severity"] == "major"
    # 导出接口在闸门关闭时返回 409
    blocked = client.post(f"/api/sessions/{sid}/build/{task}/export")
    assert blocked.status_code == 409 and "自评" in blocked.json()["detail"]
    assert len(node.batches) == 1


def test_用户接受现状后触发导出(env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _application, node, sid = env
    monkeypatch.setattr(build_api.repair_flow, "review", Review(FAIL))
    task = build(client, sid)
    settle(client, sid, task, until=lambda b: b["status"] == "completed" and b["gate"] == "blocked" and not b["reviewing"])

    decided = client.post(f"/api/sessions/{sid}/build/{task}/review-decision", json={"decision": "accepted"})
    body = settle(client, sid, task, until=lambda b: b["exported"] is True)

    assert decided.json()["gate"] == "accepted"
    assert body["gate"] == "accepted" and len(node.batches) == 2


def test_自评调用失败时不放行_给出原因_跳过后才导出(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.llm.errors import LLMError

    client, _application, node, sid = env
    monkeypatch.setattr(build_api.repair_flow, "review", Review(LLMError("Kimi 调用失败")))
    task = build(client, sid)
    body = settle(client, sid, task, until=lambda b: b["status"] == "completed" and not b["reviewing"] and b["review_error"])

    assert body["gate"] == "not_reviewed" and body["exported"] is False
    assert "Kimi" in body["review_error"] and len(node.batches) == 1
    assert client.post(f"/api/sessions/{sid}/build/{task}/export").status_code == 409

    client.post(f"/api/sessions/{sid}/build/{task}/review-decision", json={"decision": "skipped"})
    assert settle(client, sid, task, until=lambda b: b["exported"] is True)["gate"] == "skipped"


def test_自评收到原图在前_预览在后(env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _application, _node, sid = env
    review = Review(PASS)
    monkeypatch.setattr(build_api.repair_flow, "review", review)
    storage_reads: list[str] = []

    async def fake_refs(repo: Any, storage: Any, session_id: str) -> list[Any]:
        from app.llm.agents import ImageInput

        storage_reads.append(session_id)
        return [ImageInput(media_type="image/png", data=PNG)]

    monkeypatch.setattr(build_api, "reference_images", fake_refs)
    task = build(client, sid)
    settle(client, sid, task, until=lambda b: b.get("exported") is True)

    assert review.calls == [(1, 1)] and storage_reads == [sid]


def test_第一批失败时不提交第二批_也不自评(env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _application, node, sid = env
    review = Review(PASS)
    monkeypatch.setattr(build_api.repair_flow, "review", review)

    async def failing(client_: Any, data_root: str, jobs: Any, on_queue: Any = None) -> dict[str, Any]:
        steps = [{"index": j["index"], "tool": j["tool"], "job_id": j["job_id"], "state": "FAILED" if j["index"] == 1 else "CANCELLED", "error": "boom", "result": None} for j in jobs]
        return {"ok": False, "steps": steps}

    monkeypatch.setattr(build_api, "_wait_for_jobs", failing)
    task = build(client, sid)
    body = settle(client, sid, task, until=lambda b: b["status"] == "completed")
    time.sleep(0.1)

    assert body["ok"] is False and len(node.batches) == 1 and review.calls == []


def test_导出失败时记录原因_可以重试(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.sandbox.client import KIND_SANDBOX, SandboxError

    client, _application, node, sid = env
    monkeypatch.setattr(build_api.repair_flow, "review", Review(PASS))
    real_submit = node.submit
    attempts = {"n": 0}

    async def flaky(client_: Any, data_root: str, steps: Any) -> tuple[str, list[dict[str, Any]]]:
        if len(node.batches) >= 1:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise SandboxError("ssh down", kind=KIND_SANDBOX)
        return await real_submit(client_, data_root, steps)

    monkeypatch.setattr(build_api.node_jobs, "submit_steps", flaky)
    task = build(client, sid)
    body = settle(client, sid, task, until=lambda b: b["status"] == "completed" and b["export_error"])

    assert body["exported"] is False and body["gate"] == "passed"
    assert client.post(f"/api/sessions/{sid}/build/{task}/export").status_code == 202
    assert settle(client, sid, task, until=lambda b: b["exported"] is True)["export_error"] is None


def test_旧任务没有导出等待标记_按已导出处理(env) -> None:
    client, application, _node, sid = env
    registry = application.state.analysis_tasks
    record = AnalysisTask(task_id="build-0123456789ab", session_id=sid, kind="build", status=COMPLETED, finished_at=time.time())
    record.result = {"ok": True, "steps": [{"index": 0, "tool": "cad_export", "state": "COMPLETED"}]}
    record.plan = plan_with(["FCStd"])
    registry._tasks[record.task_id] = record

    body = client.get(f"/api/sessions/{sid}/build/{record.task_id}").json()

    assert body["exported"] is True and body["gate"] == "not_reviewed"
    assert client.post(f"/api/sessions/{sid}/build/{record.task_id}/export").json()["ok"] is True
    assert AnalysisTask.from_dict(record.to_dict()).pending_export is None
    assert AnalysisTask.from_dict({"task_id": "build-0123456789ab", "session_id": sid, "kind": "build"}).pending_export is None


def test_待导出的位置随任务保存和恢复() -> None:
    record = AnalysisTask(task_id="build-0123456789ab", session_id="s", kind="build")
    record.pending_export = 7
    assert AnalysisTask.from_dict(record.to_dict()).pending_export == 7
