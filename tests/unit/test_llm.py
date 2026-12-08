"""Kimi 模型层测试：重试策略、请求参数和错误脱敏。

全部用 httpx2.MockTransport 代替网络，不需要真实密钥，也不访问任何地址。
异步用例用 asyncio.run 运行，与 tests/unit 其他文件一致。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx2
import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import BinaryContent

from app.config import Settings
from app.llm import client as client_module
from app.llm import transport as transport_module
from app.llm.client import kimi_model, model_settings, require_config, to_llm_error
from app.llm.errors import ERROR_TEXT_LIMIT, LLMError, brief_message, redact
from app.llm.transport import RETRY_MAX_DELAY_S, RetryingTransport, retry_delay_s

BASE_URL = "https://gateway.example.test/v1"
API_KEY = "sk-kimi-SECRET-TEST-VALUE-9f8e7d"
MODEL = "kimi-k3.1-pro"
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


async def ask(settings: Settings, *, content: Any = "你好", timeout_s: float = 300.0, max_tokens: int = 8000) -> str:
    """走线上 run_turn 同样的路径：kimi_model 加普通 Agent，异常交给 to_llm_error 转成中文 LLMError。"""
    secrets = (settings.llm_base_url.strip(), settings.llm_api_key.get_secret_value())
    failure: LLMError | None = None
    try:
        async with kimi_model(timeout_s=timeout_s, settings=settings) as model:
            result = await Agent(output_type=str).run(
                content,
                model=model,
                model_settings=model_settings(max_tokens=max_tokens, temperature=None, thinking=settings.thinking_enabled),
            )
    except Exception as exc:  # noqa: BLE001  与 run_turn 一样，统一在 to_llm_error 里分类
        failure = to_llm_error(exc, secrets=secrets, timeout_s=timeout_s)
    if failure is not None:
        raise failure from None
    return result.output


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


def test_请求体使用max_completion_tokens且带thinking且没有temperature(gateway_for, sleeps):
    gateway = FakeGateway(ok("好的"))
    gateway_for(gateway)
    result = run(ask(make_settings()))
    body = gateway.bodies()[0]
    assert body["max_completion_tokens"] == 8000
    assert "max_tokens" not in body
    assert body["thinking"] == {"type": "disabled"}
    assert "temperature" not in body
    assert "response_format" not in body
    assert body["model"] == MODEL
    assert result == "好的"


def test_开启思考后请求体不含thinking字段(gateway_for, sleeps):
    gateway = FakeGateway(ok("好的"))
    gateway_for(gateway)
    run(ask(make_settings(ai_cad_thinking="enabled")))
    assert "thinking" not in gateway.bodies()[0]


def test_调用方给的超时传到传输层(monkeypatch: pytest.MonkeyPatch, gateway_for, sleeps):
    seen: dict[str, float] = {}
    real = client_module.RetryingTransport

    def spy(wrapped: Any, *, timeout_s: float, **kwargs: Any) -> RetryingTransport:
        seen["timeout"] = timeout_s
        return real(wrapped, timeout_s=timeout_s, **kwargs)

    monkeypatch.setattr(client_module, "RetryingTransport", spy)
    gateway_for(FakeGateway(ok("好的")))
    run(ask(make_settings(), timeout_s=123.0))
    assert seen["timeout"] == 123.0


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
    gateway = FakeGateway(fail(429, headers={"retry-after": "7"}), ok("好的"))
    gateway_for(gateway)
    result = run(ask(make_settings()))
    assert len(gateway.requests) == 2
    assert sleeps == [7.0]
    assert result == "好的"


@pytest.mark.parametrize("status", [502, 503, 504])
def test_网关错误重试一次(gateway_for, sleeps, status: int):
    gateway = FakeGateway(fail(status), ok("好的"))
    gateway_for(gateway)
    run(ask(make_settings()))
    assert len(gateway.requests) == 2
    assert sleeps == [2.0]


def test_重试后仍失败时只请求两次(gateway_for, sleeps):
    gateway = FakeGateway(fail(503), fail(503))
    gateway_for(gateway)
    with pytest.raises(LLMError, match="HTTP 503"):
        run(ask(make_settings()))
    assert len(gateway.requests) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 500])
def test_其他状态码不重试(gateway_for, sleeps, status: int):
    gateway = FakeGateway(fail(status))
    gateway_for(gateway)
    with pytest.raises(LLMError):
        run(ask(make_settings()))
    assert len(gateway.requests) == 1
    assert sleeps == []


def test_连接失败重试一次(gateway_for, sleeps):
    gateway = FakeGateway(httpx2.ConnectError("refused"), ok("好的"))
    gateway_for(gateway)
    run(ask(make_settings()))
    assert len(gateway.requests) == 2
    assert sleeps == [2.0]


def test_连接失败两次后报中文错误(gateway_for, sleeps):
    gateway = FakeGateway(httpx2.ConnectError("refused"), httpx2.ConnectError("refused"))
    gateway_for(gateway)
    with pytest.raises(LLMError, match="连接失败"):
        run(ask(make_settings()))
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
        run(ask(make_settings()))
    message = str(info.value)
    assert "HTTP 400" in message
    assert API_KEY not in message
    assert BASE_URL not in message


def test_HTTP错误的网关摘要不超过200个字符(gateway_for, sleeps):
    gateway_for(FakeGateway(fail(400, {"error": {"message": "长" * 500}})))
    with pytest.raises(LLMError) as info:
        run(ask(make_settings()))
    reason = str(info.value).split("：", 1)[1]
    assert len(reason) == ERROR_TEXT_LIMIT


def test_连接超时不重试(gateway_for, sleeps):
    """连接阶段的超时也属于超时，按规则不重试。"""
    gateway = FakeGateway(httpx2.ConnectTimeout("connect timed out"), ok("好的"))
    gateway_for(gateway)
    with pytest.raises(LLMError, match="超时"):
        run(ask(make_settings()))
    assert len(gateway.requests) == 1
    assert sleeps == []



def test_连接失败的错误信息不含地址和密钥(gateway_for, sleeps):
    gateway_for(FakeGateway(httpx2.ConnectError(f"cannot reach {BASE_URL}"), httpx2.ConnectError("again")))
    with pytest.raises(LLMError) as info:
        run(ask(make_settings()))
    assert BASE_URL not in str(info.value)
    assert API_KEY not in str(info.value)


def test_超时错误用中文且不含地址(gateway_for, sleeps):
    gateway_for(FakeGateway(httpx2.ReadTimeout(f"timed out {BASE_URL}")))
    with pytest.raises(LLMError, match="超时") as info:
        run(ask(make_settings()))
    assert BASE_URL not in str(info.value)


# ---------------------------------------------------------------- 图片与截断


def test_图片作为内容块发送(gateway_for, sleeps):
    gateway = FakeGateway(ok("好的"))
    gateway_for(gateway)
    run(ask(make_settings(), content=["看这张图", BinaryContent(data=PNG, media_type="image/png")]))
    content = gateway.bodies()[0]["messages"][-1]["content"]
    image_parts = [part for part in content if part.get("type") == "image_url"]
    assert len(image_parts) == 1
    assert image_parts[0]["image_url"]["url"].startswith("data:image/png;base64,")


def test_截断的回答直接报中文错误(gateway_for, sleeps):
    gateway_for(FakeGateway(ok("", finish_reason="length")))
    with pytest.raises(LLMError, match="长度上限"):
        run(ask(make_settings()))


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
