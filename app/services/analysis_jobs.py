"""看图分析的后台任务（进程内存储）。

分析调用 Kimi 通常要几分钟，同步等待会超过网关超时。这里把分析放到后台 asyncio 任务中运行，
接口立即返回任务 ID，调用方用轮询读取结果。

存储只在当前进程内。服务重启时，正在运行和已完成的任务都会丢失，正在运行的任务不会恢复，
这是有意接受的限制。
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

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
    # 建模任务使用的 FreeCAD 文档名（每次建模唯一），持久化后用于结果页。
    document: str | None = None
    # 规划任务的布局预检结果（规划完成时算一次，之后不重算）。预检只提示，不拦截建模。
    layout_warnings: list[dict[str, Any]] = field(default_factory=list)
    # 发起任务的客户端地址，只给建模准入按客户端计数用。只存在内存里，不写入数据库；
    # 服务重启后运行中的任务本来就会被标为失败，所以不需要恢复。
    client: str = ""
    # 建模任务在节点队列里排在最前面一步之前的步骤数，只是给页面的提示。None 表示还不知道
    # （刚提交、读取失败）或已经没有在排队。同样只存在内存里，不写入数据库。
    queue_ahead: int | None = None
    # 分析任务运行中的阶段（model、validating、saving）和当前是第几次模型调用。
    # 只给页面显示进度，同样只存在内存里，不写入数据库。
    stage: str | None = None
    attempt: int = 1
    # 分析完成后的用时和用量（elapsed_s、attempts、input_tokens、output_tokens），只在内存里。
    stats: dict[str, Any] | None = None
    # 分析任务：用户是否已接受 Scene 里做不到的部分（见 app/services/limitations.py）。没接受不能规划。
    limitations_accepted: bool = False
    # 建模任务：等预览自评放行后才提交的导出（复盘 P5），值是这些步骤在 plan["steps"] 里的起始下标。
    # None 表示交付文件已导出，或这是改动前的旧任务（当时建模时一起导出）。
    pending_export: int | None = None
    # 建模任务：自动自评没有完成时的原因（模型调用失败、预览读不到等），给页面显示。
    review_error: str | None = None
    # 建模任务：自评放行后导出失败的原因。导出失败不影响已建好的模型。
    export_error: str | None = None
    # 建模任务：自评、导出是否正在进行。只给页面显示，不写入数据库；重启后为 False，页面会提供手动重试。
    reviewing: bool = False
    exporting: bool = False

    def to_dict(self) -> dict[str, Any]:
        """序列化为可存入 async_tasks.data 的字典。"""
        return {
            "task_id": self.task_id,
            "session_id": self.session_id,
            "kind": self.kind,
            "status": self.status,
            "result": self.result,
            "error": self.error,
            "finished_at": self.finished_at,
            "plan": self.plan,
            "request": self.request,
            "scene": self.scene,
            "repairs": self.repairs,
            "repair_log": self.repair_log,
            "reviews": self.reviews,
            "review_decision": self.review_decision,
            "document": self.document,
            "layout_warnings": self.layout_warnings,
            "limitations_accepted": self.limitations_accepted,
            "pending_export": self.pending_export,
            "review_error": self.review_error,
            "export_error": self.export_error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AnalysisTask:
        return cls(
            task_id=data["task_id"],
            session_id=data["session_id"],
            kind=data.get("kind", "analysis"),
            status=data.get("status", RUNNING),
            result=data.get("result"),
            error=data.get("error"),
            finished_at=data.get("finished_at"),
            plan=data.get("plan"),
            request=data.get("request", ""),
            scene=data.get("scene"),
            repairs=data.get("repairs", 0),
            repair_log=list(data.get("repair_log") or []),
            reviews=list(data.get("reviews") or []),
            review_decision=data.get("review_decision"),
            document=data.get("document"),
            layout_warnings=list(data.get("layout_warnings") or []),
            # 旧记录没有这个字段，按未接受处理：有限制的旧会话再规划时会被拦一次。
            limitations_accepted=bool(data.get("limitations_accepted", False)),
            # 旧任务没有这个字段，当时建模时一起导出了，按已导出处理。
            pending_export=data.get("pending_export"),
            review_error=data.get("review_error"),
            export_error=data.get("export_error"),
        )


class AnalysisTaskRegistry:
    """保存分析任务的状态。每个应用实例持有一个。

    on_change 可选：状态变化（开始、完成、失败）后以任务记录为参数调用，用于同步到数据库。
    回调抛出的异常只记录，不影响后台任务的结果，避免数据库故障把任务标成失败。
    """

    def __init__(self, on_change: Callable[[AnalysisTask], Awaitable[None]] | None = None) -> None:
        self._tasks: dict[str, AnalysisTask] = {}
        # 持有对 asyncio.Task 的引用，防止后台任务被垃圾回收。
        self._handles: set[asyncio.Task[None]] = set()
        self._on_change = on_change
        self._pending_saves: set[asyncio.Task[None]] = set()

    def restore(self, records: Sequence[AnalysisTask]) -> None:
        """启动时从数据库恢复记录。只放入内存，不触发回调。"""
        for record in records:
            self._tasks[record.task_id] = record

    def set_on_change(self, callback: Callable[[AnalysisTask], Awaitable[None]] | None) -> None:
        """设置状态变化回调。启动恢复完成后再设置，避免恢复本身触发写库。"""
        self._on_change = callback

    def _notify(self, record: AnalysisTask) -> None:
        """在事件循环里异步保存。没有运行中的循环（同步测试）时直接跳过。"""
        if self._on_change is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._save(record))
        self._pending_saves.add(task)
        task.add_done_callback(self._pending_saves.discard)

    def persist(self, record: AnalysisTask) -> None:
        """记录被修改后（例如尺寸写回）调用，把最新结果同步到数据库。写回不能只留在内存里，否则重启后会丢。"""
        self._notify(record)

    async def _save(self, record: AnalysisTask) -> None:
        assert self._on_change is not None
        try:
            await self._on_change(record)
        except Exception:
            logger.exception("异步任务 %s 保存失败", record.task_id)

    async def drain(self) -> None:
        """等待所有进行中的保存完成。测试和关闭服务时使用。"""
        if self._pending_saves:
            await asyncio.gather(*list(self._pending_saves), return_exceptions=True)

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
        self._launch(record, work, fail_message)
        return record

    def spawn(self, work: Callable[[], Awaitable[None]]) -> None:
        """在后台跑一段不改任务状态的工作（建模完成后的自评和导出）。

        work 自己负责把结果写进记录并调用 persist；这里只持有引用，并记录漏掉的异常。
        """

        async def run() -> None:
            try:
                await work()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("后台工作失败")

        handle = asyncio.ensure_future(run())
        self._handles.add(handle)
        handle.add_done_callback(self._handles.discard)

    def _launch(
        self,
        record: AnalysisTask,
        work: Callable[[], Awaitable[Any]],
        fail_message: Callable[[Exception], str],
    ) -> None:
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
                self._notify(record)

        self._notify(record)
        handle = asyncio.ensure_future(run())
        self._handles.add(handle)
        handle.add_done_callback(self._handles.discard)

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

    def count_running(self, kind: str, *, session_id: str | None = None, client: str | None = None) -> int:
        """正在运行的任务数。给出 session_id 或 client 时只数对应的任务。建模准入用它判断并发。"""
        return sum(
            1
            for t in self._tasks.values()
            if t.kind == kind
            and t.status == RUNNING
            and (session_id is None or t.session_id == session_id)
            and (client is None or t.client == client)
        )

    def latest_analysis_record(self, session_id: str) -> AnalysisTask | None:
        """本会话最近一次完成的分析任务。对话按这条记录取 Scene 和待确认尺寸。没有时返回 None。"""
        self._gc()
        candidates = [
            t for t in self._tasks.values()
            if t.session_id == session_id and t.kind == "analysis" and t.status == COMPLETED
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda t: t.finished_at or 0.0)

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
