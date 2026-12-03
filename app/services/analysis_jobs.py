"""看图分析的后台任务（进程内存储）。

分析调用 Kimi 通常要几分钟，同步等待会超过网关超时。这里把分析放到后台 asyncio 任务中运行，
接口立即返回任务 ID，调用方用轮询读取结果。

存储只在当前进程内。服务重启时，正在运行和已完成的任务都会丢失，正在运行的任务不会恢复，
这是有意接受的限制。
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"

# 已结束的任务保留的时长（秒），超过后清理，避免内存无限增长。
RETENTION_S = 3600.0
_PREFIX = {"analysis": "ana", "plan": "plan", "build": "build"}
INTERRUPTED_MESSAGE = "服务已重启或停止，分析未完成，请重新提交"


@dataclass
class AnalysisTask:
    task_id: str
    session_id: str
    kind: str = "analysis"
    status: str = RUNNING
    result: Any = None
    error: str | None = None
    finished_at: float | None = None
    plan: dict[str, Any] | None = None
    # 建模任务的需求原文和 Scene，修复与预览自评使用。
    request: str = ""
    scene: dict[str, Any] | None = None
    # 建模任务的修复次数和修复记录，修复上限见 app/services/node_review.py 的 MAX_REPAIRS。
    repairs: int = 0
    repair_log: list[dict[str, Any]] = field(default_factory=list)
    # 预览自评记录，最多保留最近 10 条。
    reviews: list[dict[str, Any]] = field(default_factory=list)
    # 用户对预览自评的决定（accepted 或 skipped），None 表示还没有决定。
    review_decision: str | None = None


class AnalysisTaskRegistry:
    """保存分析任务的状态。每个应用实例持有一个。"""

    def __init__(self) -> None:
        self._tasks: dict[str, AnalysisTask] = {}
        # 持有对 asyncio.Task 的引用，防止后台任务被垃圾回收。
        self._handles: set[asyncio.Task[None]] = set()

    def _gc(self) -> None:
        now = time.time()
        expired = [
            tid for tid, t in self._tasks.items() if t.finished_at is not None and now - t.finished_at > RETENTION_S
        ]
        for tid in expired:
            del self._tasks[tid]

    def start(
        self,
        session_id: str,
        work: Callable[[], Awaitable[Any]],
        fail_message: Callable[[Exception], str],
        *,
        kind: str = "analysis",
    ) -> AnalysisTask:
        """启动后台任务。work 返回结果；失败时用 fail_message 生成给用户的固定文案。

        kind 决定任务 ID 前缀：analysis -> ana-，plan -> plan-，build -> build-。
        """
        self._gc()
        prefix = _PREFIX[kind]
        task_id = f"{prefix}-{secrets.token_hex(6)}"
        record = AnalysisTask(task_id=task_id, session_id=session_id, kind=kind)
        self._tasks[task_id] = record

        async def run() -> None:
            try:
                record.result = await work()
                record.status = COMPLETED
            except asyncio.CancelledError:
                record.status = FAILED
                record.error = INTERRUPTED_MESSAGE
                raise
            except Exception as exc:  # noqa: BLE001 - 所有失败都转成固定文案，不暴露内部异常
                record.status = FAILED
                record.error = fail_message(exc)
            finally:
                record.finished_at = time.time()

        handle = asyncio.ensure_future(run())
        self._handles.add(handle)
        handle.add_done_callback(self._handles.discard)
        return record

    def add_completed(self, session_id: str, kind: str, result: Any) -> AnalysisTask:
        """直接放入一条已完成的记录，不启动后台任务。只给测试和固定数据使用。"""
        self._gc()
        prefix = _PREFIX[kind]
        task_id = f"{prefix}-{secrets.token_hex(6)}"
        record = AnalysisTask(
            task_id=task_id,
            session_id=session_id,
            kind=kind,
            status=COMPLETED,
            result=result,
            finished_at=time.time(),
        )
        self._tasks[task_id] = record
        return record

    def latest_plan(self, session_id: str) -> dict[str, Any] | None:
        """本会话最近一次完成的规划（check_plan 通过的 plan）。没有时返回 None。"""
        record = self.latest_plan_record(session_id)
        return None if record is None else record.result

    def latest_plan_record(self, session_id: str) -> AnalysisTask | None:
        """本会话最近一次完成的规划任务整条记录，包含需求与 Scene。没有时返回 None。"""
        self._gc()
        plans = [
            t for t in self._tasks.values()
            if t.session_id == session_id and t.kind == "plan" and t.status == COMPLETED
        ]
        if not plans:
            return None
        return max(plans, key=lambda t: t.finished_at or 0.0)

    def get(self, task_id: str, session_id: str) -> AnalysisTask | None:
        """只返回属于该会话的任务。其他会话的任务视为不存在。"""
        self._gc()
        record = self._tasks.get(task_id)
        if record is None or record.session_id != session_id:
            return None
        return record
