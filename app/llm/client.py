"""Kimi 客户端：把 app/config.py 的设置变成 pydantic-ai 模型，并统一错误。对应 lib/kimi.js 的 chat()。

模型走 Moonshot 的 OpenAI 兼容网关（chat/completions）。请求参数和 lib/kimi.js 保持一致：
* 长度上限用 max_completion_tokens，不用 max_tokens；
* 默认发送 thinking: {type: disabled}，只有 ai_cad_thinking=enabled 时才不发（由网关使用默认值）；
* temperature 只在调用方显式传入时才发送。
pydantic-ai 自带的 Kimi 提供方会把关闭思考写成 reasoning_effort，并附加 response_format，
两者都与 lib/kimi.js 不同，所以这里用通用的 OpenAI 兼容提供方，并手动设置 profile。

密钥只在构造客户端时取值。错误信息只含中文说明、HTTP 状态码和脱敏后的网关摘要。
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx2
from openai import AsyncOpenAI
from pydantic_ai import Agent
from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelConnectionError,
    ModelEmptyResponseError,
    ModelHTTPError,
    ModelInvalidResponseError,
    ModelTimeoutError,
    OutputTokenLimitExceeded,
    UnexpectedModelBehavior,
)
from pydantic_ai.models import create_async_httpx2_client
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from app.config import Settings, get_settings
from app.llm.errors import LLMError, OutputRejected, brief_message
from app.llm.transport import RetryingTransport
from app.observability import cls as cls_log

# 每类请求的长度上限和超时（秒），数值来自 lib/kimi.js
VISION_MAX_TOKENS = 8000
VISION_TIMEOUT_S = 300.0
PLAN_MAX_TOKENS = 8000
PLAN_TIMEOUT_S = 180.0
# 预览自评和修复共用这组上限
REVIEW_MAX_TOKENS = 3000
REVIEW_TIMEOUT_S = 180.0
# 未指定时的默认值（与看图分析相同）
DEFAULT_MAX_TOKENS = VISION_MAX_TOKENS
DEFAULT_TIMEOUT_S = VISION_TIMEOUT_S

# 输出的语义校验最多尝试的次数（首次 + 1 次修正），对应 lib/analysis.js 的 MAX_ATTEMPTS
MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class CallResult:
    """一次成功调用的原始结果：通过校验的输出，以及用量。"""

    value: dict[str, Any]
    # 模型被调用的次数，最多 MAX_ATTEMPTS
    requests: int
    input_tokens: int
    output_tokens: int


def require_config(settings: Settings) -> tuple[str, str]:
    """检查 Kimi 的三个必填配置，返回 (地址, 模型名)。

    缺任一项就抛 LLMError，消息列出缺的变量名，不含任何值。
    """
    base_url = settings.llm_base_url.strip()
    model_name = settings.llm_model.strip()
    missing = []
    if not base_url:
        missing.append("KIMI_BASE_URL")
    if not model_name:
        missing.append("KIMI_MODEL")
    # 密钥只为判断是否为空而取值，不保存、不返回
    if not settings.llm_api_key.get_secret_value().strip():
        missing.append("KIMI_API_KEY")
    if missing:
        raise LLMError(
            f"缺少 Kimi 配置：{'、'.join(missing)}。请在启动服务之前设置这些环境变量（密钥只从环境变量读取）"
        )
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise LLMError("KIMI_BASE_URL 必须是 http 或 https 地址")
    return base_url, model_name


def _make_base_transport() -> httpx2.AsyncBaseTransport:
    """真正发请求的底层传输。测试中可以替换为 httpx2.MockTransport，避免访问网络。"""
    return httpx2.AsyncHTTPTransport()


def _profile() -> OpenAIModelProfile:
    """Kimi 网关的模型 profile。

    supports_json_object_output=False：不发送 response_format，输出格式由提示词约束，与 lib/kimi.js 一致。
    """
    return OpenAIModelProfile(
        openai_chat_supports_max_completion_tokens=True,
        supports_json_object_output=False,
    )


@asynccontextmanager
async def kimi_model(*, timeout_s: float, settings: Settings) -> AsyncIterator[OpenAIChatModel]:
    """创建一次调用使用的模型。退出上下文时关闭 HTTP 客户端。

    每次调用都新建客户端，因为超时是按调用设置的。
    """
    base_url, model_name = require_config(settings)
    # 密钥只在这里取值，用于构造客户端
    api_key = settings.llm_api_key.get_secret_value()
    transport = RetryingTransport(_make_base_transport(), timeout_s=timeout_s)
    http_client = create_async_httpx2_client(
        timeout=httpx2.Timeout(timeout_s, connect=5.0),
        transport=transport,
    )
    try:
        # max_retries=0：关闭 OpenAI SDK 自己的重试，重试只由 RetryingTransport 负责
        client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            http_client=http_client,
            max_retries=0,
            timeout=timeout_s,
        )
        provider = OpenAICompatibleProvider("kimi", openai_client=client)
        yield OpenAIChatModel(model_name, provider=provider, profile=_profile())
    finally:
        await http_client.aclose()


def model_settings(*, max_tokens: int, temperature: float | None, thinking: bool) -> dict[str, Any]:
    """本次调用的模型参数，对应 lib/kimi.js 的 chat() 请求体中的字段。"""
    params: dict[str, Any] = {"max_tokens": max_tokens}
    # 部分 Kimi 模型只接受固定的 temperature，所以只有调用方显式传入时才发送
    if temperature is not None:
        params["temperature"] = temperature
    # 推理模型默认长时间思考，关闭后响应明显更快。开启时不发送，由网关使用默认值
    if not thinking:
        params["extra_body"] = {"thinking": {"type": "disabled"}}
    return params


def _to_llm_error(exc: Exception, *, secrets: tuple[str, ...], timeout_s: float) -> LLMError:
    """把 pydantic-ai 或 OpenAI SDK 的异常转成中文的 LLMError。

    不使用 str(exc)：它可能含有网关地址或密钥。只用异常的类型、状态码和脱敏后的网关摘要。
    """
    if isinstance(exc, OutputTokenLimitExceeded):
        return LLMError("Kimi 的回答超出长度上限，没有生成内容，请重试；如果反复出现，请缩小任务范围")
    if isinstance(exc, ContentFilterError):
        return LLMError("Kimi 的内容过滤拦截了这次回答")
    if isinstance(exc, UnexpectedModelBehavior) and str(exc).startswith("Exceeded maximum output retries"):
        return OutputRejected(f"Kimi 连续 {MAX_ATTEMPTS} 次输出都没有通过校验")
    # 超时是 ModelConnectionError 的子类，必须先判断
    if isinstance(exc, ModelTimeoutError):
        return LLMError(f"Kimi 响应超时（{round(timeout_s)} 秒）")
    if isinstance(exc, ModelConnectionError):
        return LLMError("Kimi 服务连接失败，请稍后重试")
    if isinstance(exc, ModelHTTPError):
        reason = brief_message(exc.body, secrets)
        return LLMError(f"Kimi 服务返回 HTTP {exc.status_code}" + (f"：{reason}" if reason else ""))
    if isinstance(exc, ModelEmptyResponseError):
        return LLMError("Kimi 没有返回内容")
    if isinstance(exc, ModelInvalidResponseError):
        return LLMError("Kimi 服务返回的内容格式不正确")
    return LLMError("Kimi 服务调用失败")


def _user_text(user: Sequence[Any]) -> str:
    """用户消息里的文字部分（图片不记录，只记占位）。"""
    parts = []
    for item in user:
        parts.append(item if isinstance(item, str) else "[图片]")
    return "\n".join(parts)


def _raw_responses(messages: Sequence[Any]) -> list[str]:
    """每一轮模型的原始文字输出，按时间顺序。只取文本部分，工具调用不记录。"""
    from pydantic_ai.messages import ModelResponse, TextPart

    out: list[str] = []
    for message in messages:
        if isinstance(message, ModelResponse):
            text = "".join(part.content for part in message.parts if isinstance(part, TextPart))
            out.append(text)
    return out


def _raw_responses_from_exc(exc: Exception) -> list[str]:
    """异常路径只能拿到 pydantic-ai 给的错误正文（不是每轮的原始输出，那些在 kimi_raw_output 里）。"""
    body = getattr(exc, "body", None)
    message = getattr(exc, "message", None)
    return [str(x) for x in (message, body) if x]


async def call_agent(
    agent: Agent[Any, Any],
    *,
    user: list[Any],
    instructions: str,
    deps: Any,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    temperature: float | None = None,
    settings: Settings | None = None,
) -> CallResult:
    """用指定的 Agent 完成一次结构化调用，失败时抛出 LLMError。

    user 是用户消息（文字和图片的列表），instructions 是系统提示，deps 是 Agent 的依赖对象。
    temperature 默认不发送；目前的配置里没有对应项，只有调用方显式传入时才发送。
    取消（asyncio.CancelledError）不在这里捕获，会立即向上传递。
    """
    settings = settings if settings is not None else get_settings()
    # 只用于脱敏错误信息：地址和密钥都不能出现在错误里
    secrets = (settings.llm_base_url.strip(), settings.llm_api_key.get_secret_value())
    failure: LLMError | None = None
    started = time.monotonic()
    try:
        async with kimi_model(timeout_s=timeout_s, settings=settings) as model:
            result = await agent.run(
                user,
                model=model,
                instructions=instructions,
                deps=deps,
                model_settings=model_settings(
                    max_tokens=max_tokens,
                    temperature=temperature,
                    thinking=settings.thinking_enabled,
                ),
            )
    except LLMError as exc:
        cls_log.emit("kimi_call", ok=False, error=str(exc), elapsed_s=round(time.monotonic() - started, 2))
        raise
    except Exception as exc:  # noqa: BLE001 — SDK 与 pydantic-ai 的异常类型很多，统一在 _to_llm_error 里分类
        # 原始异常可能含有网关返回的内容（其中可能带着密钥或地址）。只保留转换后的中文错误，
        # 并在 except 块结束后抛出，这样原始异常不会成为新异常的 __context__。
        failure = _to_llm_error(exc, secrets=secrets, timeout_s=timeout_s)
        # 上报用的错误原因与中文错误一致，不含原始异常内容。
        # 校验失败的每一轮原始输出已在 agents._parse_output 中单独上报（kimi_raw_output）。
        cls_log.emit(
            "kimi_call",
            ok=False,
            error=str(failure),
            error_type=type(exc).__name__,
            elapsed_s=round(time.monotonic() - started, 2),
            model=settings.llm_model,
        )
    if failure is not None:
        raise failure from None

    cls_log.emit(
        "kimi_call",
        ok=True,
        elapsed_s=round(time.monotonic() - started, 2),
        model=settings.llm_model,
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
        instructions_chars=len(instructions),
        user_prompt=_user_text(user),
        raw_responses=_raw_responses(result.all_messages()),
    )

    usage = result.usage
    return CallResult(
        value=result.output,
        requests=usage.requests,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
    )
