"""Kimi 模型层测试：重试策略、请求参数、错误脱敏和输出校验重试。

全部用 httpx2.MockTransport 代替网络，不需要真实密钥，也不访问任何地址。
异步用例用 asyncio.run 运行，与 tests/unit 其他文件一致。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx2
import pytest

from app.config import Settings
from app.llm import agents as agents_module
from app.llm import client as client_module
from app.llm import transport as transport_module
from app.llm.agents import (
    ImageInput,
    analyze_scene,
    create_plan,
    propose_repair,
    review_preview,
)
from app.llm.client import (
    DEFAULT_TIMEOUT_S,
    MAX_ATTEMPTS,
    PLAN_TIMEOUT_S,
    REVIEW_TIMEOUT_S,
    VISION_TIMEOUT_S,
    model_settings,
    require_config,
)
from app.llm.errors import ERROR_TEXT_LIMIT, LLMError, brief_message, redact
from app.llm.extract import extract_json
from app.llm.transport import RETRY_MAX_DELAY_S, RetryingTransport, retry_delay_s

BASE_URL = "https://gateway.example.test/v1"
API_KEY = "sk-kimi-SECRET-TEST-VALUE-9f8e7d"
MODEL = "kimi-k3.1-pro"
REQUEST = "根据图片创建一个轴流风扇转子：风扇直径 1800 mm，轮毂直径 500 mm，叶片数量 24，叶片扭转角 25°"
PNG = b"\x89PNG\r\n\x1a\nfake-image-bytes"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# Settings 的三个 Kimi 字段用 KIMI_* 作为别名，构造时必须用别名传值
KIMI_ALIASES = {"llm_base_url": "KIMI_BASE_URL", "llm_model": "KIMI_MODEL", "llm_api_key": "KIMI_API_KEY"}


def make_settings(**overrides: Any) -> Settings:
    """不读环境变量，直接构造 Settings。overrides 使用字段名（如 llm_base_url）。"""
    values: dict[str, Any] = {"llm_base_url": BASE_URL, "llm_model": MODEL, "llm_api_key": API_KEY}
    values.update(overrides)
    kwargs = {KIMI_ALIASES.get(name, name): value for name, value in values.items()}
    return Settings(_env_file=None, **kwargs)


def scene_fixture() -> dict[str, Any]:
    """通过 check_scene 的最小场景：一个叶轮，直径与叶片数都能在原话里找到。"""

    def dim(component_id: str, name: str, value: float, unit: str, source: str = "user_input") -> dict[str, Any]:
        return {
            "component_id": component_id,
            "name": name,
            "value": value,
            "unit": unit,
            "source": source,
            "confidence": 1,
        }

    return {
        "machine_type": "axial_fan_rotor",
        "components": [
            {"id": "Hub", "name": "轮毂", "geometry_type": "cylinder"},
            {"id": "Blade", "name": "叶片", "geometry_type": "blade", "count": 24},
        ],
        "dimensions": [
            dim("assembly", "fan_diameter", 1800, "mm"),
            dim("Hub", "diameter", 500, "mm"),
            dim("Blade", "count", 24, "count"),
        ],
        "relations": [{"type": "pattern_of", "from": "Blade", "to": "Hub"}],
        "assumptions": ["主轴直径按轮毂比例估算"],
        "unknowns": ["叶片弦长"],
    }


def plan_fixture() -> dict[str, Any]:
    """通过 check_plan 的最小计划：新建文档、一个圆柱、校验、导出。"""
    return {
        "plan_id": "p1",
        "machine_type": "axial_fan_rotor",
        "units": "mm",
        "parameters": {"fan_diameter": 1800},
        "steps": [
            {"step_id": "s1", "tool": "cad_create_document", "arguments": {"document": "FanRotor"}},
            {
                "step_id": "s2",
                "tool": "cad_create_primitive",
                "arguments": {
                    "document": "FanRotor",
                    "component_name": "Hub",
                    "primitive_type": "cylinder",
                    "parameters": {"radius": 250, "height": 120},
                },
                "depends_on": ["s1"],
            },
            {"step_id": "s3", "tool": "cad_validate", "arguments": {"document": "FanRotor"}, "depends_on": ["s2"]},
            {
                "step_id": "s4",
                "tool": "cad_export",
                "arguments": {"document": "FanRotor", "formats": ["FCStd", "STEP", "STL"]},
                "depends_on": ["s3"],
            },
        ],
        "validation": {"expect_solids": 1},
        "exports": ["FCStd", "STEP", "STL"],
    }


def chat_body(content: str, finish_reason: str = "stop") -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1,
        "model": MODEL,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


def ok(content: str, finish_reason: str = "stop") -> httpx2.Response:
    return httpx2.Response(200, json=chat_body(content, finish_reason))


def fail(status: int, body: Any = None, headers: dict[str, str] | None = None) -> httpx2.Response:
    return httpx2.Response(status, json=body or {"error": {"message": "upstream failure"}}, headers=headers or {})


class FakeGateway:
    """按顺序返回预设结果的假网关。预设项是 Response 或异常，并记录收到的每个请求。"""

    def __init__(self, *items: Any) -> None:
        self._items = list(items)
        self.requests: list[httpx2.Request] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if not self._items:
            raise AssertionError("假网关收到了多余的请求")
        item = self._items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """替换重试前的等待，记录等待秒数但不真的等。"""
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(transport_module, "_sleep", fake_sleep)
    return recorded


@pytest.fixture
def gateway_for(monkeypatch: pytest.MonkeyPatch) -> Any:
    """返回一个函数：把 Kimi 客户端的底层传输换成假网关。"""

    def install(gateway: FakeGateway) -> None:
        monkeypatch.setattr(client_module, "_make_base_transport", lambda: httpx2.MockTransport(gateway.handler))

    return install


# ---------------------------------------------------------------- 配置


def test_缺少地址时错误列出变量名且不含值():
    settings = make_settings(llm_base_url="", llm_model="")
    with pytest.raises(LLMError) as info:
        require_config(settings)
    message = str(info.value)
    assert "KIMI_BASE_URL" in message
    assert "KIMI_MODEL" in message
    assert "KIMI_API_KEY" not in message
    assert API_KEY not in message
    assert MODEL not in message


def test_三项都缺时列出三个变量名():
    with pytest.raises(LLMError) as info:
        require_config(Settings(_env_file=None))
    message = str(info.value)
    for name in ("KIMI_BASE_URL", "KIMI_MODEL", "KIMI_API_KEY"):
        assert name in message


def test_地址不是http协议时拒绝且不回显地址():
    with pytest.raises(LLMError, match="http") as info:
        require_config(make_settings(llm_base_url="ftp://gateway.example.test/v1"))
    assert "ftp://" not in str(info.value)


def test_配置齐全时返回地址和模型名():
    assert require_config(make_settings()) == (BASE_URL, MODEL)


def test_密钥不出现在Settings的repr与dump中():
    settings = make_settings()
    assert API_KEY not in repr(settings)
    assert API_KEY not in str(settings.model_dump())


# ---------------------------------------------------------------- 请求参数


def test_默认关闭思考并使用max_tokens设置():
    params = model_settings(max_tokens=8000, temperature=None, thinking=False)
    assert params["max_tokens"] == 8000
    assert params["extra_body"] == {"thinking": {"type": "disabled"}}


def test_开启思考时不发送thinking字段():
    params = model_settings(max_tokens=8000, temperature=None, thinking=True)
    assert "extra_body" not in params


def test_默认不发送temperature():
    assert "temperature" not in model_settings(max_tokens=8000, temperature=None, thinking=False)


def test_显式传入temperature时才发送():
    assert model_settings(max_tokens=8000, temperature=0.6, thinking=False)["temperature"] == 0.6


def test_各类请求的超时与文档一致():
    assert VISION_TIMEOUT_S == 300
    assert PLAN_TIMEOUT_S == 180
    assert REVIEW_TIMEOUT_S == 180
    assert DEFAULT_TIMEOUT_S == 300


def test_看图请求体使用max_completion_tokens且带thinking且没有temperature(gateway_for, sleeps):
    gateway = FakeGateway(ok(json.dumps(scene_fixture(), ensure_ascii=False)))
    gateway_for(gateway)
    result = run(analyze_scene(request=REQUEST, settings=make_settings()))
    body = gateway.bodies()[0]
    assert body["max_completion_tokens"] == 8000
    assert "max_tokens" not in body
    assert body["thinking"] == {"type": "disabled"}
    assert "temperature" not in body
    assert "response_format" not in body
    assert body["model"] == MODEL
    assert result.value["machine_type"] == "axial_fan_rotor"


def test_开启思考后请求体不含thinking字段(gateway_for, sleeps):
    gateway = FakeGateway(ok(json.dumps(scene_fixture(), ensure_ascii=False)))
    gateway_for(gateway)
    run(analyze_scene(request=REQUEST, settings=make_settings(ai_cad_thinking="enabled")))
    assert "thinking" not in gateway.bodies()[0]


def test_规划请求的超时为180秒(monkeypatch: pytest.MonkeyPatch, gateway_for, sleeps):
    seen: dict[str, float] = {}
    real = client_module.RetryingTransport

    def spy(wrapped: Any, *, timeout_s: float, **kwargs: Any) -> RetryingTransport:
        seen["timeout"] = timeout_s
        return real(wrapped, timeout_s=timeout_s, **kwargs)

    monkeypatch.setattr(client_module, "RetryingTransport", spy)
    gateway_for(FakeGateway(ok(json.dumps(plan_fixture()))))
    run(create_plan(scene=scene_fixture(), request=REQUEST, settings=make_settings()))
    assert seen["timeout"] == PLAN_TIMEOUT_S


# ---------------------------------------------------------------- 网络重试策略


def test_退避时间按指数增长且不超过15秒():
    assert retry_delay_s(None, 0) == 2.0
    assert retry_delay_s(None, 1) == 4.0
    assert retry_delay_s(None, 10) == RETRY_MAX_DELAY_S


def test_RetryAfter有效时优先使用():
    assert retry_delay_s(httpx2.Response(429, headers={"retry-after": "3"}), 0) == 3.0


def test_RetryAfter超过上限时截断到15秒():
    assert retry_delay_s(httpx2.Response(429, headers={"retry-after": "120"}), 0) == RETRY_MAX_DELAY_S


@pytest.mark.parametrize("raw", ["", "   ", "abc", "-5", "nan", "inf"])
def test_RetryAfter无效时退回指数退避(raw: str):
    assert retry_delay_s(httpx2.Response(429, headers={"retry-after": raw}), 1) == 4.0


def test_429按RetryAfter等待后重试一次成功(gateway_for, sleeps):
    gateway = FakeGateway(fail(429, headers={"retry-after": "7"}), ok(json.dumps(scene_fixture())))
    gateway_for(gateway)
    result = run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert len(gateway.requests) == 2
    assert sleeps == [7.0]
    assert result.value["machine_type"] == "axial_fan_rotor"


@pytest.mark.parametrize("status", [502, 503, 504])
def test_网关错误重试一次(gateway_for, sleeps, status: int):
    gateway = FakeGateway(fail(status), ok(json.dumps(scene_fixture())))
    gateway_for(gateway)
    run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert len(gateway.requests) == 2
    assert sleeps == [2.0]


def test_重试后仍失败时只请求两次(gateway_for, sleeps):
    gateway = FakeGateway(fail(503), fail(503))
    gateway_for(gateway)
    with pytest.raises(LLMError, match="HTTP 503"):
        run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert len(gateway.requests) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500])
def test_其他状态码不重试(gateway_for, sleeps, status: int):
    gateway = FakeGateway(fail(status))
    gateway_for(gateway)
    with pytest.raises(LLMError):
        run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert len(gateway.requests) == 1
    assert sleeps == []


def test_连接失败重试一次(gateway_for, sleeps):
    gateway = FakeGateway(httpx2.ConnectError("refused"), ok(json.dumps(scene_fixture())))
    gateway_for(gateway)
    run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert len(gateway.requests) == 2
    assert sleeps == [2.0]


def test_连接失败两次后报中文错误(gateway_for, sleeps):
    gateway = FakeGateway(httpx2.ConnectError("refused"), httpx2.ConnectError("refused"))
    gateway_for(gateway)
    with pytest.raises(LLMError, match="连接失败"):
        run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert len(gateway.requests) == 2


def test_超时不重试():
    calls: list[int] = []

    class Slow(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            calls.append(1)
            await asyncio.sleep(10)
            return ok("{}")

    async def scenario() -> None:
        transport = RetryingTransport(Slow(), timeout_s=0.05)
        with pytest.raises(httpx2.ReadTimeout):
            await transport.handle_async_request(httpx2.Request("POST", BASE_URL + "/chat/completions"))

    run(scenario())
    assert len(calls) == 1


def test_取消时立即结束不再发送请求():
    calls: list[int] = []

    class Cancelled(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            calls.append(1)
            raise asyncio.CancelledError()

    async def scenario() -> None:
        transport = RetryingTransport(Cancelled(), timeout_s=5)
        with pytest.raises(asyncio.CancelledError):
            await transport.handle_async_request(httpx2.Request("POST", BASE_URL + "/chat/completions"))

    run(scenario())
    assert len(calls) == 1


def test_退避期间取消不再发起第二次请求(monkeypatch: pytest.MonkeyPatch):
    calls: list[int] = []

    class Unavailable(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            calls.append(1)
            return httpx2.Response(503, json={})

    async def cancel_in_backoff(_seconds: float) -> None:
        raise asyncio.CancelledError()

    monkeypatch.setattr(transport_module, "_sleep", cancel_in_backoff)

    async def scenario() -> None:
        transport = RetryingTransport(Unavailable(), timeout_s=5)
        with pytest.raises(asyncio.CancelledError):
            await transport.handle_async_request(httpx2.Request("POST", BASE_URL + "/chat/completions"))

    run(scenario())
    assert len(calls) == 1


# ---------------------------------------------------------------- 错误脱敏


def test_脱敏替换密钥和地址():
    cleaned = redact(f"bad key {API_KEY} at {BASE_URL}", (API_KEY, BASE_URL))
    assert API_KEY not in cleaned
    assert BASE_URL not in cleaned


def test_脱敏忽略空字符串():
    assert redact("hello", ("",)) == "hello"


def test_网关摘要最多200个字符():
    assert len(brief_message({"error": {"message": "x" * 500}}, ())) == ERROR_TEXT_LIMIT


def test_非JSON的网关响应也截断到200个字符():
    assert len(brief_message("y" * 900, ())) == ERROR_TEXT_LIMIT


def test_网关摘要会先脱敏():
    body = {"error": {"message": f"invalid key {API_KEY}"}}
    assert API_KEY not in brief_message(body, (API_KEY,))


def test_HTTP错误信息不含密钥和地址(gateway_for, sleeps):
    leak = {"error": {"message": f"upstream saw {API_KEY} via {BASE_URL}"}}
    gateway_for(FakeGateway(fail(400, leak)))
    with pytest.raises(LLMError) as info:
        run(analyze_scene(request=REQUEST, settings=make_settings()))
    message = str(info.value)
    assert "HTTP 400" in message
    assert API_KEY not in message
    assert BASE_URL not in message


def test_HTTP错误的网关摘要不超过200个字符(gateway_for, sleeps):
    gateway_for(FakeGateway(fail(400, {"error": {"message": "长" * 500}})))
    with pytest.raises(LLMError) as info:
        run(analyze_scene(request=REQUEST, settings=make_settings()))
    reason = str(info.value).split("：", 1)[1]
    assert len(reason) == ERROR_TEXT_LIMIT


def test_连接超时不重试(gateway_for, sleeps):
    """连接阶段的超时也属于超时，按规则不重试。"""
    gateway = FakeGateway(httpx2.ConnectTimeout("connect timed out"), ok(json.dumps(scene_fixture())))
    gateway_for(gateway)
    with pytest.raises(LLMError, match="超时"):
        run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert len(gateway.requests) == 1
    assert sleeps == []



def test_连接失败的错误信息不含地址和密钥(gateway_for, sleeps):
    gateway_for(FakeGateway(httpx2.ConnectError(f"cannot reach {BASE_URL}"), httpx2.ConnectError("again")))
    with pytest.raises(LLMError) as info:
        run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert BASE_URL not in str(info.value)
    assert API_KEY not in str(info.value)


def test_超时错误用中文且不含地址(gateway_for, sleeps):
    gateway_for(FakeGateway(httpx2.ReadTimeout(f"timed out {BASE_URL}")))
    with pytest.raises(LLMError, match="超时") as info:
        run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert BASE_URL not in str(info.value)


def test_错误不带原始异常的链(gateway_for, sleeps):
    gateway_for(FakeGateway(fail(400, {"error": {"message": f"leak {API_KEY}"}})))
    with pytest.raises(LLMError) as info:
        run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert info.value.__cause__ is None
    assert API_KEY not in repr(info.value.__context__)


# ---------------------------------------------------------------- 输出提取与校验重试


def test_提取JSON兼容代码块():
    assert extract_json('好的\n```json\n{"a": 1}\n```\n结束') == {"a": 1}


def test_提取JSON兼容前后多余文字():
    assert extract_json('前言 {"a": 2} 后记') == {"a": 2}


def test_没有JSON对象时报错():
    with pytest.raises(ValueError, match="没有 JSON 对象"):
        extract_json("没有任何对象")


def test_JSON无法解析时报错():
    with pytest.raises(ValueError, match="无法解析"):
        extract_json("{不是合法的}")


def test_校验失败后修正再通过(gateway_for, sleeps):
    bad = scene_fixture()
    bad["components"] = []  # minItems 失败
    gateway = FakeGateway(ok(json.dumps(bad)), ok(json.dumps(scene_fixture())))
    gateway_for(gateway)
    result = run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert result.attempts == 2
    assert len(gateway.requests) == 2
    retry_messages = gateway.bodies()[1]["messages"]
    assert any("没有通过校验" in str(m.get("content")) for m in retry_messages)


def test_连续两次校验失败后报中文错误(gateway_for, sleeps):
    bad = scene_fixture()
    bad["components"] = []
    gateway = FakeGateway(ok(json.dumps(bad)), ok(json.dumps(bad)))
    gateway_for(gateway)
    with pytest.raises(LLMError, match=f"连续 {MAX_ATTEMPTS} 次") as info:
        run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert len(gateway.requests) == MAX_ATTEMPTS
    # 只有修复方案的报错附校验错误；分析的文案保持原样
    assert str(info.value) == f"Kimi 连续 {MAX_ATTEMPTS} 次输出都没有通过校验"


def test_修复方案连续校验失败时报错带上具体错误(gateway_for, sleeps):
    failed = {"step_id": "s2", "tool": "cad_create_primitive", "arguments": {"document": "FanRotor", "component_name": "Hub", "primitive_type": "cylinder", "parameters": {"radius": 250, "height": 120}}}
    # can_auto_repair 为 true 却没有 actions 和 retry_step，两次都违反契约
    bad = {"diagnosis": "半径太小", "strategy": "parameter", "can_auto_repair": True, "actions": []}
    gateway = FakeGateway(ok(json.dumps(bad)), ok(json.dumps(bad)))
    gateway_for(gateway)
    with pytest.raises(LLMError) as info:
        run(propose_repair(request=REQUEST, failed_step=failed, document="FanRotor", error="boom", settings=make_settings()))
    message = str(info.value)
    assert message.startswith(f"Kimi 连续 {MAX_ATTEMPTS} 次输出都没有通过校验")
    assert "can_auto_repair 为 true 时必须给出 actions 或 retry_step" in message
    assert len(gateway.requests) == MAX_ATTEMPTS


def test_修复方案报错只带最后一次的校验错误(gateway_for, sleeps):
    failed = {"step_id": "s2", "tool": "cad_create_primitive", "arguments": {"document": "FanRotor", "component_name": "Hub", "primitive_type": "cylinder", "parameters": {"radius": 250, "height": 120}}}
    first = {"diagnosis": "半径太小", "strategy": "parameter", "can_auto_repair": True, "actions": []}
    # 第二次换成另一种错误：不能自动修复却给了 retry_step
    second = {
        "diagnosis": "半径太小",
        "strategy": "parameter",
        "can_auto_repair": False,
        "actions": [],
        "retry_step": {"step_id": "s2", "arguments": failed["arguments"]},
    }
    gateway_for(FakeGateway(ok(json.dumps(first)), ok(json.dumps(second))))
    with pytest.raises(LLMError) as info:
        run(propose_repair(request=REQUEST, failed_step=failed, document="FanRotor", error="boom", settings=make_settings()))
    message = str(info.value)
    assert "can_auto_repair 为 false 时不能给出 actions 和 retry_step" in message
    assert "can_auto_repair 为 true 时必须给出" not in message


def test_修复方案最后一轮不是JSON时报错不带上一轮的校验错误(gateway_for, sleeps):
    failed = {"step_id": "s2", "tool": "cad_create_primitive", "arguments": {"document": "FanRotor", "component_name": "Hub", "primitive_type": "cylinder", "parameters": {"radius": 250, "height": 120}}}
    bad = {"diagnosis": "半径太小", "strategy": "parameter", "can_auto_repair": True, "actions": []}
    gateway_for(FakeGateway(ok(json.dumps(bad)), ok("这不是 JSON")))
    with pytest.raises(LLMError) as info:
        run(propose_repair(request=REQUEST, failed_step=failed, document="FanRotor", error="boom", settings=make_settings()))
    assert str(info.value) == f"Kimi 连续 {MAX_ATTEMPTS} 次输出都没有通过校验"


def test_校验错误展示最多列5条且单条截断():
    errors = [f"错误{i}" for i in range(7)]
    errors[0] = "长" * 300
    text = agents_module._error_lines(errors)
    lines = text.splitlines()
    assert len(lines) == 6
    assert lines[0] == "- " + "长" * 200 + "…"
    assert lines[4] == "- 错误4"
    assert lines[5] == "（另有 2 条未列出）"


def test_输出不是JSON时修正重试(gateway_for, sleeps):
    gateway = FakeGateway(ok("这不是 JSON"), ok(json.dumps(scene_fixture())))
    gateway_for(gateway)
    result = run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert result.attempts == 2


def test_校验器重试不计入网络重试(gateway_for, sleeps):
    bad = scene_fixture()
    bad["components"] = []
    gateway_for(FakeGateway(ok(json.dumps(bad)), ok(json.dumps(scene_fixture()))))
    run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert sleeps == []


def test_截断的回答直接报中文错误(gateway_for, sleeps):
    gateway_for(FakeGateway(ok("", finish_reason="length")))
    with pytest.raises(LLMError, match="长度上限"):
        run(analyze_scene(request=REQUEST, settings=make_settings()))


def test_场景校验的降级提示进入结果(gateway_for, sleeps):
    scene = scene_fixture()
    scene["dimensions"][1]["value"] = 999  # 原话里没有 999，应降级为 estimated
    gateway_for(FakeGateway(ok(json.dumps(scene))))
    result = run(analyze_scene(request=REQUEST, settings=make_settings()))
    assert any("999" in w for w in result.warnings)
    assert result.value["dimensions"][1]["source"] == "estimated"


def test_规划通过校验并返回计划(gateway_for, sleeps):
    gateway_for(FakeGateway(ok(json.dumps(plan_fixture()))))
    result = run(create_plan(scene=scene_fixture(), request=REQUEST, settings=make_settings()))
    assert result.value["machine_type"] == "axial_fan_rotor"


def test_修复方案校验失败后修正重试(gateway_for, sleeps):
    failed = {"step_id": "s2", "tool": "cad_create_primitive", "arguments": {"document": "FanRotor", "component_name": "Hub", "primitive_type": "cylinder", "parameters": {"radius": 250, "height": 120}}}
    # 第一次：can_auto_repair 为 true 却没有 actions 和 retry_step，违反契约
    bad = {"diagnosis": "半径太小", "strategy": "parameter", "can_auto_repair": True, "actions": []}
    # 第二次：retry_step 只改可调参数 radius，符合契约
    retry_args = json.loads(json.dumps(failed["arguments"]))
    retry_args["parameters"]["radius"] = 260
    good = {
        "diagnosis": "半径太小",
        "strategy": "parameter",
        "can_auto_repair": True,
        "actions": [],
        "retry_step": {"step_id": "s2", "arguments": retry_args},
    }
    gateway_for(FakeGateway(ok(json.dumps(bad)), ok(json.dumps(good))))
    result = run(
        propose_repair(request=REQUEST, failed_step=failed, document="FanRotor", error="boom", settings=make_settings())
    )
    assert result.attempts == 2
    assert result.value["retry_step"]["step_id"] == "s2"


def test_预览自评至少需要一张图():
    with pytest.raises(LLMError, match="预览图"):
        run(review_preview(request=REQUEST, scene_summary="s", images=[], settings=make_settings()))


def test_不支持的图片类型不发送到网关(gateway_for, sleeps):
    gateway = FakeGateway()
    gateway_for(gateway)
    image = ImageInput(media_type="image/gif", data=PNG)
    with pytest.raises(LLMError, match="PNG"):
        run(analyze_scene(request=REQUEST, images=[image], settings=make_settings()))
    assert gateway.requests == []


def test_看图请求把图片作为内容块发送(gateway_for, sleeps):
    gateway = FakeGateway(ok(json.dumps(scene_fixture())))
    gateway_for(gateway)
    run(analyze_scene(request=REQUEST, images=[ImageInput(media_type="image/png", data=PNG)], settings=make_settings()))
    content = gateway.bodies()[0]["messages"][-1]["content"]
    image_parts = [part for part in content if part.get("type") == "image_url"]
    assert len(image_parts) == 1
    assert image_parts[0]["image_url"]["url"].startswith("data:image/png;base64,")


def test_没有SDK时导入包不失败():
    """导入 app.llm 时不应导入 pydantic-ai 或 openai：只在取用 Agent 函数时才导入。

    子进程里屏蔽这些模块再导入，避免影响当前测试进程里已经加载的模块。
    """
    import subprocess
    import sys
    from pathlib import Path

    script = (
        "import sys\n"
        "class Block:\n"
        "    def find_spec(self, name, path, target=None):\n"
        "        if name.split('.')[0] in ('pydantic_ai', 'openai', 'httpx2', 'httpx'):\n"
        "            raise ModuleNotFoundError(name)\n"
        "        return None\n"
        "sys.meta_path.insert(0, Block())\n"
        "import app.llm\n"
        "print(app.llm.LLMError.__name__)\n"
    )
    repo_root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=repo_root, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "LLMError"
