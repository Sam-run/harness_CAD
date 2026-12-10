"""历史记录页（/?history）的接口：口令登录、所有使用者的会话列表。

* POST /api/history/login：校验口令（环境变量 HISTORY_PASSCODE），通过后写入 cookie aicad_history。
* GET /api/history/sessions：所有使用者的会话，按创建时间从新到旧分页；status 选全部、未删除或已删除。

口令没有配置时，这两个接口和页面都返回 404。带着有效 cookie 的 GET 请求可以只读查看任何会话，
包括已删除的（见 app/api/deps.py 的 get_sessions）。

口令可能很短（例如 4 位数字），所以限制登录失败次数：同一来源 IP 在 10 分钟内最多失败 5 次，
所有来源合计 24 小时内最多失败 50 次。超过后返回 429，等待期间正确的口令也不接受。4 位数字口令按这个速度
平均要约 100 天才能试中。计数保存在进程内存里，重启服务后清零；改口令需要重启，计数也随之清零。
"""

from __future__ import annotations

import hmac
import math
import time
from collections import deque
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, StringConstraints

from app.api.deps import (
    HISTORY_COOKIE,
    HISTORY_COOKIE_MAX_AGE_S,
    PoolDep,
    history_passcode,
    history_token,
    is_history_viewer,
    resolve_settings,
)
from app.db.history import HistoryRepository

WRONG_PASSCODE_MESSAGE = "口令不正确"
NOT_LOGGED_IN_MESSAGE = "请先输入口令"

FAILURES_PER_IP = 5
IP_WINDOW_S = 600
FAILURES_TOTAL = 50
TOTAL_WINDOW_S = 24 * 3600


class LoginBody(BaseModel):
    passcode: Annotated[str, StringConstraints(max_length=200)]


class FailureLimiter:
    """登录失败计数，两个滑动窗口：每个 IP 一个短窗口，全站一个长窗口。

    被拒绝的尝试不计入，全站失败数到上限后所有尝试都被拒绝，所以队列最多 total 条。
    """

    def __init__(
        self,
        *,
        per_ip: int = FAILURES_PER_IP,
        ip_window_s: float = IP_WINDOW_S,
        total: int = FAILURES_TOTAL,
        total_window_s: float = TOTAL_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._per_ip = per_ip
        self._ip_window_s = ip_window_s
        self._total = total
        self._total_window_s = total_window_s
        self._clock = clock
        self._failures: deque[tuple[float, str]] = deque()

    def retry_after(self, ip: str) -> int:
        """还要等多少秒才能再试，0 表示现在可以试。"""
        now = self._clock()
        while self._failures and now - self._failures[0][0] >= self._total_window_s:
            self._failures.popleft()
        waits = [0.0]
        mine = [at for at, who in self._failures if who == ip and now - at < self._ip_window_s]
        if len(mine) >= self._per_ip:
            # 等到最早的那几次失败移出窗口，本 IP 的失败数降到上限以下
            waits.append(mine[len(mine) - self._per_ip] + self._ip_window_s - now)
        if len(self._failures) >= self._total:
            waits.append(self._failures[len(self._failures) - self._total][0] + self._total_window_s - now)
        return math.ceil(max(waits))

    def record(self, ip: str) -> None:
        self._failures.append((self._clock(), ip))


def _wait_text(seconds: int) -> str:
    if seconds < 3600:
        return f"{math.ceil(seconds / 60)} 分钟"
    return f"{math.ceil(seconds / 3600)} 小时"


def _limiter(request: Request) -> FailureLimiter:
    limiter = getattr(request.app.state, "history_limiter", None)
    if limiter is None:
        limiter = FailureLimiter()
        request.app.state.history_limiter = limiter
    return limiter


def require_enabled(request: Request) -> str:
    """返回配置的口令。没有配置时返回 404，不暴露这个功能的存在。"""
    passcode = history_passcode(resolve_settings(request.app))
    if not passcode:
        raise HTTPException(status_code=404, detail="Not Found")
    return passcode


def require_viewer(request: Request, _: Annotated[str, Depends(require_enabled)]) -> None:
    if not is_history_viewer(request):
        raise HTTPException(status_code=401, detail=NOT_LOGGED_IN_MESSAGE)


router = APIRouter(prefix="/api/history", tags=["history"])


@router.post("/login")
async def login(
    body: LoginBody,
    request: Request,
    response: Response,
    passcode: Annotated[str, Depends(require_enabled)],
) -> dict[str, bool]:
    """校验口令，通过后写入历史记录 cookie。cookie 的值由口令派生，不是口令本身。"""
    ip = request.client.host if request.client else "unknown"
    limiter = _limiter(request)
    wait_s = limiter.retry_after(ip)
    if wait_s > 0:
        raise HTTPException(
            status_code=429,
            detail=f"尝试次数太多，请 {_wait_text(wait_s)}后再试",
            headers={"Retry-After": str(wait_s)},
        )
    if not hmac.compare_digest(body.passcode.strip().encode(), passcode.encode()):
        limiter.record(ip)
        raise HTTPException(status_code=401, detail=WRONG_PASSCODE_MESSAGE)
    response.set_cookie(
        HISTORY_COOKIE,
        history_token(passcode),
        max_age=HISTORY_COOKIE_MAX_AGE_S,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return {"ok": True}


@router.get("/sessions")
async def list_history(
    _: Annotated[None, Depends(require_viewer)],
    pool: PoolDep,
    status: Annotated[Literal["all", "active", "deleted"], Query()] = "all",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> dict[str, Any]:
    """所有使用者的会话，最新的在前。deleted 为 True 表示已软删除；counts 是三种状态各自的总数。"""
    repo = HistoryRepository(pool)
    return {
        "sessions": await repo.list(status=status, limit=limit, offset=offset),
        "counts": await repo.counts(),
        "limit": limit,
        "offset": offset,
    }
