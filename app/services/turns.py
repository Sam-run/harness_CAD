"""进行中的对话轮次（docs/agent-chat-redesign.md 4.5）。

轮次在后台任务里运行，不绑定在 HTTP 连接上：连接断开不会取消它，页面可以用 Last-Event-ID 重连续传。
事件先写数据库，再放进内存里的订阅队列，所以读者要么从库里补历史，要么从队列里接实时，两者之间用 seq 衔接，不丢不重。

同一会话同一时刻只有一个进行中的轮次：start 在没有 await 的区间内检查并登记，并发请求不会同时通过。
进程内的锁只覆盖单进程部署（当前就是一个 uvicorn 进程）；多进程部署时需要换成数据库行锁。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.db.turn_events import TERMINAL_TYPES

logger = logging.getLogger(__name__)

PING_INTERVAL_S = 15.0
BUSY_MESSAGE = "上一条消息还在处理中，请等它结束后再发送"
INTERRUPTED_MESSAGE = "上次的回复被中断，可以重新发送"
CANCELLED_MESSAGE = "已停止"

Sink = Callable[[str, str, int, dict[str, Any]], Awaitable[None]]


class TurnBusy(Exception):
    """同一会话已有进行中的轮次。"""


def new_turn_id() -> str:
    return f"turn-{secrets.token_hex(8)}"


@dataclass
class Turn:
    session_id: str
    turn_id: str
    seq: int = 0
    finished: bool = False
    task: asyncio.Task[None] | None = None
    subscribers: list[asyncio.Queue[tuple[int, dict[str, Any]] | None]] = field(default_factory=list)
    pending: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    shutting_down: bool = False


class TurnRegistry:
    """会话到进行中轮次的映射。完成的轮次在短时间内保留，让刚连上的读者还能取到终态事件。"""

    def __init__(self, sink: Sink | None = None) -> None:
        self._active: dict[str, Turn] = {}
        self._by_id: dict[str, Turn] = {}
        self._sink = sink
        self._write_lock = asyncio.Lock()

    def active(self, session_id: str) -> Turn | None:
        turn = self._active.get(session_id)
        return turn if turn is not None and not turn.finished else None

    def get(self, turn_id: str) -> Turn | None:
        return self._by_id.get(turn_id)

    def start(self, session_id: str, work: Callable[[Callable[[dict[str, Any]], None]], Awaitable[None]]) -> Turn:
        """登记并启动一轮。work 接收一个同步的 emit 回调。会话已有进行中的轮次时抛 TurnBusy。

        调用方在检查和 start 之间不能有 await。
        """
        if self.active(session_id) is not None:
            raise TurnBusy(BUSY_MESSAGE)
        turn = Turn(session_id=session_id, turn_id=new_turn_id())
        self._active[session_id] = turn
        self._by_id[turn.turn_id] = turn
        turn.task = asyncio.ensure_future(self._run(turn, work))
        return turn

    async def _run(self, turn: Turn, work: Callable[[Callable[[dict[str, Any]], None]], Awaitable[None]]) -> None:
        emitted: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        pump = asyncio.ensure_future(self._pump(turn, emitted))
        try:
            await work(emitted.put_nowait)
        except asyncio.CancelledError:
            # 用户点停止是"已停止"；服务关闭时的取消是"被中断"，两者页面提示不同
            if turn.shutting_down:
                emitted.put_nowait({"type": "error", "message": INTERRUPTED_MESSAGE, "interrupted": True})
            else:
                emitted.put_nowait({"type": "error", "message": CANCELLED_MESSAGE, "cancelled": True})
        except Exception:
            logger.exception("对话轮次异常结束")
            emitted.put_nowait({"type": "error", "message": "对话处理失败，请稍后重试"})
        finally:
            emitted.put_nowait(None)
            # 事件写库失败时 pump 会抛异常，但轮次仍要收尾
            with contextlib.suppress(Exception):
                await asyncio.shield(pump)
            turn.finished = True
            for queue in turn.subscribers:
                queue.put_nowait(None)
            turn.subscribers.clear()

    async def _pump(self, turn: Turn, emitted: asyncio.Queue[dict[str, Any] | None]) -> None:
        """按顺序把事件写库并分发给订阅者。"""
        terminal_seen = False
        while (event := await emitted.get()) is not None:
            if terminal_seen:
                continue
            terminal_seen = event.get("type") in TERMINAL_TYPES
            turn.seq += 1
            item = (turn.seq, event)
            if self._sink is not None:
                try:
                    await self._sink(turn.session_id, turn.turn_id, turn.seq, event)
                except Exception:
                    logger.exception("事件写库失败")
            turn.pending.append(item)
            for queue in turn.subscribers:
                queue.put_nowait(item)

    def cancel(self, session_id: str, turn_id: str) -> bool:
        """取消进行中的轮次。轮次不存在、已结束或不属于该会话返回 False。"""
        turn = self.active(session_id)
        if turn is None or turn.turn_id != turn_id or turn.task is None:
            return False
        turn.task.cancel()
        return True

    async def subscribe(self, turn: Turn, after: int, history: Callable[[int], Awaitable[list[tuple[int, dict[str, Any]]]]]) -> AsyncIterator[tuple[int, dict[str, Any]] | None]:
        """读取 after 之后的事件：先从库里补，再接实时。产出 None 表示这一刻没有新事件（用来发保活）。

        先登记订阅队列再读库，两步之间到的事件会进队列；队列里 seq 不大于已补发的丢掉，所以不丢不重。
        轮次结束且事件取完后迭代结束。
        """
        queue: asyncio.Queue[tuple[int, dict[str, Any]] | None] = asyncio.Queue()
        if not turn.finished:
            turn.subscribers.append(queue)
        sent = after
        try:
            for seq, event in await history(after):
                sent = max(sent, seq)
                yield seq, event
            # 没有写库（sink 为空）或写库失败时，库里没有的事件从内存里补
            for seq, event in list(turn.pending):
                if seq > sent:
                    sent = seq
                    yield seq, event
            if turn.finished:
                return
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=PING_INTERVAL_S)
                except TimeoutError:
                    yield None
                    continue
                if item is None:
                    return
                if item[0] > sent:
                    sent = item[0]
                    yield item
        finally:
            with contextlib.suppress(ValueError):
                turn.subscribers.remove(queue)

    async def drain(self) -> None:
        """关闭时取消并等待全部进行中的轮次。"""
        running = [t for t in self._active.values() if t.task is not None and not t.finished]
        for turn in running:
            turn.shutting_down = True
            turn.task.cancel()  # type: ignore[union-attr]
        tasks = [t.task for t in running]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
