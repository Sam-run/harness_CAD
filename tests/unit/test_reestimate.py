"""任务 B：基于整体包络（长宽高）重新估算待确认的尺寸。

分四层：校验函数 check_estimates、合并函数 apply_estimates、LLM 调用 reestimate_scene、HTTP 路由。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api import analysis
from app.contracts import (
    apply_estimates,
    check_estimates,
    pending_confirmations,
    scene_envelope,
)
from app.contracts.checks import ENVELOPE_NAMES, check_scene
from app.llm.agents import reestimate_scene
from app.llm.errors import LLMError
from app.main import create_app
from app.services.analysis_jobs import AnalysisTaskRegistry
from tests.unit.test_api import FakeDb, FakeStorage
from tests.unit.test_api import make_settings as make_api_settings
from tests.unit.test_llm import FakeGateway, gateway_for, make_settings, ok, run, sleeps  # noqa: F401


def dim(component_id: str, name: str, value: float, source: str, unit: str = "mm", confidence: float = 0.3) -> dict[str, Any]:
    return {"component_id": component_id, "name": name, "value": value, "unit": unit, "source": source, "confidence": confidence}


def make_scene() -> dict[str, Any]:
    """会话 B 的缩小版：滚筒比外壳还长，外壳高度没给。"""
    return {
        "machine_type": "umbrella_gutter",
        "components": [
            {"id": "Housing", "name": "卷收机构外壳", "geometry_type": "box"},
            {"id": "Roller", "name": "卷收滚筒", "geometry_type": "cylinder"},
        ],
        "dimensions": [
            dim("Housing", "length", 180, "estimated"),
            dim("Housing", "height", 0, "unknown", confidence=0),
            dim("Roller", "length", 145, "estimated"),
            dim("Roller", "diameter", 0, "unknown", confidence=0),
            dim("Roller", "count", 1, "image_label", unit="count", confidence=1),
        ],
        "relations": [],
        "assumptions": ["图为专利附图，没有标注"],
        "unknowns": [],
    }


ENVELOPE = {"length": 420, "width": 90, "height": 50}


def estimate_body(*items: tuple[str, str, float], notes: list[str] | None = None) -> dict[str, Any]:
    return {
        "estimates": [{"component_id": c, "name": n, "value": v, "confidence": 0.4} for c, n, v in items],
        "notes": notes or [],
    }


GOOD = estimate_body(("Housing", "length", 400), ("Housing", "height", 45), ("Roller", "length", 40), ("Roller", "diameter", 30))


# ---------------------------------------------------------------- check_estimates


def test_合法估算通过并四舍五入到一位小数() -> None:
    targets = pending_confirmations(make_scene())
    body = estimate_body(("Housing", "length", 400.04), ("Housing", "height", 45), ("Roller", "length", 40), ("Roller", "diameter", 30))
    result = check_estimates(body, targets, ENVELOPE)
    assert result["errors"] == []
    assert result["result"]["estimates"][0]["value"] == 400.0


def test_不在待估算列表里的尺寸被拒绝() -> None:
    targets = pending_confirmations(make_scene())
    body = estimate_body(("Housing", "length", 400), ("Roller", "count", 3), ("Ghost", "x", 5))
    errors = check_estimates(body, targets, None, lenient=True)["errors"]
    assert any("Roller.count" in e for e in errors)
    assert any("Ghost.x" in e for e in errors)


def test_重复和非数值和不合理的值被拒绝() -> None:
    targets = pending_confirmations(make_scene())
    body = estimate_body(("Housing", "length", 400), ("Housing", "length", 300), ("Housing", "height", -3))
    body["estimates"].append({"component_id": "Roller", "name": "length", "value": "很长", "confidence": 0.5})
    errors = check_estimates(body, targets, None, lenient=True)["errors"]
    assert any("重复" in e for e in errors)
    assert any("不合理" in e for e in errors)
    assert any("Roller.length 的 value 必须是数字" in e for e in errors)


def test_置信度必须在零到一之间() -> None:
    targets = pending_confirmations(make_scene())
    body = estimate_body(("Housing", "length", 400))
    body["estimates"][0]["confidence"] = 1.5
    assert any("confidence" in e for e in check_estimates(body, targets, None, lenient=True)["errors"])


def test_严格模式要求覆盖全部待估算项() -> None:
    targets = pending_confirmations(make_scene())
    body = estimate_body(("Housing", "length", 400))
    strict = check_estimates(body, targets, None)
    assert any("还有 3 项没有估算" in e for e in strict["errors"])
    assert check_estimates(body, targets, None, lenient=True)["errors"] == []


def test_严格模式下部件超过包络最大边时报错() -> None:
    targets = pending_confirmations(make_scene())
    body = estimate_body(("Housing", "length", 500), ("Housing", "height", 45), ("Roller", "length", 40), ("Roller", "diameter", 30))
    errors = check_estimates(body, targets, ENVELOPE)["errors"]
    assert any("Housing.length = 500 mm" in e and "420" in e for e in errors)
    assert check_estimates(body, targets, ENVELOPE, lenient=True)["errors"] == []


def test_包络没给全三项时不做超界检查() -> None:
    targets = pending_confirmations(make_scene())
    body = estimate_body(("Housing", "length", 5000), ("Housing", "height", 45), ("Roller", "length", 40), ("Roller", "diameter", 30))
    assert check_estimates(body, targets, {"length": 420})["errors"] == []


def test_包络在五个百分点内的余量被允许() -> None:
    targets = pending_confirmations(make_scene())
    body = estimate_body(("Housing", "length", 440), ("Housing", "height", 45), ("Roller", "length", 40), ("Roller", "diameter", 30))
    assert check_estimates(body, targets, ENVELOPE)["errors"] == []


def test_输出结构不对时直接报错() -> None:
    assert check_estimates([], [], None)["errors"]
    assert check_estimates({"estimates": "x"}, [], None)["errors"]


def test_说明最多保留三条且丢掉空串() -> None:
    targets = pending_confirmations(make_scene())
    body = copy.deepcopy(GOOD)
    body["notes"] = ["a", "", "  ", "b", "c", "d"]
    assert check_estimates(body, targets, None)["result"]["notes"] == ["a", "b", "c"]


# ---------------------------------------------------------------- apply_estimates


def test_合并只改待确认的尺寸并记录包络() -> None:
    scene = make_scene()
    out = apply_estimates(scene, GOOD["estimates"], ENVELOPE, ["滚筒按外壳高度估算"])
    merged = out["scene"]
    by_key = {(d["component_id"], d["name"]): d for d in merged["dimensions"]}
    assert out["applied"] == 4
    assert by_key[("Housing", "height")]["value"] == 45
    assert by_key[("Housing", "height")]["source"] == "estimated"
    assert by_key[("Roller", "count")]["source"] == "image_label"
    for axis, name in ENVELOPE_NAMES.items():
        assert by_key[("assembly", name)]["value"] == ENVELOPE[axis]
        assert by_key[("assembly", name)]["source"] == "user_input"
    assert scene["dimensions"][1]["source"] == "unknown", "原对象不能被改动"
    assert check_scene(merged)["errors"] == []


def test_估算期间用户已确认的尺寸不会被覆盖() -> None:
    scene = make_scene()
    scene["dimensions"][2].update(value=38, source="user_input", confidence=1)
    out = apply_estimates(scene, GOOD["estimates"], None)
    roller_len = next(d for d in out["scene"]["dimensions"] if (d["component_id"], d["name"]) == ("Roller", "length"))
    assert roller_len["value"] == 38
    assert out["applied"] == 3


def test_重复重估时包络说明只保留最新一条() -> None:
    scene = make_scene()
    first = apply_estimates(scene, GOOD["estimates"], {"length": 420, "width": 90, "height": 50})["scene"]
    second = apply_estimates(first, [], {"height": 60})["scene"]
    notes = [a for a in second["assumptions"] if a.startswith("整体包络由用户给定")]
    assert len(notes) == 1
    assert "总高（沿 Z）60 mm" in notes[0]
    assert "总长（沿 X）420 mm" in notes[0], "没有重新给的轴沿用上一次的值"


def test_scene_envelope只读已确定的包络() -> None:
    scene = apply_estimates(make_scene(), GOOD["estimates"], {"length": 420, "height": 50})["scene"]
    assert scene_envelope(scene) == {"length": 420, "height": 50}
    scene["dimensions"][-1]["source"] = "estimated"
    assert scene_envelope(scene) == {"length": 420}


def test_包络尺寸不会成为规划的外径期望() -> None:
    from app.contracts.checks import OUTER_DIAMETER_NAMES

    assert not set(ENVELOPE_NAMES.values()) & set(OUTER_DIAMETER_NAMES)


# ---------------------------------------------------------------- reestimate_scene


def _targets() -> list[dict[str, Any]]:
    return pending_confirmations(make_scene())


def test_重估把包络和已确定尺寸写进提示(gateway_for, sleeps):  # noqa: F811
    gateway = FakeGateway(ok(json.dumps(GOOD)))
    gateway_for(gateway)
    result = run(
        reestimate_scene(scene=make_scene(), request="做一个接水装置", targets=_targets(), envelope=ENVELOPE, settings=make_settings())
    )
    assert result.attempts == 1
    sent = json.dumps(gateway.bodies()[0]["messages"], ensure_ascii=False)
    assert "总长（沿 X 轴）：420 mm" in sent
    assert "Roller.count = 1 count（image_label）" in sent
    assert "Housing.height（卷收机构外壳，单位 mm）：之前没有给出" in sent
    assert "Roller.length（卷收滚筒，单位 mm）：之前的估算 145" in sent


def test_重估没给包络时提示按图和常识(gateway_for, sleeps):  # noqa: F811
    gateway = FakeGateway(ok(json.dumps(GOOD)))
    gateway_for(gateway)
    run(reestimate_scene(scene=make_scene(), request="x", targets=_targets(), settings=make_settings()))
    assert "用户没有给整体包络" in json.dumps(gateway.bodies()[0]["messages"], ensure_ascii=False)


def test_漏估时重试并采用第二次(gateway_for, sleeps):  # noqa: F811
    partial = estimate_body(("Housing", "length", 400))
    gateway = FakeGateway(ok(json.dumps(partial)), ok(json.dumps(GOOD)))
    gateway_for(gateway)
    result = run(reestimate_scene(scene=make_scene(), request="x", targets=_targets(), envelope=ENVELOPE, settings=make_settings()))
    assert result.attempts == 2
    assert len(result.value["estimates"]) == 4
    assert "还有 3 项没有估算" in json.dumps(gateway.bodies()[1]["messages"], ensure_ascii=False)


def test_两次都漏估时最后一次放行(gateway_for, sleeps):  # noqa: F811
    partial = estimate_body(("Housing", "length", 400))
    gateway_for(FakeGateway(ok(json.dumps(partial)), ok(json.dumps(partial))))
    result = run(reestimate_scene(scene=make_scene(), request="x", targets=_targets(), envelope=ENVELOPE, settings=make_settings()))
    assert result.attempts == 2
    assert len(result.value["estimates"]) == 1


def test_硬错误不会被放行(gateway_for, sleeps):  # noqa: F811
    bad = estimate_body(("Ghost", "x", 5))
    gateway_for(FakeGateway(ok(json.dumps(bad)), ok(json.dumps(bad))))
    with pytest.raises(LLMError, match="没有通过校验"):
        run(reestimate_scene(scene=make_scene(), request="x", targets=_targets(), settings=make_settings()))


def test_没有待估算项时直接报错():
    with pytest.raises(LLMError, match="没有需要估算"):
        run(reestimate_scene(scene=make_scene(), request="x", targets=[], settings=make_settings()))


# ---------------------------------------------------------------- 路由


class _FakeEstimator:
    def __init__(self, body: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.body = body if body is not None else GOOD
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        # 像真实模型一样只回答被问到的项
        asked = {(t["component_id"], t["name"]) for t in kwargs["targets"]}
        answer = {
            "estimates": [e for e in self.body["estimates"] if (e["component_id"], e["name"]) in asked],
            "notes": self.body["notes"],
        }
        return SimpleNamespace(
            value=check_estimates(answer, kwargs["targets"], None, lenient=True)["result"],
            attempts=1,
            input_tokens=10,
            output_tokens=5,
        )


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, FakeDb, AnalysisTaskRegistry, _FakeEstimator, FakeStorage]]:
    from app import main as app_main

    db = FakeDb()
    storage = FakeStorage()

    async def fake_pool_factory(dsn: str) -> FakeDb:
        return db

    async def fake_apply_schema(pool: Any) -> None:
        return None

    monkeypatch.setattr(app_main, "apply_schema", fake_apply_schema)
    application = create_app(make_api_settings(database=True, llm=True), pool_factory=fake_pool_factory, storage_factory=lambda: storage)
    application.dependency_overrides[analysis.get_analyzer] = lambda: None
    estimator = _FakeEstimator()
    monkeypatch.setattr(analysis, "reestimate_scene", estimator)
    with TestClient(application) as client:
        yield client, db, application.state.analysis_tasks, estimator, storage


def _session(client: TestClient, db: FakeDb, registry: AnalysisTaskRegistry, scene: dict[str, Any] | None = None) -> tuple[str, str]:
    sid = client.post("/api/sessions", json={"title": "t"}).json()["id"]
    db.messages.append(
        {"id": 900, "session_id": sid, "role": "user", "content": "做一个接水装置", "tool_calls": None, "attachment_ids": None, "created_at": None}
    )
    record = registry.add_completed(sid, "analysis", copy.deepcopy(scene or make_scene()))
    return sid, record.task_id


def _wait(client: TestClient, sid: str, task_id: str) -> dict[str, Any]:
    import time

    for _ in range(200):
        body = client.get(f"/api/sessions/{sid}/analyze/{task_id}").json()
        if body["status"] != "running":
            return body
        time.sleep(0.01)
    raise AssertionError("重估任务未在时限内结束")


def test_重估成功后返回合并后的scene并写入消息(api) -> None:
    client, db, registry, estimator, _ = api
    sid, task = _session(client, db, registry)
    submit = client.post(f"/api/sessions/{sid}/analyze/{task}/reestimate", json={"envelope": ENVELOPE})
    assert submit.status_code == 202
    new_task = submit.json()["task_id"]
    assert new_task != task and new_task.startswith("ana-")

    done = _wait(client, sid, new_task)
    assert done["status"] == "completed", done
    scene = done["result"]
    assert pending_confirmations(scene) == [p for p in pending_confirmations(scene) if p["source"] == "estimated"]
    assert not [p for p in pending_confirmations(scene) if p["source"] == "unknown"]
    assert scene_envelope(scene) == ENVELOPE
    assert done["stats"]["reestimated"] == 4

    call = estimator.calls[0]
    assert call["envelope"] == ENVELOPE
    assert {(t["component_id"], t["name"]) for t in call["targets"]} == {
        ("Housing", "length"), ("Housing", "height"), ("Roller", "length"), ("Roller", "diameter")
    }
    assert call["request"] == "做一个接水装置"

    assistant = [m for m in db.messages if m["role"] == "assistant"]
    assert json.loads(assistant[-1]["content"]) == scene, "规划从最新的助手消息读取 Scene"
    system = [m for m in db.messages if m["role"] == "system"]
    assert "重新估算 4 项" in system[-1]["content"]
    assert registry.get(task, sid).result == scene, "旧任务同步到新结果，避免写回旧值"


def test_只估算指定的单项(api) -> None:
    client, db, registry, estimator, _ = api
    sid, task = _session(client, db, registry)
    submit = client.post(
        f"/api/sessions/{sid}/analyze/{task}/reestimate",
        json={"only": [{"component_id": "Housing", "name": "height"}]},
    )
    assert submit.status_code == 202
    done = _wait(client, sid, submit.json()["task_id"])
    assert done["status"] == "completed"
    assert [(t["component_id"], t["name"]) for t in estimator.calls[0]["targets"]] == [("Housing", "height")]
    assert estimator.calls[0]["envelope"] is None


def test_只给包络时沿用Scene里上一次的包络(api) -> None:
    client, db, registry, estimator, _ = api
    sid, task = _session(client, db, registry, apply_estimates(make_scene(), [], {"length": 420, "width": 90})["scene"])
    client.post(f"/api/sessions/{sid}/analyze/{task}/reestimate", json={"envelope": {"height": 50}})
    assert estimator.calls[0]["envelope"] == {"length": 420, "width": 90, "height": 50}


def test_既没有包络也没有指定项时返回422(api) -> None:
    client, db, registry, _, _ = api
    sid, task = _session(client, db, registry)
    assert client.post(f"/api/sessions/{sid}/analyze/{task}/reestimate", json={}).status_code == 422
    assert client.post(f"/api/sessions/{sid}/analyze/{task}/reestimate", json={"envelope": {}}).status_code == 422


@pytest.mark.parametrize("envelope", [{"length": 0}, {"width": -5}, {"height": 100001}, {"length": "abc"}])
def test_包络值不合理时返回422(api, envelope) -> None:
    client, db, registry, _, _ = api
    sid, task = _session(client, db, registry)
    assert client.post(f"/api/sessions/{sid}/analyze/{task}/reestimate", json={"envelope": envelope}).status_code == 422


def test_指定的尺寸不在待确认列表时返回422(api) -> None:
    client, db, registry, estimator, _ = api
    sid, task = _session(client, db, registry)
    response = client.post(
        f"/api/sessions/{sid}/analyze/{task}/reestimate",
        json={"only": [{"component_id": "Roller", "name": "count"}]},
    )
    assert response.status_code == 422
    assert estimator.calls == []


def test_没有待确认尺寸时返回409(api) -> None:
    client, db, registry, estimator, _ = api
    scene = make_scene()
    for d in scene["dimensions"]:
        d["source"] = "user_input"
    sid, task = _session(client, db, registry, scene)
    assert client.post(f"/api/sessions/{sid}/analyze/{task}/reestimate", json={"envelope": ENVELOPE}).status_code == 409
    assert estimator.calls == []


def test_任务不存在或不属于本会话时返回404(api) -> None:
    client, db, registry, _, _ = api
    sid, task = _session(client, db, registry)
    other = client.post("/api/sessions", json={"title": "b"}).json()["id"]
    body = {"envelope": ENVELOPE}
    assert client.post(f"/api/sessions/{sid}/analyze/ana-aaaaaaaaaaaa/reestimate", json=body).status_code == 404
    assert client.post(f"/api/sessions/{other}/analyze/{task}/reestimate", json=body).status_code == 404


def test_分析未完成时返回409(api) -> None:
    client, _db, registry, _, _ = api
    sid = client.post("/api/sessions", json={"title": "t"}).json()["id"]
    record = registry.add_completed(sid, "analysis", None)
    record.status = "running"
    assert client.post(f"/api/sessions/{sid}/analyze/{record.task_id}/reestimate", json={"envelope": ENVELOPE}).status_code == 409


def test_模型失败时任务失败且原scene和消息不变(api) -> None:
    client, db, registry, estimator, _ = api
    estimator.error = LLMError("Kimi 响应超时（180 秒）")
    sid, task = _session(client, db, registry)
    before = copy.deepcopy(registry.get(task, sid).result)
    submit = client.post(f"/api/sessions/{sid}/analyze/{task}/reestimate", json={"envelope": ENVELOPE})
    done = _wait(client, sid, submit.json()["task_id"])
    assert done["status"] == "failed"
    assert "超时" in done["error"]
    assert registry.get(task, sid).result == before
    assert not [m for m in db.messages if m["role"] == "assistant"]


def test_重估会读取原始需求附带的图片(api) -> None:
    from tests.unit.test_api import PNG

    client, db, registry, estimator, _storage = api
    sid, task = _session(client, db, registry)
    aid = client.post(f"/api/sessions/{sid}/attachments", content=PNG, headers={"Content-Type": "image/png"}).json()["id"]
    db.messages[0]["attachment_ids"] = [aid]
    client.post(f"/api/sessions/{sid}/analyze/{task}/reestimate", json={"envelope": ENVELOPE})
    images = estimator.calls[0]["images"]
    assert [i.media_type for i in images] == ["image/png"]
    assert images[0].data == PNG


def test_估算期间已确认的值不被重估结果覆盖(api, monkeypatch: pytest.MonkeyPatch) -> None:
    client, db, registry, estimator, _ = api
    sid, task = _session(client, db, registry)

    original_call = estimator.__call__

    async def confirm_during(**kwargs: Any) -> Any:
        # 模型调用期间，用户在页面上确认了 Roller.length = 38。
        record = registry.get(task, sid)
        for d in record.result["dimensions"]:
            if (d["component_id"], d["name"]) == ("Roller", "length"):
                d.update(value=38, source="user_input", confidence=1)
        return await original_call(**kwargs)

    monkeypatch.setattr(analysis, "reestimate_scene", confirm_during)
    submit = client.post(f"/api/sessions/{sid}/analyze/{task}/reestimate", json={"envelope": ENVELOPE})
    done = _wait(client, sid, submit.json()["task_id"])
    roller = next(d for d in done["result"]["dimensions"] if (d["component_id"], d["name"]) == ("Roller", "length"))
    assert (roller["value"], roller["source"]) == (38, "user_input")
