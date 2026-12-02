"""HTTP 传输层：每次尝试的总时限，以及网络层重试。对应 lib/kimi.js 的超时与重试策略。

重试放在传输层，而不是 Agent 层：Agent 的重试只针对输出校验失败。
OpenAI SDK 自带的重试必须关掉（AsyncOpenAI(max_retries=0)），否则同一次请求会被重试两次。
"""

from __future__ import annotations

import asyncio
import math

import httpx2

# 只重试“请求很可能没有被处理”的失败：连接失败、429、502、503、504。
RETRY_STATUSES = frozenset({429, 502, 503, 504})
MAX_NETWORK_RETRIES = 1
RETRY_BASE_DELAY_S = 2.0
RETRY_MAX_DELAY_S = 15.0


async def _sleep(seconds: float) -> None:
    """重试前的等待。单独成函数，测试可以替换它而不真的等待。"""
    await asyncio.sleep(seconds)


def retry_delay_s(
    response: httpx2.Response | None,
    attempt: int,
    *,
    base_s: float = RETRY_BASE_DELAY_S,
    max_s: float = RETRY_MAX_DELAY_S,
) -> float:
    """返回重试前要等的秒数。

    网关在 Retry-After 里给了非负秒数就用它；没有、为空或不是有效数字时，按指数退避 base_s * 2^attempt。
    两种结果都不超过 max_s。
    """
    wanted = base_s * 2**attempt
    raw = response.headers.get("retry-after") if response is not None else None
    if raw is not None and raw.strip():
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if math.isfinite(value) and value >= 0:
            wanted = value
    return min(wanted, max_s)


class RetryingTransport(httpx2.AsyncBaseTransport):
    """包住真正发请求的传输层，给每次尝试设总时限，并按规则重试。

    每次尝试（包括读完响应体）都受 timeout_s 限制。超时后不重试，抛出 httpx2.ReadTimeout，
    由 OpenAI SDK 和 pydantic-ai 转成超时错误。每次尝试各有完整时限，与 lib/kimi.js 的 AbortSignal.timeout 一致。

    可重试：连接失败（ConnectError）、429、502、503、504，最多 retries 次。
    不重试：超时（包括连接阶段的超时）、500、其他 4xx。
    取消（asyncio.CancelledError）不捕获，立即向上传递，退避期间也一样。
    """

    def __init__(
        self,
        wrapped: httpx2.AsyncBaseTransport,
        *,
        timeout_s: float,
        retries: int = MAX_NETWORK_RETRIES,
    ) -> None:
        self._wrapped = wrapped
        self._timeout_s = timeout_s
        self._retries = retries

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        attempt = 0
        while True:
            try:
                response = await self._send_within_deadline(request)
            except httpx2.ConnectError:
                if attempt >= self._retries:
                    raise
                delay = retry_delay_s(None, attempt)
            else:
                if response.status_code not in RETRY_STATUSES or attempt >= self._retries:
                    return response
                delay = retry_delay_s(response, attempt)
                await response.aclose()
            await _sleep(delay)
            attempt += 1

    async def _send_within_deadline(self, request: httpx2.Request) -> httpx2.Response:
        """发送一次请求，并把响应体读完，整个过程不超过 timeout_s。"""
        try:
            return await asyncio.wait_for(self._send_and_read(request), timeout=self._timeout_s)
        except TimeoutError:
            raise httpx2.ReadTimeout(f"Kimi 请求超过 {self._timeout_s:g} 秒", request=request) from None

    async def _send_and_read(self, request: httpx2.Request) -> httpx2.Response:
        response = await self._wrapped.handle_async_request(request)
        await response.aread()
        return response

    async def aclose(self) -> None:
        await self._wrapped.aclose()
