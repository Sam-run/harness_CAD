"""排队位置：node_jobs.queue_ahead 数队列里排在本批之前的步骤。

队列目录用假的 SshSandboxClient.run 模拟，输出格式与节点上 `find -printf '%s\\t%T@\\t%f\\n'` 一致。
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.sandbox.client import CommandResult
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
