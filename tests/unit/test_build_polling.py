"""建模轮询 _wait_for_jobs：只读未结束的步骤，传输失败先重试再放弃。

节点读取用假函数替换，不访问 SSH，也不真的等待：POLL_INTERVAL_S 改成 0。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

import app.api.build as build_api
from app.sandbox.client import KIND_CONFIG, KIND_SANDBOX, KIND_TIMEOUT, SandboxError

ROOT = "/opt/freecad-node/data/freecad"
JOBS = [
    {"job_id": f"fc-{index:012x}", "tool": tool, "index": index}
    for index, tool in enumerate(["cad_create_document", "cad_create_primitive", "cad_validate"])
]


class FakeNode:
    """按作业 ID 给出读取结果的假节点。script 里每个作业是一串结果，读一次取一个，取完后重复最后一个。

    结果可以是：None（还没有结果文件）、状态字符串（该状态的结果）、异常实例（读取时抛出）。
    """

    def __init__(self, script: dict[str, list[Any]]) -> None:
        self.script = {job_id: list(items) for job_id, items in script.items()}
        self.reads: list[str] = []
        self.log_reads: list[str] = []

    async def read_result(self, client: Any, data_root: str, job_id: str) -> dict[str, Any] | None:
        self.reads.append(job_id)
        items = self.script[job_id]
        item = items.pop(0) if len(items) > 1 else items[0]
        if isinstance(item, BaseException):
            raise item
        if item is None:
            return None
        return {"state": item, "error": "boom" if item == "FAILED" else None, "result": {"ok": item}}

    async def read_log_tail(self, client: Any, data_root: str, job_id: str, max_chars: int = 1500) -> str:
        self.log_reads.append(job_id)
        return f"log of {job_id}"


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch):
    def install(script: dict[str, list[Any]]) -> FakeNode:
        fake = FakeNode(script)
        monkeypatch.setattr(build_api.node_jobs, "read_result", fake.read_result)
        monkeypatch.setattr(build_api.node_jobs, "read_log_tail", fake.read_log_tail)
        monkeypatch.setattr(build_api, "POLL_INTERVAL_S", 0)
        return fake

    return install


def wait() -> dict[str, Any]:
    return asyncio.run(build_api._wait_for_jobs(object(), ROOT, JOBS))


def ids() -> list[str]:
    return [job["job_id"] for job in JOBS]


def transport_error(kind: str = KIND_SANDBOX) -> SandboxError:
    return SandboxError("read failed: ssh could not reach the FreeCAD node", kind=kind)


def test_全部完成时一轮返回_按步骤序号排列(node) -> None:
    first, second, third = ids()
    fake = node({first: ["COMPLETED"], second: ["COMPLETED"], third: ["COMPLETED"]})

    out = wait()

    assert out["ok"] is True
    assert [s["index"] for s in out["steps"]] == [0, 1, 2]
    assert [s["state"] for s in out["steps"]] == ["COMPLETED"] * 3
    assert fake.reads == ids()


def test_已结束的步骤不再重复读取(node) -> None:
    first, second, third = ids()
    fake = node({first: ["COMPLETED"], second: [None, None, "COMPLETED"], third: [None, None, None, "COMPLETED"]})

    out = wait()

    assert out["ok"] is True
    # 第一步第一轮读到终态后不再读；第二步读 3 次；第三步读 4 次。
    assert fake.reads.count(first) == 1
    assert fake.reads.count(second) == 3
    assert fake.reads.count(third) == 4


def test_失败步骤只读一次日志_后面取消的步骤保留原状态(node) -> None:
    first, second, third = ids()
    fake = node({first: ["COMPLETED"], second: [None, "FAILED"], third: [None, "CANCELLED"]})

    out = wait()

    assert out["ok"] is False
    assert [s["state"] for s in out["steps"]] == ["COMPLETED", "FAILED", "CANCELLED"]
    assert out["steps"][1]["log"] == f"log of {second}"
    assert fake.log_reads == [second]


def test_一次传输失败后恢复_整批仍然成功(node) -> None:
    first, second, third = ids()
    fake = node({first: ["COMPLETED"], second: [transport_error(), "COMPLETED"], third: ["COMPLETED"]})

    out = wait()

    assert out["ok"] is True
    assert [s["state"] for s in out["steps"]] == ["COMPLETED"] * 3
    # 失败那一轮已经读到的第一步不用重读。
    assert fake.reads.count(first) == 1


def test_超时类错误也先重试(node) -> None:
    first, second, third = ids()
    node({first: [transport_error(KIND_TIMEOUT), "COMPLETED"], second: ["COMPLETED"], third: ["COMPLETED"]})

    assert wait()["ok"] is True


def test_连续传输失败达到上限才抛出(node) -> None:
    first, _, _ = ids()
    fake = node({first: [transport_error()]})

    with pytest.raises(SandboxError) as info:
        wait()

    assert info.value.kind == KIND_SANDBOX
    assert fake.reads.count(first) == build_api.POLL_MAX_TRANSIENT_FAILURES


def test_成功读取一次后失败计数清零(node) -> None:
    """每隔一轮失败一次，永远凑不够连续次数，整批应当最终完成。"""
    first, second, third = ids()
    flaky = [transport_error(), None] * build_api.POLL_MAX_TRANSIENT_FAILURES + ["COMPLETED"]
    node({first: flaky, second: ["COMPLETED"], third: ["COMPLETED"]})

    assert wait()["ok"] is True


@pytest.mark.parametrize("kind", [KIND_CONFIG, "invalid"])
def test_不可恢复的错误立即抛出_不重试(node, kind: str) -> None:
    first, _, _ = ids()
    fake = node({first: [transport_error(kind)]})

    with pytest.raises(SandboxError) as info:
        wait()

    assert info.value.kind == kind
    assert fake.reads == [first]


def test_总等待超时抛出_TimeoutError(node, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, third = ids()
    node({first: [None], second: [None], third: [None]})
    monkeypatch.setattr(build_api, "BUILD_MAX_WAIT_S", -1)

    with pytest.raises(TimeoutError):
        wait()


def test_传输失败期间超过总等待上限也抛_TimeoutError(node, monkeypatch: pytest.MonkeyPatch) -> None:
    first, _, _ = ids()
    node({first: [transport_error()]})
    monkeypatch.setattr(build_api, "BUILD_MAX_WAIT_S", -1)

    with pytest.raises(TimeoutError):
        wait()


def test_结果里的预览文件列表原样保留(node) -> None:
    first, second, third = ids()
    node({first: ["COMPLETED"], second: ["COMPLETED"], third: ["COMPLETED"]})

    out = wait()

    assert out["steps"][0]["result"] == {"ok": "COMPLETED"}
    json.dumps(out)
