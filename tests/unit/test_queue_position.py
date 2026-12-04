"""排队位置：node_jobs.queue_ahead 数队列里排在本批之前的步骤，_wait_for_jobs 把它报告给页面。

队列目录用假的 SshSandboxClient.run 模拟，输出格式与节点上 `find -printf '%s\\t%T@\\t%f\\n'` 一致。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import app.api.build as build_api
from app.sandbox.client import KIND_SANDBOX, CommandResult, SandboxError
from app.services import node_jobs

ROOT = "/opt/freecad-node/data/freecad"
MINE = [f"fc-{index:012x}" for index in range(3)]
OTHER = [f"fc-{index:012x}" for index in range(100, 104)]


class FakeClient:
    """只实现 run：返回预设的队列目录内容。entries 是 (文件名, 修改时间) 列表。"""

    def __init__(self, entries: list[tuple[str, float]] | None = None, *, exit_code: int = 0) -> None:
        self.entries = entries or []
        self.exit_code = exit_code
        self.commands: list[str] = []

    async def run(self, ref: Any, cmd: str, *, timeout_s: int) -> CommandResult:
        self.commands.append(cmd)
        lines = "".join(f"10\t{mtime:.6f}\t{name}\n" for name, mtime in self.entries)
        return CommandResult(self.exit_code, lines, "")


def queue(*pairs: tuple[str, float]) -> FakeClient:
    return FakeClient([(f"{job_id}.json", mtime) for job_id, mtime in pairs])


def ahead(client: FakeClient, job_ids: list[str] = MINE) -> int | None:
    return asyncio.run(node_jobs.queue_ahead(client, ROOT, job_ids))


def test_别人的步骤排在前面时按个数计算() -> None:
    client = queue((OTHER[0], 1.0), (OTHER[1], 2.0), (MINE[0], 3.0), (MINE[1], 3.001), (MINE[2], 3.002))

    assert ahead(client) == 2


def test_本批最靠前的一步在队首时前面没有人() -> None:
    client = queue((MINE[0], 1.0), (MINE[1], 1.001), (OTHER[0], 5.0))

    assert ahead(client) == 0


def test_排在本批之后的别人不算() -> None:
    client = queue((OTHER[0], 1.0), (MINE[0], 2.0), (OTHER[1], 9.0), (OTHER[2], 9.5))

    assert ahead(client) == 1


def test_本批前面的步骤已被领取时以剩下最靠前的一步为准() -> None:
    """本批第一步已经在执行（不在队列里），剩下两步还在排队，前面有 1 个别人的步骤。"""
    client = queue((OTHER[0], 1.0), (MINE[1], 2.0), (MINE[2], 2.001))

    assert ahead(client) == 1


def test_本批没有任何步骤在队列里时返回_None() -> None:
    client = queue((OTHER[0], 1.0))

    assert ahead(client) is None


def test_队列为空或目录不存在时返回_None() -> None:
    assert ahead(queue()) is None
    assert ahead(FakeClient(exit_code=1)) is None


def test_忽略不是任务文件的条目() -> None:
    client = FakeClient(
        [
            (".tmp-abc123", 0.5),
            ("notes.txt", 0.6),
            ("fc-zzzzzzzzzzzz.json", 0.7),
            (f"{OTHER[0]}.json", 1.0),
            (f"{MINE[0]}.json", 2.0),
        ]
    )

    assert ahead(client) == 1


def test_只读目录列表_命令符合节点守卫的白名单() -> None:
    client = queue((MINE[0], 1.0))

    ahead(client)

    assert client.commands == [
        f"find {ROOT}/jobs/queue -mindepth 1 -maxdepth 1 -type f -printf '%s\\t%T@\\t%f\\n'",
    ]


# ---------------------------------------------------------------- 轮询报告


class Script:
    """让 read_result 先返回若干轮"还没有结果"，然后全部完成。"""

    def __init__(self, waiting_polls: int) -> None:
        self.waiting_polls = waiting_polls
        self.polls = 0

    async def read_result(self, client: Any, data_root: str, job_id: str) -> dict[str, Any] | None:
        if job_id == MINE[0]:
            self.polls += 1
        if self.polls <= self.waiting_polls:
            return None
        return {"state": "COMPLETED", "error": None, "result": None}


@pytest.fixture
def patched(monkeypatch: pytest.MonkeyPatch):
    def install(waiting_polls: int, positions: list[Any]) -> None:
        script = Script(waiting_polls)
        remaining = list(positions)

        async def fake_queue_ahead(client: Any, data_root: str, job_ids: Any) -> int | None:
            item = remaining.pop(0) if len(remaining) > 1 else remaining[0]
            if isinstance(item, BaseException):
                raise item
            return item

        monkeypatch.setattr(node_jobs, "read_result", script.read_result)
        monkeypatch.setattr(node_jobs, "queue_ahead", fake_queue_ahead)
        monkeypatch.setattr(build_api, "POLL_INTERVAL_S", 0)

    return install


JOBS = [{"job_id": job_id, "tool": "cad_validate", "index": index} for index, job_id in enumerate(MINE)]


def wait_reporting(reported: list[Any]) -> dict[str, Any]:
    return asyncio.run(build_api._wait_for_jobs(object(), ROOT, JOBS, on_queue=reported.append))


def test_排队期间按间隔报告位置_结束时报告_None(patched) -> None:
    patched(waiting_polls=4, positions=[5, 3, 1])
    reported: list[Any] = []

    out = wait_reporting(reported)

    assert out["ok"] is True
    # 第 1、3、5 轮刷新（QUEUE_REFRESH_EVERY_POLLS=2）：依次得到 5、3、1，最后完成时报告 None。
    assert reported == [5, 3, 1, None]


def test_读取队列失败时不影响建模(patched) -> None:
    patched(waiting_polls=2, positions=[SandboxError("x", kind=KIND_SANDBOX)])
    reported: list[Any] = []

    out = wait_reporting(reported)

    assert out["ok"] is True
    assert reported == [None]


def test_不传_on_queue_时不读队列(patched, monkeypatch: pytest.MonkeyPatch) -> None:
    patched(waiting_polls=2, positions=[0])
    calls: list[Any] = []

    async def spy(client: Any, data_root: str, job_ids: Any) -> int | None:
        calls.append(job_ids)
        return 0

    monkeypatch.setattr(node_jobs, "queue_ahead", spy)

    asyncio.run(build_api._wait_for_jobs(object(), ROOT, JOBS))

    assert calls == []


# ---------------------------------------------------------------- 记录字段


def test_排队位置只在内存里_不写入数据库序列化() -> None:
    from app.services.analysis_jobs import AnalysisTask

    record = AnalysisTask(task_id="build-0123456789ab", session_id="s", kind="build")
    record.queue_ahead = 3

    assert "queue_ahead" not in record.to_dict()
