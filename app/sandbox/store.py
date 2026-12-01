"""Read FreeCAD task records from a sandbox through the SandboxClient API.

Port of lib/freecad-store.js. The sandbox holds the MCP task store:
    <fc_dir>/jobs/{queue,running,results,logs}/<job_id>.json | <job_id>.log
    <fc_dir>/instances/<pid>.json           registration written by the MCP server at startup
    <fc_dir>/models/previews/*.png, models/ files that task records point to

Files are read with SandboxClient.read. The protocol has no directory listing, so listing,
stat and liveness checks run as short shell commands through SandboxClient.run.
All paths are POSIX paths inside the sandbox.
"""

from __future__ import annotations

import json
import math
import posixpath
import re
import shlex
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from app.sandbox.client import (
    KIND_NOT_FOUND,
    CommandResult,
    SandboxClient,
    SandboxError,
    SandboxRef,
)

# Limits, same values as lib/freecad-store.js.
MAX_LOG_CHARS = 1500
MAX_PREVIEW_BYTES = 3 * 1024 * 1024

COMMAND_TIMEOUT_S = 30

# fullmatch is used everywhere. Python's `$` also matches before a trailing newline, JS's does not.
FC_JOB_ID = re.compile(r"fc-[0-9a-f]{12}")
JOB_FILE = re.compile(r"fc-[0-9a-f]{12}\.json")
PID_FILE = re.compile(r"[0-9]+\.json")

# Used when a record has no state. The state is inferred from the folder it sits in.
DEFAULT_STATE = {"results": "COMPLETED", "running": "RUNNING", "queue": "QUEUED"}

# Liveness check for an MCP process id. Returns True when the process exists.
AliveCheck = Callable[[int], Awaitable[bool]]

_SKIP = object()


@dataclass(frozen=True)
class JobRecord:
    """One task record. Field names are the snake_case form of the fields in lib/freecad-store.js."""

    id: str
    tool: str
    state: str
    arguments: Any  # dict or list: lib/freecad-store.js accepts any JS object (typeof "object")
    result: Any
    error: str | None
    submitted_ms: int
    started_ms: int | None
    finished_ms: int | None


@dataclass(frozen=True)
class VerifyResult:
    """Outcome of verify_dir. message is empty when ok is True. It is written for the user and holds no credentials."""

    ok: bool
    reason: str  # "ok" | "no_directory" | "no_instance" | "mismatch"
    message: str
    detail: dict[str, Any]


@dataclass(frozen=True)
class _Entry:
    name: str
    size: int
    mtime_ms: float


@dataclass(frozen=True)
class _Identity:
    dev: str
    ino: str


# ---------------------------------------------------------------- paths


def resolve_freecad_dir(value: Any, *, root: str, env: Mapping[str, str] | None = None) -> str:
    """FreeCAD data root, matching the MCP server's AICAD_DATA_DIR.

    Priority: value > env AICAD_DATA_DIR > <root>/data/freecad. Only absolute paths are accepted.
    """
    env = {} if env is None else env
    for candidate in (value, env.get("AICAD_DATA_DIR")):
        if isinstance(candidate, str) and candidate.strip() and posixpath.isabs(candidate.strip()):
            return posixpath.normpath(candidate.strip())
    return posixpath.join(root, "data", "freecad")


def _inside(path: Any, directory: str) -> str | None:
    """Normalized path when path is absolute and lies under directory. Otherwise None.

    The trailing "/" stops a sibling such as models-evil from matching models.
    """
    if not isinstance(path, str) or not path or not posixpath.isabs(path):
        return None
    full = posixpath.normpath(path)
    base = posixpath.normpath(directory).rstrip("/") + "/"
    return full if full.startswith(base) else None


def preview_path(fc_dir: str, path: Any) -> str | None:
    """Preview image path under <fc_dir>/models/previews/ with a .png extension. None when invalid."""
    full = _inside(path, posixpath.join(fc_dir, "models", "previews"))
    return full if full is not None and full.endswith(".png") else None


def model_file_path(fc_dir: str, path: Any, exts: list[str] | tuple[str, ...]) -> str | None:
    """Export file path under <fc_dir>/models/ whose lowercase extension is in exts (e.g. ".step")."""
    full = _inside(path, posixpath.join(fc_dir, "models"))
    if full is None or posixpath.splitext(full)[1].lower() not in exts:
        return None
    return full


# ---------------------------------------------------------------- sandbox file access


def _run(client: SandboxClient, ref: SandboxRef, *argv: str) -> Awaitable[CommandResult]:
    return client.run(ref, shlex.join(argv), timeout_s=COMMAND_TIMEOUT_S)


async def _is_dir(client: SandboxClient, ref: SandboxRef, path: str) -> bool:
    return (await _run(client, ref, "test", "-d", path)).exit_code == 0


async def _list_files(client: SandboxClient, ref: SandboxRef, directory: str) -> list[_Entry] | None:
    """Regular files directly inside directory. None when the directory is missing."""
    # Fields are tab separated and records newline separated. Task and instance file names are
    # fixed patterns (fc-<hex>.json, <pid>.json), so neither separator can occur inside a name.
    result = await _run(
        client,
        ref,
        "find",
        directory,
        "-mindepth",
        "1",
        "-maxdepth",
        "1",
        "-type",
        "f",
        "-printf",
        r"%s\t%T@\t%f\n",
    )
    if result.exit_code != 0:
        return None
    entries: list[_Entry] = []
    for chunk in result.stdout.split("\n"):
        parts = chunk.split("\t", 2)
        if len(parts) != 3:
            continue
        try:
            size = int(parts[0])
            mtime_ms = float(parts[1]) * 1000
        except ValueError:
            continue
        entries.append(_Entry(name=parts[2], size=size, mtime_ms=mtime_ms))
    return entries


async def _read_json(client: SandboxClient, ref: SandboxRef, path: str) -> Any:
    """Parsed JSON, or _SKIP when the file vanished or is not valid JSON.

    Skipping matches lib/freecad-store.js, which ignores files that are being replaced. Other
    SandboxErrors (timeout, auth) propagate, so a transport failure never looks like an empty store.
    """
    try:
        data = await client.read(ref, path)
    except SandboxError as exc:
        if exc.kind == KIND_NOT_FOUND:
            return _SKIP
        raise
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _SKIP


async def _identity(client: SandboxClient, ref: SandboxRef, fc_dir: str) -> _Identity | None:
    # Device and inode in decimal. The MCP server writes the same values as strings.
    result = await _run(client, ref, "stat", "-L", "-c", "%d %i", "--", fc_dir)
    parts = result.stdout.split()
    if result.exit_code != 0 or len(parts) != 2:
        return None
    return _Identity(dev=parts[0], ino=parts[1])


async def _pid_alive(client: SandboxClient, ref: SandboxRef, pid: int) -> bool:
    # kill -0 sends no signal. "Operation not permitted" means the process exists under another user.
    result = await _run(client, ref, "kill", "-0", str(pid))
    return result.exit_code == 0 or "Operation not permitted" in result.stderr


# ---------------------------------------------------------------- records


def _is_int(value: Any) -> bool:
    """Same as JS Number.isInteger on a parsed JSON value: 1 and 1.0 count, true does not."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and float(value).is_integer()


def _to_ms(value: Any) -> int | None:
    """Unix seconds to milliseconds. None for anything that is not a finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return math.floor(value * 1000 + 0.5)  # JS Math.round for the values used here


def _to_record(job_id: str, folder: str, raw: Any, since_ms: int) -> JobRecord | None:
    if not isinstance(raw, dict) or raw.get("job_id") != job_id:
        return None
    tool = raw.get("tool")
    # Arguments must be present and object-like. An empty object is valid, as it is in JS.
    arguments = raw.get("arguments")
    if not isinstance(tool, str) or not isinstance(arguments, (dict, list)):
        return None
    submitted = _to_ms(raw.get("submitted_at"))
    submitted_ms = 0 if submitted is None else submitted
    if submitted_ms < since_ms:
        return None
    state = raw.get("state")
    error = raw.get("error")
    return JobRecord(
        id=job_id,
        tool=tool,
        state=DEFAULT_STATE[folder] if state is None else state,
        arguments=arguments,
        result=raw.get("result"),
        error=error if isinstance(error, str) else None,
        submitted_ms=submitted_ms,
        started_ms=_to_ms(raw.get("started_at")),
        finished_ms=_to_ms(raw.get("finished_at")),
    )


async def read_records(
    client: SandboxClient, ref: SandboxRef, fc_dir: str, *, since_ms: int = 0
) -> list[JobRecord] | None:
    """Task records submitted at or after since_ms, oldest first.

    Returns None when <fc_dir>/jobs is missing. The caller must not read that as "no steps ran".
    When a job id appears in more than one folder, results wins over running, and running wins over queue.
    """
    jobs = posixpath.join(fc_dir, "jobs")
    if not await _is_dir(client, ref, jobs):
        return None
    by_id: dict[str, JobRecord] = {}
    for folder in ("results", "running", "queue"):
        for entry in await _list_files(client, ref, posixpath.join(jobs, folder)) or []:
            if not JOB_FILE.fullmatch(entry.name):
                continue
            job_id = entry.name[: -len(".json")]
            if job_id in by_id:
                continue
            # A result file is written after submission, so an older mtime means the record predates since_ms.
            if folder == "results" and since_ms and entry.mtime_ms < since_ms:
                continue
            raw = await _read_json(client, ref, posixpath.join(jobs, folder, entry.name))
            if raw is _SKIP:
                continue
            record = _to_record(job_id, folder, raw, since_ms)
            if record is not None:
                by_id[job_id] = record
    return sorted(by_id.values(), key=lambda record: record.submitted_ms)


async def read_log_tail(
    client: SandboxClient, ref: SandboxRef, fc_dir: str, job_id: str, max_chars: int = MAX_LOG_CHARS
) -> str:
    """Last max_chars characters of a job log, prefixed with an ellipsis when cut. Empty when unavailable."""
    if not FC_JOB_ID.fullmatch(str(job_id)):
        return ""
    try:
        data = await client.read(ref, posixpath.join(fc_dir, "jobs", "logs", f"{job_id}.log"))
    except SandboxError as exc:
        if exc.kind == KIND_NOT_FOUND:
            return ""
        raise
    text = data.decode("utf-8", errors="replace")
    if len(text) <= max_chars:
        return text.strip()
    return "…" + text[-max_chars:].strip()


async def read_preview(client: SandboxClient, ref: SandboxRef, fc_dir: str, path: Any) -> bytes | None:
    """Preview PNG bytes, or None when the path is outside previews, the file is missing, or it is over MAX_PREVIEW_BYTES."""
    full = preview_path(fc_dir, path)
    if full is None:
        return None
    size = await _run(client, ref, "stat", "-L", "-c", "%s", "--", full)
    if size.exit_code != 0 or not size.stdout.strip().isdigit() or int(size.stdout) > MAX_PREVIEW_BYTES:
        return None
    try:
        data = await client.read(ref, full)
    except SandboxError as exc:
        if exc.kind == KIND_NOT_FOUND:
            return None
        raise
    return data if len(data) <= MAX_PREVIEW_BYTES else None


# ---------------------------------------------------------------- directory verification


async def _read_instances(client: SandboxClient, ref: SandboxRef, fc_dir: str) -> list[dict[str, Any]]:
    """Registrations written by the MCP server. Malformed files are skipped."""
    out: list[dict[str, Any]] = []
    for entry in await _list_files(client, ref, posixpath.join(fc_dir, "instances")) or []:
        if not PID_FILE.fullmatch(entry.name):
            continue
        raw = await _read_json(client, ref, posixpath.join(fc_dir, "instances", entry.name))
        if raw is _SKIP or not isinstance(raw, dict):
            continue
        # pid > 0: kill -0 with 0 or a negative number targets a process group.
        if (
            _is_int(raw.get("schema"))
            and raw["schema"] == 1
            and _is_int(raw.get("pid"))
            and raw["pid"] > 0
            and isinstance(raw.get("data_dir"), str)
            and isinstance(raw.get("dev"), str)
            and isinstance(raw.get("ino"), str)
        ):
            out.append({**raw, "pid": int(raw["pid"])})
    return out


async def verify_dir(
    client: SandboxClient, ref: SandboxRef, fc_dir: str, *, alive: AliveCheck | None = None
) -> VerifyResult:
    """Check that fc_dir is the directory the MCP server writes to.

    lib/freecad-store.js compares device and inode with the registration written by the MCP server.
    This module does the same comparison through stat run in the sandbox, so the check does not
    depend on how the path is spelled.
    """
    check_alive: AliveCheck = alive or (lambda pid: _pid_alive(client, ref, pid))
    mine = await _identity(client, ref, fc_dir)
    if mine is None:
        return VerifyResult(
            ok=False,
            reason="no_directory",
            message=f"读不到 FreeCAD 数据目录 {fc_dir}。检查沙箱环境变量 AICAD_DATA_DIR 是否与 MCP 使用的目录一致",
            detail={"node_dir": fc_dir},
        )
    registrations = await _read_instances(client, ref, fc_dir)
    live = [raw for raw in registrations if await check_alive(raw["pid"])]
    if any(raw["dev"] == mine.dev and raw["ino"] == mine.ino for raw in live):
        return VerifyResult(ok=True, reason="ok", message="", detail={"node_dir": fc_dir})
    if not live:
        return VerifyResult(
            ok=False,
            reason="no_instance",
            message=(
                f"在 {fc_dir} 里没有找到正在运行的 FreeCAD MCP 登记，无法确认这里就是 MCP 写入的目录。"
                "可能是：MCP 没有启动（先调用任意 mcp__freecad__ 工具触发启动）、AICAD_DATA_DIR 指向了别的目录、"
                "或 MCP 版本过旧没有登记功能。"
            ),
            detail={"node_dir": fc_dir, "stale_registrations": len(registrations)},
        )
    theirs = list(dict.fromkeys(raw["data_dir"] for raw in live))
    return VerifyResult(
        ok=False,
        reason="mismatch",
        message=(
            f"读取的目录（{fc_dir}）不是 FreeCAD MCP 实际写入的目录（{'、'.join(theirs)}）。"
            f"把 AICAD_DATA_DIR 改成 MCP 实际使用的目录，或让 MCP 指向 {fc_dir}"
        ),
        detail={"node_dir": fc_dir, "mcp_dirs": theirs},
    )


# ---------------------------------------------------------------- reader


class FreecadReader:
    """Reads one sandbox's FreeCAD task store. The progress worker receives an instance and calls it."""

    def __init__(
        self,
        client: SandboxClient,
        ref: SandboxRef,
        fc_dir: str,
        *,
        alive: AliveCheck | None = None,
    ) -> None:
        if not posixpath.isabs(fc_dir):
            raise ValueError("fc_dir must be an absolute path inside the sandbox")
        self._client = client
        self._ref = ref
        self._fc_dir = posixpath.normpath(fc_dir)
        self._alive = alive

    async def read_records(self, since_ms: int = 0) -> list[dict[str, Any]] | None:
        """Records as plain dicts with the JS field names (progress and jobs consume dicts)."""
        records = await read_records(self._client, self._ref, self._fc_dir, since_ms=since_ms)
        if records is None:
            return None
        return [asdict(record) for record in records]

    async def verify_dir(self) -> dict[str, Any]:
        """{ok, reason, message, detail}, the same shape lib/freecad-store.js returns."""
        return asdict(await verify_dir(self._client, self._ref, self._fc_dir, alive=self._alive))

    async def read_log_tail(self, job_id: str, max_chars: int = MAX_LOG_CHARS) -> str:
        return await read_log_tail(self._client, self._ref, self._fc_dir, job_id, max_chars)

    async def read_preview(self, path: Any) -> bytes | None:
        return await read_preview(self._client, self._ref, self._fc_dir, path)
