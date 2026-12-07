"""任务 C：对话里的“让 Agent 再估一次”。

对话模型用 FunctionModel 脚本化：每一步返回预设的工具调用，不访问网络。
覆盖：选项校验（有候选值三项、没有候选值两项）、再估一次的闭环、失败时的降级。
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.api import analysis
from app.api import chat as chat_api
from app.contracts import check_estimates, pending_confirmations
from app.llm.errors import LLMError
from app.main import create_app
from app.services import chat as chat_service
from app.services.analysis_jobs import AnalysisTaskRegistry
from app.services.chat import OPTIONS_ESTIMATED, OPTIONS_UNKNOWN, build_agent
from tests.unit.test_api import FakeDb, FakeStorage
from tests.unit.test_api import make_settings as make_api_settings
from tests.unit.test_reestimate import make_scene

ASK = "ask_user"


def _ask(component_id: str, name: str, options: list[str], question: str = "请确认") -> ToolCallPart:
    return ToolCallPart(
        ASK,
        {"component_id": component_id, "name": name, "question": question, "options": options},
        tool_call_id=f"call-{component_id}-{name}-{len(options)}",
    )


class Script:
    """按顺序给出每一步的模型回复。回复可以是 ModelResponse，或接收 messages 的函数。"""

    def __init__(self, *steps: Any) -> None:
        self.steps = list(steps)
        self.seen: list[list[ModelMessage]] = []

    def __call__(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.seen.append(list(messages))
        step = self.steps.pop(0)
        return step(messages) if callable(step) else step


def _install(monkeypatch: pytest.MonkeyPatch, script: Script) -> None:
    @asynccontextmanager
    async def fake_model(*, timeout_s: float, settings: Any) -> AsyncIterator[FunctionModel]:
        yield FunctionModel(script)

    monkeypatch.setattr(chat_service, "kimi_model", fake_model)


def _run_turn(pending: list[dict[str, Any]], prompt: str = "请逐项确认") -> Any:
    return asyncio.run(
        chat_service.run_turn(settings=SimpleNamespace(), session_id="s", pending=pending, prompt=prompt)
    )


# ---------------------------------------------------------------- 选项校验


def test_常量与提示词一致() -> None:
    assert OPTIONS_ESTIMATED == ["采用候选值", "让 Agent 再估一次", "跳过"]
    assert OPTIONS_UNKNOWN == ["让 Agent 再估一次", "跳过"]
    agent = build_agent(pending_confirmations(make_scene()))
    assert agent is not None
    text = chat_service.CHAT_INSTRUCTIONS
    assert "让 Agent 再估一次" in text
    assert "没有候选值的尺寸，options 固定为" in text


def test_有候选值的尺寸可以问三个选项(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(ModelResponse(parts=[_ask("Housing", "length", OPTIONS_ESTIMATED)]))
    _install(monkeypatch, script)
    outcome = _run_turn(pending_confirmations(make_scene()))
    assert outcome.status == "waiting"
    assert outcome.questions[0]["options"] == OPTIONS_ESTIMATED


def test_选项不对时让模型重试并带上这一项允许的选项(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(
        ModelResponse(parts=[_ask("Housing", "length", ["采用候选值", "跳过"])]),
        ModelResponse(parts=[_ask("Housing", "length", OPTIONS_ESTIMATED)]),
    )
    _install(monkeypatch, script)
    outcome = _run_turn(pending_confirmations(make_scene()))
    assert outcome.status == "waiting"
    retry_text = json.dumps([str(m) for m in script.seen[1]], ensure_ascii=False)
    assert "这一项的 options 只能是：采用候选值、让 Agent 再估一次、跳过" in retry_text


def test_没有候选值的尺寸不能出现采用候选值(monkeypatch: pytest.MonkeyPatch) -> None:
    scene = make_scene()
    for d in scene["dimensions"]:
        if d["source"] == "estimated":
            d["source"] = "user_input"
    pending = pending_confirmations(scene)
    assert {p["source"] for p in pending} == {"unknown"}
    script = Script(
        ModelResponse(parts=[_ask("Housing", "height", OPTIONS_ESTIMATED)]),
        ModelResponse(parts=[_ask("Housing", "height", OPTIONS_UNKNOWN)]),
    )
    _install(monkeypatch, script)
    outcome = _run_turn(pending)
    assert outcome.questions[0]["options"] == OPTIONS_UNKNOWN
    retry_text = json.dumps([str(m) for m in script.seen[1]], ensure_ascii=False)
    assert "让 Agent 再估一次、跳过" in retry_text


def test_选项顺序不影响校验(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(ModelResponse(parts=[_ask("Housing", "length", ["跳过", "采用候选值", "让 Agent 再估一次"])]))
    _install(monkeypatch, script)
    assert _run_turn(pending_confirmations(make_scene())).status == "waiting"


# ---------------------------------------------------------------- 路由闭环


class _Estimator:
    def __init__(self, error: Exception | None = None, value: float = 38.0) -> None:
        self.error = error
        self.value = value
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        target = kwargs["targets"][0]
        body = {
            "estimates": [{"component_id": target["component_id"], "name": target["name"], "value": self.value, "confidence": 0.6}],
            "notes": ["按已确认尺寸推算"],
        }
        return SimpleNamespace(
            value=check_estimates(body, kwargs["targets"], None, lenient=True)["result"],
            attempts=1,
            input_tokens=1,
            output_tokens=1,
        )


@pytest.fixture
def chat_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    from app import main as app_main
    from app.db.chat import ChatState

    db = FakeDb()
    states: dict[str, ChatState] = {}

    async def pool_factory(dsn: str) -> FakeDb:
        return db

    async def apply_schema(pool: Any) -> None:
        return None

    async def load(self: Any, session_id: str) -> ChatState:
        return states.get(session_id, ChatState())

    async def save(self: Any, session_id: str, state: ChatState) -> None:
        states[session_id] = state

    monkeypatch.setattr(app_main, "apply_schema", apply_schema)
    monkeypatch.setattr(chat_api.PgChatRepository, "load", load)
    monkeypatch.setattr(chat_api.PgChatRepository, "save", save)
    application = create_app(make_api_settings(database=True, llm=True), pool_factory=pool_factory, storage_factory=FakeStorage)
    application.dependency_overrides[analysis.get_analyzer] = lambda: None
    estimator = _Estimator()
    monkeypatch.setattr(chat_api, "reestimate_scene", estimator)
    with TestClient(application) as client:
        registry: AnalysisTaskRegistry = application.state.analysis_tasks
        sid = client.post("/api/sessions", json={"title": "t"}).json()["id"]
        db.messages.append(
            {"id": 900, "session_id": sid, "role": "user", "content": "做一个接水装置", "tool_calls": None, "attachment_ids": None, "created_at": None}
        )
        record = registry.add_completed(sid, "analysis", copy.deepcopy(make_scene()))
        yield SimpleNamespace(client=client, db=db, registry=registry, estimator=estimator, sid=sid, record=record, states=states)


def _answer(env: SimpleNamespace, answer: str) -> dict[str, Any]:
    state = env.states[env.sid]
    payload = {"answers": [{"call_id": cid, "answer": answer} for cid in state.waiting_call_ids]}
    response = env.client.post(f"/api/sessions/{env.sid}/chat/answers", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _tool_return_texts(messages: list[ModelMessage]) -> list[str]:
    return [str(p.content) for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]


def test_再估一次后写回新候选值并让模型对同一项再问(chat_env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = chat_env

    def ask_again(messages: list[ModelMessage]) -> ModelResponse:
        # 模型应该在工具结果里看到新候选值，然后对同一项再问一次
        returned = " ".join(_tool_return_texts(messages))
        assert "新候选值是 38.0 mm" in returned
        return ModelResponse(parts=[_ask("Roller", "length", OPTIONS_ESTIMATED, question="新候选值 38，采用吗？")])

    script = Script(
        ModelResponse(parts=[_ask("Roller", "length", OPTIONS_ESTIMATED)]),
        ask_again,
    )
    _install(monkeypatch, script)

    first = env.client.post(f"/api/sessions/{env.sid}/chat", json={"text": "请逐项确认"}).json()
    assert first["status"] == "waiting"
    assert first["questions"][0]["options"] == OPTIONS_ESTIMATED

    second = _answer(env, "让 Agent 再估一次")
    assert second["status"] == "waiting"
    assert second["questions"][0]["component_id"] == "Roller"
    assert second["questions"][0]["name"] == "length"

    # 只对被问的那一项估算，其余不动
    call = env.estimator.calls[0]
    assert [(t["component_id"], t["name"]) for t in call["targets"]] == [("Roller", "length")]
    assert call["request"] == "做一个接水装置"

    roller = next(d for d in env.record.result["dimensions"] if (d["component_id"], d["name"]) == ("Roller", "length"))
    assert (roller["value"], roller["source"], roller["confidence"]) == (38.0, "estimated", 0.6)
    housing = next(d for d in env.record.result["dimensions"] if (d["component_id"], d["name"]) == ("Housing", "height"))
    assert housing["source"] == "unknown"

    scenes = [json.loads(m["content"]) for m in env.db.messages if m["role"] == "assistant"]
    assert scenes and any(d["value"] == 38.0 for d in scenes[-1]["dimensions"] if d["name"] == "length" and d["component_id"] == "Roller")


def test_再估一次后用户采用时才写回为确认值(chat_env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = chat_env

    def adopt_new(messages: list[ModelMessage]) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("confirm_dimensions", {"component_id": "Roller", "name": "length", "value": 38.0}, tool_call_id="c-adopt")])

    script = Script(
        ModelResponse(parts=[_ask("Roller", "length", OPTIONS_ESTIMATED)]),
        lambda m: ModelResponse(parts=[_ask("Roller", "length", OPTIONS_ESTIMATED, question="新候选值 38，采用吗？")]),
        adopt_new,
        ModelResponse(parts=[TextPart("已记录。")]),
    )
    _install(monkeypatch, script)
    env.client.post(f"/api/sessions/{env.sid}/chat", json={"text": "请逐项确认"})
    _answer(env, "让 Agent 再估一次")
    done = _answer(env, "采用候选值")
    assert done["status"] == "done"
    assert done["confirmed"] == [{"component_id": "Roller", "name": "length", "value": 38.0}]
    roller = next(d for d in env.record.result["dimensions"] if (d["component_id"], d["name"]) == ("Roller", "length"))
    # 用户采用的是再估出来的候选值，没有自己改数：来源是“用户认可的估算值”，置信度保持估算时的值（复盘 P2）。
    assert (roller["value"], roller["source"]) == (38.0, "user_confirmed")
    assert roller["confidence"] < 1


def test_没有候选值的尺寸选再估一次后得到候选值(chat_env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = chat_env
    env.estimator.value = 31.0
    # 先让有候选值的两项都已确认，只剩两个 unknown，这样模型可以直接问 unknown 项
    for d in env.record.result["dimensions"]:
        if d["source"] == "estimated":
            d.update(source="user_input", confidence=1)
    script = Script(
        ModelResponse(parts=[_ask("Roller", "diameter", OPTIONS_UNKNOWN)]),
        lambda m: ModelResponse(parts=[_ask("Roller", "diameter", OPTIONS_ESTIMATED, question="新候选值 31，采用吗？")]),
    )
    _install(monkeypatch, script)
    first = env.client.post(f"/api/sessions/{env.sid}/chat", json={"text": "请逐项确认"}).json()
    assert first["questions"][0]["options"] == OPTIONS_UNKNOWN

    second = _answer(env, "让 Agent 再估一次")
    # 再估之后这一项有了候选值，选项恢复成三项
    assert second["questions"][0]["options"] == OPTIONS_ESTIMATED
    diameter = next(d for d in env.record.result["dimensions"] if (d["component_id"], d["name"]) == ("Roller", "diameter"))
    assert (diameter["value"], diameter["source"]) == (31.0, "estimated")


def test_重估失败时不让对话失败并把原因交给模型(chat_env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = chat_env
    env.estimator.error = LLMError("Kimi 响应超时（180 秒）")
    seen: list[str] = []

    def after_failure(messages: list[ModelMessage]) -> ModelResponse:
        seen.extend(_tool_return_texts(messages))
        return ModelResponse(parts=[_ask("Roller", "length", OPTIONS_ESTIMATED, question="估算失败，仍用 145？")])

    script = Script(ModelResponse(parts=[_ask("Roller", "length", OPTIONS_ESTIMATED)]), after_failure)
    _install(monkeypatch, script)
    before = copy.deepcopy(env.record.result)
    env.client.post(f"/api/sessions/{env.sid}/chat", json={"text": "请逐项确认"})
    result = _answer(env, "让 Agent 再估一次")
    assert result["status"] == "waiting"
    assert any("重新估算失败" in t and "超时" in t for t in seen)
    assert env.record.result == before, "失败时 Scene 不变"
    assert not [m for m in env.db.messages if m["role"] == "assistant"]


def test_选再估一次但这项已被确认时直接提示不再估算(chat_env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = chat_env
    seen: list[str] = []

    def after(messages: list[ModelMessage]) -> ModelResponse:
        seen.extend(_tool_return_texts(messages))
        return ModelResponse(parts=[TextPart("好的")])

    script = Script(ModelResponse(parts=[_ask("Roller", "length", OPTIONS_ESTIMATED)]), after)
    _install(monkeypatch, script)
    env.client.post(f"/api/sessions/{env.sid}/chat", json={"text": "请逐项确认"})
    # 在用户作答之前，这一项已经在页面上被确认；同时把其余待确认项也清掉，模型收尾的文字回复才会被放行
    for d in env.record.result["dimensions"]:
        if d["source"] in ("estimated", "unknown"):
            d.update(value=40, source="user_input", confidence=1)
    _answer(env, "让 Agent 再估一次")
    assert env.estimator.calls == []
    assert any("已经确认" in t for t in seen)


def test_采用候选值和跳过不触发重估(chat_env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = chat_env
    # 跳过后还有别的待确认项，模型必须继续用 ask_user 提问（纯文字会被 reject_text_question 打回）
    script = Script(
        ModelResponse(parts=[_ask("Roller", "length", OPTIONS_ESTIMATED)]),
        ModelResponse(parts=[_ask("Housing", "length", OPTIONS_ESTIMATED)]),
    )
    _install(monkeypatch, script)
    env.client.post(f"/api/sessions/{env.sid}/chat", json={"text": "请逐项确认"})
    nxt = _answer(env, "跳过")
    assert nxt["status"] == "waiting"
    assert nxt["questions"][0]["name"] == "length" and nxt["questions"][0]["component_id"] == "Housing"
    assert env.estimator.calls == []
    roller = next(d for d in env.record.result["dimensions"] if (d["component_id"], d["name"]) == ("Roller", "length"))
    assert (roller["value"], roller["source"]) == (145, "estimated")


def test_答案不在三个选项里时返回422(chat_env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = chat_env
    _install(monkeypatch, Script(ModelResponse(parts=[_ask("Roller", "length", OPTIONS_ESTIMATED)])))
    env.client.post(f"/api/sessions/{env.sid}/chat", json={"text": "请逐项确认"})
    state = env.states[env.sid]
    bad = env.client.post(
        f"/api/sessions/{env.sid}/chat/answers",
        json={"answers": [{"call_id": state.waiting_call_ids[0], "answer": "随便"}]},
    )
    assert bad.status_code == 422
