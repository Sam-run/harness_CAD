"""FreeCAD 节点的建模任务：提交到文件队列，并读回结果。

节点（81.70.186.83）上的 worker 从 `jobs/queue/` 领取任务，把结果写到 `jobs/results/`。
这里通过 SSH 客户端的 write/read 完成提交和读取，任务文件格式与 mcp/freecad-mcp/freecad_mcp/jobs.py 一致。

建模任务按 cad_run_steps 的语义提交：一批步骤按顺序执行，某一步失败后，同批后面还在排队的步骤会被取消。
"""

from __future__ import annotations

import json
import posixpath
import re
import secrets
import time
from collections.abc import Sequence
from typing import Any

from app.sandbox.client import KIND_NOT_FOUND, SandboxError, SandboxRef
from app.sandbox.ssh import NODE_SANDBOX_ID, SshSandboxClient

# 节点是固定主机，不是每次新建的沙箱，引用固定为 freecad-node。
NODE_REF = SandboxRef(sandbox_id=NODE_SANDBOX_ID, tool="freecad-node")

FC_JOB_ID_PATTERN = re.compile(r"fc-[0-9a-f]{12}")
TERMINAL_STATES = ("COMPLETED", "FAILED", "CANCELLED")


def new_fc_job_id() -> str:
    return f"fc-{secrets.token_hex(6)}"


def _queue_path(data_root: str, job_id: str) -> str:
    return posixpath.join(data_root, "jobs", "queue", f"{job_id}.json")


def _result_path(data_root: str, job_id: str) -> str:
    return posixpath.join(data_root, "jobs", "results", f"{job_id}.json")


def _log_path(data_root: str, job_id: str) -> str:
    return posixpath.join(data_root, "jobs", "logs", f"{job_id}.log")


async def submit_steps(
    client: SshSandboxClient,
    data_root: str,
    steps: Sequence[tuple[str, dict[str, Any]]],
) -> tuple[str, list[dict[str, Any]]]:
    """按顺序提交一批建模步骤。返回 (批次 ID, [{job_id, tool, index}])。

    每一步写一个队列文件。提交时间严格递增，worker 按它排队，所以步骤不会乱序。
    """
    batch_id = f"batch-{secrets.token_hex(4)}"
    jobs: list[dict[str, Any]] = []
    base = time.time()
    for index, (tool, arguments) in enumerate(steps):
        job_id = new_fc_job_id()
        job = {
            "job_id": job_id,
            "tool": tool,
            "arguments": arguments,
            # 按步骤序号给出递增的提交时间，避免同一批的时间戳相同。
            "submitted_at": base + index * 1e-3,
            "batch": {"id": batch_id, "index": index, "size": len(steps)},
        }
        payload = (json.dumps(job, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        await client.write(NODE_REF, _queue_path(data_root, job_id), payload)
        jobs.append({"job_id": job_id, "tool": tool, "index": index})
    return batch_id, jobs


async def read_result(client: SshSandboxClient, data_root: str, job_id: str) -> dict[str, Any] | None:
    """读取一个任务的结果。尚未写出结果返回 None。"""
    if not FC_JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError("任务 ID 格式不对")
    try:
        data = await client.read(NODE_REF, _result_path(data_root, job_id))
    except SandboxError as exc:
        if exc.kind == KIND_NOT_FOUND:
            return None
        raise
    return json.loads(data.decode("utf-8"))


async def read_file(client: SshSandboxClient, path: str) -> bytes:
    """读取节点上的文件。调用方必须先用 node_review.preview_path_ok 核对路径。"""
    return await client.read(NODE_REF, path)


async def read_log_tail(client: SshSandboxClient, data_root: str, job_id: str, max_chars: int = 1500) -> str:
    """任务日志末尾。读取失败或没有日志时返回空字符串。"""
    if not FC_JOB_ID_PATTERN.fullmatch(job_id):
        return ""
    try:
        data = await client.read(NODE_REF, _log_path(data_root, job_id))
    except SandboxError:
        return ""
    text = data.decode("utf-8", errors="replace")
    return text if len(text) <= max_chars else "…" + text[-max_chars:]
