"""FreeCAD 节点的建模任务：提交到文件队列，并读回结果。

节点（地址由 FREECAD_NODE_HOST 指定）上的 worker 从 `jobs/queue/` 领取任务，把结果写到 `jobs/results/`。
这里通过 SSH 客户端的 write/read 完成提交和读取，任务文件格式与 mcp/freecad-mcp/freecad_mcp/jobs.py 一致。

对话式建模只用 cad_run_script：提交一个任务，轮询到终态，再读回导出文件和预览图。
"""

from __future__ import annotations

import asyncio
import base64
import json
import posixpath
import re
import secrets
import shlex
import time
from collections.abc import Sequence
from typing import Any

from app.sandbox.client import (
    KIND_NOT_FOUND,
    KIND_SANDBOX,
    KIND_TIMEOUT,
    SandboxError,
    SandboxRef,
)
from app.sandbox.ssh import NODE_SANDBOX_ID, SshSandboxClient

# 节点是固定主机，不是每次新建的沙箱，引用固定为 freecad-node。
NODE_REF = SandboxRef(sandbox_id=NODE_SANDBOX_ID, tool="freecad-node")

FC_JOB_ID_PATTERN = re.compile(r"fc-[0-9a-f]{12}")
TERMINAL_STATES = ("COMPLETED", "FAILED", "CANCELLED")

# cad_run_script 的轮询：节点上单任务超时 300 秒（AICAD_SCRIPT_TIMEOUT，默认值在 executor.py 的 DEFAULT_SCRIPT_TIMEOUT_S），再加排队时间。
# 两处要一起改：这里偏小会在节点还没超时前就放弃等待。
SCRIPT_POLL_INTERVAL_S = 2.0
SCRIPT_RUN_LIMIT_S = 300.0
SCRIPT_MAX_QUEUE_WAIT_S = 600.0
SCRIPT_MAX_TRANSIENT_FAILURES = 5
# cad_measure_image：节点上约 1 秒。量图只是补充信息，排队超过这个时间就放弃，不让用户为它等。
MEASURE_POLL_INTERVAL_S = 1.0
MEASURE_MAX_WAIT_S = 60.0
MEASURE_MAX_IMAGE_BYTES = 2_000_000  # 与节点侧 image_measure.MAX_IMAGE_BYTES 一致
# 版本目录下要读回的文件。名字固定，与 script_runner 写出的一致。
SCRIPT_MODEL_FILES = {"FCStd": "model.FCStd", "STEP": "model.step", "STL": "model.stl", "GLB": "model.glb", "DXF": "model.dxf"}
SCRIPT_PREVIEW_FILES = {"front": "preview_front.png", "iso": "preview_iso.png", "side": "preview_side.png", "top": "preview_top.png"}
DOCUMENT_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


class ScriptRunFailed(Exception):
    """节点任务本身失败（超时、被取消、进程崩溃），与模型代码报错（结果里 ok 为 False）不同。message 可直接展示给用户。"""


def new_fc_job_id() -> str:
    return f"fc-{secrets.token_hex(6)}"


def _queue_path(data_root: str, job_id: str) -> str:
    return posixpath.join(data_root, "jobs", "queue", f"{job_id}.json")


def _result_path(data_root: str, job_id: str) -> str:
    return posixpath.join(data_root, "jobs", "results", f"{job_id}.json")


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


async def queue_ahead(client: SshSandboxClient, data_root: str, job_ids: Sequence[str]) -> int | None:
    """队列里排在 job_ids 最靠前的一步之前的步骤数（别人的和同批前面还没领取的都算）。

    只读 `jobs/queue/` 的目录列表，不读文件内容。排序用文件修改时间：每一步在提交时由 write 原子写入，
    同一批按顺序写，所以修改时间顺序与提交顺序一致，与 worker 按 submitted_at 领取的顺序一致。
    job_ids 里没有任何一步还在队列里（都已被领取或结束）时返回 None，表示没有在排队。
    目录读取失败时抛出 SandboxError，由调用方决定要不要忽略：排队位置只是提示，不影响建模本身。
    """
    wanted = set(job_ids)
    entries = await list_queue(client, data_root)
    mine = [mtime for name, mtime in entries if name in wanted]
    if not mine:
        return None
    first = min(mine)
    return sum(1 for name, mtime in entries if name not in wanted and mtime < first)


async def list_queue(client: SshSandboxClient, data_root: str) -> list[tuple[str, float]]:
    """队列里每个任务的 (任务 ID, 修改时间秒)。目录不存在时返回空列表。"""
    directory = posixpath.join(data_root, "jobs", "queue")
    result = await client.run(
        NODE_REF,
        shlex.join(["find", directory, "-mindepth", "1", "-maxdepth", "1", "-type", "f", "-printf", r"%s\t%T@\t%f\n"]),
        timeout_s=30,
    )
    if result.exit_code != 0:
        return []
    entries: list[tuple[str, float]] = []
    for line in result.stdout.split("\n"):
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        name = parts[2]
        job_id = name[: -len(".json")] if name.endswith(".json") else ""
        if not FC_JOB_ID_PATTERN.fullmatch(job_id):
            continue
        try:
            entries.append((job_id, float(parts[1])))
        except ValueError:
            continue
    return entries


async def run_script(
    client: SshSandboxClient,
    data_root: str,
    code: str,
    document: str,
    views: Sequence[str] = ("front", "iso"),
    *,
    ref_mask_png_b64: str | None = None,
    profile: bool = False,
    poll_interval_s: float = SCRIPT_POLL_INTERVAL_S,
    max_wait_s: float = SCRIPT_RUN_LIMIT_S + SCRIPT_MAX_QUEUE_WAIT_S,
    on_queue: Any = None,
) -> dict[str, Any]:
    """提交一个 cad_run_script 任务并轮询到终态，返回脚本结果字典（含 ok、parts、exports 等）。

    profile 为真时，成功的结果里多一项 profile：模型正视轮廓的逐行区间，交给 app.agent.deviation 和原图比较。
    节点代码还没更新时它被忽略，结果里没有 profile。

    模型代码出错时 ok 为 False，结果里有 error，调用方把它交还给模型。节点任务本身失败
    （超时、取消、进程崩溃、读不到结果）抛 ScriptRunFailed。节点连不上抛 SandboxError。
    产物在节点的 <data_root>/models/<document>/ 下，用 fetch_script_files 读出。
    on_queue 是 (排在前面的任务数 | None) 的回调，轮询时更新排队位置。
    """
    if not DOCUMENT_PATTERN.fullmatch(document):
        raise ValueError("版本目录名格式不对")
    arguments: dict[str, Any] = {"code": code, "document": document, "views": list(views)}
    if ref_mask_png_b64:
        arguments["ref_mask_png"] = ref_mask_png_b64
    if profile:
        arguments["profile"] = True
    return await _run_job(client, data_root, "cad_run_script", arguments, poll_interval_s=poll_interval_s, max_wait_s=max_wait_s, on_queue=on_queue)


async def measure_image(
    client: SshSandboxClient,
    data_root: str,
    image: bytes,
    *,
    profile: bool = False,
    poll_interval_s: float = MEASURE_POLL_INTERVAL_S,
    max_wait_s: float = MEASURE_MAX_WAIT_S,
) -> dict[str, Any]:
    """提交一个 cad_measure_image 任务，返回 {"ok": True, "measurement": {...}}，或图不满足量图前提时 {"ok": False, "reason": "..."}。

    profile 为真时改量整体轮廓的逐行区间，成功时返回 {"ok": True, "profile": {...}}，不要求主体是左右两只。
    节点代码还没更新时 profile 被忽略，返回的仍是 measurement（没有 profile 键），调用方按"没有对照"处理。

    图太大时不发送，直接返回 ok 为 False。节点任务本身失败（超时、被取消、未知工具、进程崩溃）抛 ScriptRunFailed，
    节点连不上抛 SandboxError。量图只是给模型的补充信息，调用方应当把这些失败当作"没有量图"，不要让一轮对话因此结束。
    """
    if len(image) > MEASURE_MAX_IMAGE_BYTES:
        return {"ok": False, "reason": f"图片超过 {MEASURE_MAX_IMAGE_BYTES // 1_000_000} MB，不量图"}
    arguments: dict[str, Any] = {"image": base64.b64encode(image).decode("ascii")}
    if profile:
        arguments["profile"] = True
    return await _run_job(client, data_root, "cad_measure_image", arguments, poll_interval_s=poll_interval_s, max_wait_s=max_wait_s, on_queue=None)


async def _run_job(
    client: SshSandboxClient,
    data_root: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    poll_interval_s: float,
    max_wait_s: float,
    on_queue: Any,
) -> dict[str, Any]:
    """提交单个任务并轮询到终态，返回任务结果字典。失败的含义见 run_script。"""
    _, jobs = await submit_steps(client, data_root, [(tool, arguments)])
    job_id = jobs[0]["job_id"]
    deadline = time.monotonic() + max_wait_s
    failures = 0
    polls = 0
    while True:
        if on_queue is not None and polls % 2 == 0:
            try:
                on_queue(await queue_ahead(client, data_root, [job_id]))
            except SandboxError:
                pass  # 排队位置只是提示
        polls += 1
        try:
            record = await read_result(client, data_root, job_id)
            failures = 0
        except SandboxError as exc:
            failures += 1
            if exc.kind not in (KIND_SANDBOX, KIND_TIMEOUT) or failures >= SCRIPT_MAX_TRANSIENT_FAILURES:
                raise
            record = None
        if record is not None and record.get("state") in TERMINAL_STATES:
            if on_queue is not None:
                on_queue(None)
            state = record["state"]
            if state == "COMPLETED":
                result = record.get("result")
                if not isinstance(result, dict):
                    raise ScriptRunFailed("建模节点返回了无法识别的结果")
                return result
            if state == "CANCELLED":
                raise ScriptRunFailed("建模任务被取消")
            raise ScriptRunFailed(f"建模节点执行失败：{record.get('error') or '未知原因'}")
        if time.monotonic() > deadline:
            raise ScriptRunFailed("等待建模节点超时")
        await asyncio.sleep(poll_interval_s)


async def fetch_script_files(
    client: SshSandboxClient,
    data_root: str,
    document: str,
    result: dict[str, Any],
    *,
    max_bytes: int = 64 * 1024 * 1024,
    with_models: bool = True,
) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """读出一次成功运行的产物，返回 ({格式: 字节}, {视角: PNG 字节})。

    只读 script_runner 写出的固定文件名，路径由 data_root 和校验过的 document 拼出，不使用结果里的任何路径。
    导出失败的格式（result['exports'][fmt]['ok'] 不为真）和不存在的文件跳过。单个文件超过 max_bytes 也跳过。
    with_models 为 False 时只读预览图，不读模型文件（每个文件最大可达几十 MB，每次 SSH 读取只有 30 秒）。
    """
    if not DOCUMENT_PATTERN.fullmatch(document):
        raise ValueError("版本目录名格式不对")
    base = posixpath.join(data_root, "models", document)
    exports = result.get("exports") or {}
    models: dict[str, bytes] = {}
    for fmt, name in SCRIPT_MODEL_FILES.items():
        if not with_models or not (exports.get(fmt) or {}).get("ok"):
            continue
        data = await _read_optional(client, posixpath.join(base, name))
        if data is not None and len(data) <= max_bytes:
            models[fmt] = data
    previews: dict[str, bytes] = {}
    for view, name in SCRIPT_PREVIEW_FILES.items():
        data = await _read_optional(client, posixpath.join(base, name))
        if data is not None and data.startswith(b"\x89PNG\r\n\x1a\n"):
            previews[view] = data
    return models, previews


async def _read_optional(client: SshSandboxClient, path: str) -> bytes | None:
    try:
        return await client.read(NODE_REF, path)
    except SandboxError as exc:
        if exc.kind == KIND_NOT_FOUND:
            return None
        raise
