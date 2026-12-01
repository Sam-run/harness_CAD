"""任务记录：状态机、执行字段和读改写。

移植自 lib/jobs.js。存储从 data/jobs/<id>/job.json 改为 JobRepository 协议
（生产环境是 PostgreSQL，见 docs/web-migration.md 6.5）。业务函数的第一个参数是 repository。

与 lib/jobs.js 的差别：
- job.json 的内容存在 jobs.data（jsonb）里；history 同时逐条写入 job_history 表。
- 不再另存 data/scenes、data/plans 副本，scene 和 plan 直接存在任务记录里。
- 同一任务的读改写只在当前进程内串行。多进程部署时，PostgreSQL 实现的 save 要靠行锁或事务保证读改写不交错。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import re
import secrets
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Protocol

# 任务状态
STATES: tuple[str, ...] = (
    "CREATED",
    "ANALYZING",
    "PLANNING",
    "MODELING",
    "VALIDATING",
    "REVIEWING",
    "EXPORTING",
    "COMPLETED",
    "FAILED",
    "REPAIRING",
)

# 允许的转换。失败路径：MODELING/VALIDATING -> FAILED -> REPAIRING -> MODELING
# REVIEWING 是预览自评闸门：校验通过后，预览图还没有被评过（或评出了严重问题、用户还没决定）时停在这里，导出和“完成”都要等它放行。
# 回退：校验、导出或完成之后模型又被修改，旧的校验和导出结果作废，任务回到 MODELING 重新走一遍，所以这几个状态可以回到 MODELING。
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "CREATED": ("ANALYZING", "FAILED"),
    "ANALYZING": ("PLANNING", "FAILED"),
    "PLANNING": ("MODELING", "ANALYZING", "FAILED"),
    "MODELING": ("VALIDATING", "FAILED"),
    "VALIDATING": ("REVIEWING", "EXPORTING", "FAILED", "MODELING"),
    "REVIEWING": ("EXPORTING", "COMPLETED", "FAILED", "MODELING", "VALIDATING"),
    "EXPORTING": ("COMPLETED", "REVIEWING", "FAILED", "MODELING", "VALIDATING"),
    "COMPLETED": ("MODELING", "VALIDATING", "REVIEWING"),
    "FAILED": ("REPAIRING", "ANALYZING"),
    "REPAIRING": ("MODELING", "FAILED"),
}

# job_id 来自模型，使用前必须校验格式。JS 的 ^...$ 不允许结尾换行，这里用 fullmatch 达到同样效果。
JOB_ID_PATTERN = re.compile(r"job-[0-9a-f]{12}")


def execution_defaults() -> dict[str, Any]:
    """执行相关字段的默认值（每次返回新对象）。旧任务记录没有这些字段，load_job 会补上。

    plan_at        计划保存时间。只有这之后提交的 FreeCAD 任务才算这个计划的执行过程
    progress       步骤 ID -> 从 FreeCAD 任务记录推导出的状态（见 progress.js），不由模型上报
    extra_jobs     不属于计划任何一步的 FreeCAD 任务（用户追加的修改、修复动作等）
    repairs        已用掉的自动修复次数；repair_at 是最近一次修复开始的时间
    repair_baseline 修复开始时已经失败的 FreeCAD 任务 ID；只有出现不在其中的新失败，才算修复动作又失败了
    repair_log     每次修复的方案
    plan_history   被重新规划替换掉的旧计划的记录（最近 10 份）
    reviews        预览自评结果
    review_gate    这个计划是否启用预览自评闸门。旧任务记录没有这个字段，按不启用处理，不会被追溯改状态
    review_decision 用户对“预览自评有问题（或自评做不了）”的决定，只对它记录的那一次预览有效
    planning_since Kimi 开始规划的时间（ISO），规划结束或失败时清空
    """
    return {
        "plan_at": None,
        "progress": {},
        "extra_jobs": [],
        "repairs": 0,
        "repair_at": None,
        "repair_baseline": [],
        "repair_log": [],
        "plan_history": [],
        "reviews": [],
        "review_gate": False,
        "review_decision": None,
        "planning_since": None,
    }


class JobError(Exception):
    """任务相关的可预期错误，消息面向用户（中文）。"""


def new_job_id() -> str:
    return f"job-{secrets.token_hex(6)}"


def _now_iso() -> str:
    # 与 JS Date.toISOString() 同格式：毫秒精度、UTC、以 Z 结尾。updated_at 按字符串排序，格式必须一致。
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _check_job_id(job_id: Any) -> str:
    text = str(job_id)
    if not JOB_ID_PATTERN.fullmatch(text):
        raise JobError(f"任务 ID 格式不对：{text[:40]}")
    return text


class JobRepository(Protocol):
    """任务存储。生产实现是 PostgreSQL；测试用 MemoryJobRepository。

    get 和 list 返回的记录是副本，调用方改了不影响存储。
    save 是整条记录的 upsert（jobs.data）。append_history 写一条状态转换记录（job_history）。
    """

    async def get(self, job_id: str) -> dict[str, Any] | None: ...

    async def save(self, job: dict[str, Any]) -> None: ...

    async def append_history(self, job_id: str, entry: dict[str, Any]) -> None: ...

    async def list(self) -> list[dict[str, Any]]: ...


class MemoryJobRepository:
    """内存实现，只用于测试。读写都做深拷贝，行为和数据库一样不共享对象。"""

    def __init__(self) -> None:
        self._jobs: dict[str, dict[str, Any]] = {}
        self._history: dict[str, list[dict[str, Any]]] = {}

    async def get(self, job_id: str) -> dict[str, Any] | None:
        record = self._jobs.get(job_id)
        return None if record is None else copy.deepcopy(record)

    async def save(self, job: dict[str, Any]) -> None:
        self._jobs[job["job_id"]] = copy.deepcopy(job)

    async def append_history(self, job_id: str, entry: dict[str, Any]) -> None:
        self._history.setdefault(job_id, []).append(copy.deepcopy(entry))

    async def list(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(record) for record in self._jobs.values()]

    def history(self, job_id: str) -> list[dict[str, Any]]:
        """测试用：返回 append_history 写入的全部记录。"""
        return copy.deepcopy(self._history.get(job_id, []))


async def create_job(
    repo: JobRepository,
    *,
    request: str,
    session_id: str | None = None,
    image_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    job_id = new_job_id()
    now = _now_iso()
    job: dict[str, Any] = {
        "job_id": job_id,
        "session_id": session_id,
        "state": "CREATED",
        "created_at": now,
        "updated_at": now,
        "request": request,
        "result_stem": job_id,
        "image_ids": list(image_ids) if image_ids is not None else [],
        "scene": None,
        "plan": None,
        "confirmations": [],
        **execution_defaults(),
        "history": [{"at": now, "state": "CREATED"}],
        "error": None,
    }
    await repo.save(job)
    await repo.append_history(job_id, job["history"][0])
    return job


async def load_job(repo: JobRepository, job_id: str) -> dict[str, Any]:
    job_id = _check_job_id(job_id)
    record = await repo.get(job_id)
    if record is None:
        raise JobError(f"没有找到任务 {job_id}")
    return {**execution_defaults(), **record}


async def list_jobs(repo: JobRepository) -> list[dict[str, Any]]:
    """任务摘要列表，按 updated_at 从新到旧排序。ID 格式不对的记录跳过。"""
    summaries: list[dict[str, Any]] = []
    for record in await repo.list():
        job_id = record.get("job_id")
        if not isinstance(job_id, str) or not JOB_ID_PATTERN.fullmatch(job_id):
            continue
        job = {**execution_defaults(), **record}
        request = job.get("request")
        summaries.append(
            {
                "job_id": job["job_id"],
                "state": job["state"],
                "updated_at": job["updated_at"],
                "request": ("" if request is None else str(request))[:60],
            }
        )
    return sorted(summaries, key=lambda item: item["updated_at"], reverse=True)


# 同一个任务的读改写必须串行。每个任务一把锁，没有人持有或等待时删掉，不会越积越多。
# 锁只在当前进程内有效（见模块说明）。
_job_locks: dict[str, list[Any]] = {}  # job_id -> [asyncio.Lock, 持有或等待的人数]


@asynccontextmanager
async def _job_lock(job_id: str) -> AsyncIterator[None]:
    entry = _job_locks.get(job_id)
    if entry is None:
        entry = _job_locks[job_id] = [asyncio.Lock(), 0]
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            del _job_locks[job_id]


MutateFn = Callable[[dict[str, Any]], Any]


async def mutate_job(repo: JobRepository, job_id: str, fn: MutateFn) -> dict[str, Any]:
    """原子地读取、修改并保存任务。

    fn(job) 返回 {"patch": ..., "states": [...], "note": ...}，返回 None 表示不改。fn 可以是普通函数或协程函数。
    states 是要依次经过的状态，每一步都必须符合转换表，否则抛出 JobError，任何东西都不会保存。
    patch 合并进任务记录。返回值是保存后的任务记录。
    """
    job_id = _check_job_id(job_id)
    async with _job_lock(job_id):
        job = await load_job(repo, job_id)
        change = fn(job)
        if inspect.isawaitable(change):
            change = await change
        # 与 JS 的 `if (!change)` 不同：{} 也是一次变更（会刷新 updated_at 并保存），只有 None 才表示不改。
        if change is None:
            return job
        patch = change.get("patch") or {}
        states = change.get("states") or []
        note = change.get("note")
        now = _now_iso()
        new_entries: list[dict[str, Any]] = []
        for state in states:
            if state == job["state"]:
                continue
            if state not in TRANSITIONS.get(job["state"], ()):
                raise JobError(f"任务 {job_id} 不能从 {job['state']} 转到 {state}")
            job["state"] = state
            entry: dict[str, Any] = {"at": now, "state": state}
            if note:
                entry["note"] = note
            job["history"].append(entry)
            new_entries.append(entry)
        job.update(patch)
        job["updated_at"] = now
        await repo.save(job)
        for entry in new_entries:
            await repo.append_history(job_id, entry)
        return job


_UNSET: Any = object()


async def update_job(
    repo: JobRepository,
    job_id: str,
    patch: dict[str, Any] | None = None,
    *,
    state: str = _UNSET,
    note: str | None = None,
) -> dict[str, Any]:
    """保存任务。state 变化必须符合转换表；与当前相同的 state 视为不变。"""

    def change(job: dict[str, Any]) -> dict[str, Any]:
        states = [state] if state is not _UNSET and state != job["state"] else []
        return {"patch": patch or {}, "states": states, "note": note}

    return await mutate_job(repo, job_id, change)


def state_path(from_: str, to: str) -> list[str] | None:
    """从 from_ 到 to 的最短合法状态路径（不含起点）。同一状态返回 []，到不了返回 None。

    REVIEWING 只有两种情况才会出现在路径里：目标就是它，或起点就是它。其余路径绕开它：
    没有启用预览自评闸门的任务（旧任务）不应该在历史里多出一个没发生过的状态。
    """
    if from_ == to:
        return []
    previous: dict[str, str | None] = {from_: None}
    queue: deque[str] = deque([from_])
    while queue:
        current = queue.popleft()
        for nxt in TRANSITIONS.get(current, ()):
            if nxt in previous:
                continue
            if nxt == "REVIEWING" and to != "REVIEWING":
                continue
            previous[nxt] = current
            if nxt == to:
                path: list[str] = []
                at: str | None = to
                while at != from_:
                    assert at is not None
                    path.insert(0, at)
                    at = previous[at]
                return path
            queue.append(nxt)
    return None
