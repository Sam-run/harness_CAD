"""Unit tests for app/sandbox. Everything runs against in-memory fakes. No live sandbox is contacted."""

from __future__ import annotations

import asyncio
import builtins
import json
import posixpath
import shlex
import sys
from dataclasses import FrozenInstanceError, dataclass, field
from typing import Any, ClassVar

import pytest

from app.sandbox import client as client_mod
from app.sandbox.client import (
    KIND_AUTH,
    KIND_CONFIG,
    KIND_NOT_FOUND,
    KIND_TIMEOUT,
    CommandResult,
    SandboxError,
    SandboxRef,
    SandboxStatus,
)
from app.sandbox.e2b import E2BSandboxClient
from app.sandbox.store import (
    MAX_LOG_CHARS,
    MAX_PREVIEW_BYTES,
    FreecadReader,
    model_file_path,
    preview_path,
    read_log_tail,
    read_preview,
    read_records,
    resolve_freecad_dir,
    verify_dir,
)

FC = "/sbx/data/freecad"
REF = SandboxRef(sandbox_id="sbx-1", tool="freecad-tool")
JOB_A = "fc-0123456789ab"
JOB_B = "fc-ba9876543210"
JOB_C = "fc-aaaaaaaaaaaa"
SECRET = "e2b_super_secret_key"


# ---------------------------------------------------------------- fake sandbox


@dataclass
class FakeClient:
    """In-memory stand-in for SandboxClient. run() understands only the shell commands store.py sends."""

    files: dict[str, bytes] = field(default_factory=dict)
    dirs: set[str] = field(default_factory=set)
    mtimes: dict[str, float] = field(default_factory=dict)
    devino: dict[str, tuple[str, str]] = field(default_factory=dict)
    alive: set[int] = field(default_factory=set)
    denied: set[int] = field(default_factory=set)
    read_errors: dict[str, SandboxError] = field(default_factory=dict)
    commands: list[str] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)

    def add_dir(self, path: str) -> None:
        while path and path != "/":
            self.dirs.add(path)
            path = posixpath.dirname(path)

    def add_file(self, path: str, data: bytes | str | dict | list, mtime: float = 1.0) -> None:
        if isinstance(data, (dict, list)):
            data = json.dumps(data)
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.add_dir(posixpath.dirname(path))
        self.files[path] = data
        self.mtimes[path] = mtime

    async def create(self, tool: str, timeout_s: int) -> SandboxRef:
        return REF

    async def run(self, ref: SandboxRef, cmd: str, *, timeout_s: int) -> CommandResult:
        self.commands.append(cmd)
        argv = shlex.split(cmd)
        name = argv[0]
        if name == "test":  # test -d <path>
            return CommandResult(0 if argv[2] in self.dirs else 1, "", "")
        if name == "find":  # find <dir> -mindepth 1 -maxdepth 1 -type f -printf <fmt>
            directory = argv[1]
            if directory not in self.dirs:
                return CommandResult(1, "", "No such file or directory")
            lines = [
                f"{len(data)}\t{self.mtimes[path]:.6f}\t{posixpath.basename(path)}\n"
                for path, data in self.files.items()
                if posixpath.dirname(path) == directory
            ]
            return CommandResult(0, "".join(lines), "")
        if name == "stat":  # stat -L -c <fmt> -- <path>
            fmt, path = argv[3], argv[-1]
            if fmt == "%d %i":
                if path not in self.devino:
                    return CommandResult(1, "", "No such file")
                dev, ino = self.devino[path]
                return CommandResult(0, f"{dev} {ino}\n", "")
            if path not in self.files:
                return CommandResult(1, "", "No such file")
            return CommandResult(0, f"{len(self.files[path])}\n", "")
        if name == "kill":  # kill -0 <pid>
            pid = int(argv[2])
            if pid in self.alive:
                return CommandResult(0, "", "")
            if pid in self.denied:
                return CommandResult(1, "", f"kill: ({pid}) - Operation not permitted")
            return CommandResult(1, "", f"kill: ({pid}) - No such process")
        raise AssertionError(f"unexpected command: {cmd}")

    async def write(self, ref: SandboxRef, path: str, data: bytes) -> None:
        self.add_file(path, data)

    async def read(self, ref: SandboxRef, path: str) -> bytes:
        self.reads.append(path)
        if path in self.read_errors:
            raise self.read_errors[path]
        if path not in self.files:
            raise SandboxError(f"not found: {path}", kind=KIND_NOT_FOUND)
        return self.files[path]

    async def kill(self, ref: SandboxRef) -> None:
        return None

    async def status(self, ref: SandboxRef) -> SandboxStatus:
        return SandboxStatus(state="running")


def run(coro):
    return asyncio.run(coro)


def job(job_id: str = JOB_A, *, tool: str = "cad_export", submitted: float = 1000.0, **extra: Any) -> dict:
    record = {"job_id": job_id, "tool": tool, "arguments": {"document": "m"}, "submitted_at": submitted}
    record.update(extra)
    return record


def registration(pid: int = 42, *, dev: str = "16777220", ino: str = "555", data_dir: str = FC, **extra: Any) -> dict:
    record = {"schema": 1, "pid": pid, "data_dir": data_dir, "dev": dev, "ino": ino}
    record.update(extra)
    return record


def fc_with_mcp(client: FakeClient, pid: int = 42) -> None:
    """Make FC look like a live MCP directory: stat matches and the registration points here."""
    client.add_dir(FC)
    client.devino[FC] = ("16777220", "555")
    client.add_file(posixpath.join(FC, "instances", f"{pid}.json"), registration(pid))
    client.alive.add(pid)


# ---------------------------------------------------------------- client.py


def test_dataclasses_are_frozen_and_hold_fields():
    ref = SandboxRef(sandbox_id="a", tool="t")
    assert (ref.sandbox_id, ref.tool) == ("a", "t")
    assert CommandResult(exit_code=0, stdout="o", stderr="e") == CommandResult(0, "o", "e")
    assert SandboxStatus(state="paused").state == "paused"
    with pytest.raises(FrozenInstanceError):
        ref.tool = "x"  # type: ignore[misc]


def test_sandbox_error_carries_kind_and_status():
    err = SandboxError("boom", kind=KIND_TIMEOUT, status_code=504)
    assert str(err) == "boom"
    assert err.kind == KIND_TIMEOUT
    assert err.status_code == 504
    assert SandboxError("x").kind == client_mod.KIND_UNKNOWN


def test_fake_client_satisfies_protocol_methods():
    for name in ("create", "run", "write", "read", "kill", "status"):
        assert callable(getattr(FakeClient, name))


# ---------------------------------------------------------------- store: paths


def test_resolve_freecad_dir_priority():
    root = "/repo"
    assert resolve_freecad_dir("/a/b", root=root, env={"AICAD_DATA_DIR": "/c"}) == "/a/b"
    assert resolve_freecad_dir(None, root=root, env={"AICAD_DATA_DIR": "/c/"}) == "/c"
    assert resolve_freecad_dir("relative", root=root, env={}) == "/repo/data/freecad"
    assert resolve_freecad_dir("  ", root=root, env={"AICAD_DATA_DIR": "rel"}) == "/repo/data/freecad"
    assert resolve_freecad_dir(None, root=root) == "/repo/data/freecad"


def test_preview_path_only_inside_previews_and_png():
    base = posixpath.join(FC, "models", "previews", "front.png")
    assert preview_path(FC, base) == base
    assert preview_path(FC, posixpath.join(FC, "models", "previews", "front.PNG")) is None
    assert preview_path(FC, posixpath.join(FC, "models", "previews-evil", "x.png")) is None
    assert preview_path(FC, posixpath.join(FC, "models", "previews", "..", "..", "x.png")) is None
    assert preview_path(FC, "models/previews/a.png") is None
    assert preview_path(FC, None) is None


def test_model_file_path_checks_prefix_and_extension():
    exports = posixpath.join(FC, "models", "exports", "a.stl")
    assert model_file_path(FC, exports, [".stl"]) == exports
    assert model_file_path(FC, posixpath.join(FC, "models", "A.STL"), [".stl"]) == posixpath.join(FC, "models", "A.STL")
    assert model_file_path(FC, posixpath.join(FC, "models-evil", "a.stl"), [".stl"]) is None
    assert model_file_path(FC, posixpath.join(FC, "models", "a.stl", "..", "..", "x.stl"), [".stl"]) is None
    assert model_file_path(FC, posixpath.join(FC, "models", "a.exe"), [".stl"]) is None
    assert model_file_path(FC, "", [".stl"]) is None
    assert model_file_path(FC, None, [".stl"]) is None


# ---------------------------------------------------------------- store: read_records


def test_read_records_returns_none_when_jobs_dir_missing():
    client = FakeClient()
    assert run(read_records(client, REF, FC)) is None


def test_read_records_orders_by_submission_and_prefers_results():
    client = FakeClient()
    client.add_dir(posixpath.join(FC, "jobs"))
    jobs = posixpath.join(FC, "jobs")
    client.add_file(posixpath.join(jobs, "queue", f"{JOB_C}.json"), job(JOB_C, submitted=3000.0))
    client.add_file(posixpath.join(jobs, "running", f"{JOB_A}.json"), job(JOB_A, submitted=1000.0, state="RUNNING"))
    # Same id in running and results: the results copy wins.
    client.add_file(posixpath.join(jobs, "results", f"{JOB_A}.json"), job(JOB_A, submitted=1000.0, state="COMPLETED", result={"ok": 1}, finished_at=1500.0))
    client.add_file(posixpath.join(jobs, "results", f"{JOB_B}.json"), job(JOB_B, submitted=2000.0, error="bad"))

    records = run(read_records(client, REF, FC))

    assert [r.id for r in records] == [JOB_A, JOB_B, JOB_C]
    assert records[0].state == "COMPLETED"
    assert records[0].result == {"ok": 1}
    assert records[0].finished_ms == 1_500_000
    assert records[1].error == "bad"
    assert records[1].state == "COMPLETED"  # default from the results folder
    assert records[2].state == "QUEUED"  # default from the queue folder


def test_read_records_skips_bad_entries():
    client = FakeClient()
    jobs = posixpath.join(FC, "jobs", "results")
    client.add_dir(jobs)
    client.add_file(posixpath.join(jobs, "fc-ZZZZZZZZZZZZ.json"), job("fc-ZZZZZZZZZZZZ"))  # bad id pattern
    client.add_file(posixpath.join(jobs, f"{JOB_A}.txt"), job(JOB_A))  # wrong extension
    client.add_file(posixpath.join(jobs, f"{JOB_B}.json"), "{not json")  # corrupt
    client.add_file(posixpath.join(jobs, f"{JOB_C}.json"), job(JOB_A))  # job_id does not match file name
    client.add_file(posixpath.join(jobs, "fc-aaaaaaaaaaad.json"), {"job_id": "fc-aaaaaaaaaaad", "tool": "t"})  # no arguments
    client.add_file(posixpath.join(jobs, "fc-111111111111.json"), {"job_id": "fc-111111111111", "tool": 5, "arguments": {}})
    client.add_file(posixpath.join(jobs, "fc-222222222222.json"), {"job_id": "fc-222222222222", "tool": "t", "arguments": "text"})
    # Arrays pass the JS check (typeof [] === "object"), so this record is kept.
    client.add_file(posixpath.join(jobs, "fc-333333333333.json"), {"job_id": "fc-333333333333", "tool": "t", "arguments": [], "submitted_at": 5})

    records = run(read_records(client, REF, FC))

    assert [r.id for r in records] == ["fc-333333333333"]
    assert records[0].submitted_ms == 5000


def test_read_records_filters_by_since_ms_and_uses_mtime_shortcut():
    client = FakeClient()
    jobs = posixpath.join(FC, "jobs")
    client.add_dir(jobs)
    old = posixpath.join(jobs, "results", f"{JOB_A}.json")
    new = posixpath.join(jobs, "results", f"{JOB_B}.json")
    client.add_file(old, job(JOB_A, submitted=1000.0), mtime=1.0)  # result written before since_ms
    client.add_file(new, job(JOB_B, submitted=5000.0), mtime=6.0)

    records = run(read_records(client, REF, FC, since_ms=4_000))

    assert [r.id for r in records] == [JOB_B]
    # The old file was excluded by mtime, so it was never read.
    assert old not in client.reads
    assert new in client.reads


def test_read_records_transport_errors_propagate():
    client = FakeClient()
    jobs = posixpath.join(FC, "jobs", "results")
    client.add_file(posixpath.join(jobs, f"{JOB_A}.json"), job(JOB_A))
    client.read_errors[posixpath.join(jobs, f"{JOB_A}.json")] = SandboxError("timed out", kind=KIND_TIMEOUT)
    with pytest.raises(SandboxError) as info:
        run(read_records(client, REF, FC))
    assert info.value.kind == KIND_TIMEOUT


def test_read_records_treats_vanished_file_as_skipped():
    client = FakeClient()
    jobs = posixpath.join(FC, "jobs", "results")
    client.add_file(posixpath.join(jobs, f"{JOB_A}.json"), job(JOB_A))
    client.read_errors[posixpath.join(jobs, f"{JOB_A}.json")] = SandboxError("gone", kind=KIND_NOT_FOUND)
    assert run(read_records(client, REF, FC)) == []


# ---------------------------------------------------------------- store: logs and previews


def test_read_log_tail_rejects_bad_ids_and_missing_logs():
    client = FakeClient()
    assert run(read_log_tail(client, REF, FC, "../etc/passwd")) == ""
    assert run(read_log_tail(client, REF, FC, JOB_A)) == ""


def test_read_log_tail_short_and_truncated():
    client = FakeClient()
    log = posixpath.join(FC, "jobs", "logs", f"{JOB_A}.log")
    client.add_file(log, "  short log \n")
    assert run(read_log_tail(client, REF, FC, JOB_A)) == "short log"

    client.add_file(log, "x" * 3000 + "TAIL")
    tail = run(read_log_tail(client, REF, FC, JOB_A))
    assert tail.startswith("…")
    assert tail.endswith("TAIL")
    assert len(tail) == MAX_LOG_CHARS + 1  # the ellipsis is one character


def test_read_log_tail_default_limit_matches_js():
    assert MAX_LOG_CHARS == 1500


def test_read_preview_limits_and_paths():
    client = FakeClient()
    png = posixpath.join(FC, "models", "previews", "front.png")
    client.add_file(png, b"\x89PNG-data")
    assert run(read_preview(client, REF, FC, png)) == b"\x89PNG-data"
    assert run(read_preview(client, REF, FC, posixpath.join(FC, "models", "previews", "missing.png"))) is None
    assert run(read_preview(client, REF, FC, "/etc/passwd")) is None

    big = posixpath.join(FC, "models", "previews", "big.png")
    client.add_file(big, b"0" * (MAX_PREVIEW_BYTES + 1))
    assert run(read_preview(client, REF, FC, big)) is None
    assert MAX_PREVIEW_BYTES == 3 * 1024 * 1024


# ---------------------------------------------------------------- store: verify_dir


def test_verify_dir_ok_when_identity_matches_live_registration():
    client = FakeClient()
    fc_with_mcp(client)
    result = run(verify_dir(client, REF, FC))
    assert result.ok is True
    assert result.reason == "ok"
    assert result.message == ""


def test_verify_dir_no_directory():
    client = FakeClient()
    result = run(verify_dir(client, REF, FC))
    assert (result.ok, result.reason) == (False, "no_directory")
    assert FC in result.message


def test_verify_dir_no_live_instance_ignores_dead_pids():
    client = FakeClient()
    client.add_dir(FC)
    client.devino[FC] = ("16777220", "555")
    client.add_file(posixpath.join(FC, "instances", "42.json"), registration(42))  # not alive
    result = run(verify_dir(client, REF, FC))
    assert (result.ok, result.reason) == (False, "no_instance")
    assert result.detail["stale_registrations"] == 1


def test_verify_dir_mismatch_names_the_mcp_directory():
    client = FakeClient()
    client.add_dir(FC)
    client.devino[FC] = ("16777220", "555")
    other = "/other/freecad"
    client.add_file(posixpath.join(FC, "instances", "42.json"), registration(42, dev="16777220", ino="999", data_dir=other))
    client.alive.add(42)
    result = run(verify_dir(client, REF, FC))
    assert (result.ok, result.reason) == (False, "mismatch")
    assert other in result.message
    assert result.detail["mcp_dirs"] == [other]


def test_verify_dir_skips_malformed_registrations():
    client = FakeClient()
    fc_with_mcp(client)
    client.add_file(posixpath.join(FC, "instances", "7.json"), "{broken")
    client.add_file(posixpath.join(FC, "instances", "8.json"), {"schema": 2, "pid": 8, "data_dir": FC, "dev": "1", "ino": "2"})
    client.add_file(posixpath.join(FC, "instances", "9.json"), {"schema": 1, "pid": True, "data_dir": FC, "dev": "1", "ino": "2"})
    client.add_file(posixpath.join(FC, "instances", "notes.txt"), "x")
    client.alive.update({7, 8, 9})
    assert run(verify_dir(client, REF, FC)).ok is True


def test_verify_dir_permission_denied_counts_as_alive():
    client = FakeClient()
    client.add_dir(FC)
    client.devino[FC] = ("16777220", "555")
    client.add_file(posixpath.join(FC, "instances", "42.json"), registration(42))
    client.denied.add(42)
    assert run(verify_dir(client, REF, FC)).ok is True


def test_verify_dir_accepts_injected_alive_check():
    client = FakeClient()
    client.add_dir(FC)
    client.devino[FC] = ("16777220", "555")
    client.add_file(posixpath.join(FC, "instances", "42.json"), registration(42))

    async def always_alive(pid: int) -> bool:
        return True

    assert run(verify_dir(client, REF, FC, alive=always_alive)).ok is True


# ---------------------------------------------------------------- FreecadReader


def test_freecad_reader_delegates_and_requires_absolute_dir():
    client = FakeClient()
    fc_with_mcp(client)
    client.add_file(posixpath.join(FC, "jobs", "results", f"{JOB_A}.json"), job(JOB_A))
    reader = FreecadReader(client, REF, FC + "/")

    records = run(reader.read_records(0))
    assert [r["id"] for r in records] == [JOB_A]
    assert set(records[0]) == {"id", "tool", "state", "arguments", "result", "error", "submitted_ms", "started_ms", "finished_ms"}
    assert run(reader.verify_dir()) == {"ok": True, "reason": "ok", "message": "", "detail": {"node_dir": FC}}
    with pytest.raises(ValueError):
        FreecadReader(client, REF, "relative/dir")


def test_freecad_reader_returns_none_without_jobs_dir():
    client = FakeClient()
    assert run(FreecadReader(client, REF, FC).read_records(0)) is None


def test_freecad_reader_reads_log_and_preview():
    client = FakeClient()
    client.add_file(posixpath.join(FC, "jobs", "logs", f"{JOB_A}.log"), "boom")
    client.add_file(posixpath.join(FC, "models", "previews", "a.png"), b"png")
    reader = FreecadReader(client, REF, FC)
    assert run(reader.read_log_tail(JOB_A)) == "boom"
    assert run(reader.read_preview(posixpath.join(FC, "models", "previews", "a.png"))) == b"png"


# ---------------------------------------------------------------- e2b.py


class FakeSdkFiles:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.calls: list[tuple] = []

    def write(self, path, data, user=None, **kwargs):
        self.calls.append(("write", path, user))
        self.store[path] = data if isinstance(data, bytes) else str(data).encode()

    def read(self, path, format="text", user=None, **kwargs):
        self.calls.append(("read", path, format, user))
        if path not in self.store:
            raise _sdk_exc("NotFoundException", f"no file {path}")
        return self.store[path]


class FakeSdkCommands:
    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple] = []

    def run(self, cmd, user=None, timeout=None, **kwargs):
        self.calls.append((cmd, user, timeout))
        if self.error is not None:
            raise self.error
        return self.result


class FakeSdkHandle:
    def __init__(self, sandbox_id: str, commands: FakeSdkCommands) -> None:
        self.sandbox_id = sandbox_id
        self.commands = commands
        self.files = FakeSdkFiles()
        self.killed = 0

    def kill(self, **opts):
        self.killed += 1
        return True


class FakeSdk:
    """Stands in for e2b_code_interpreter.Sandbox. Records calls, returns handles."""

    instances: ClassVar[list[FakeSdkHandle]] = []
    create_error: BaseException | None = None
    commands_result: Any = None
    commands_error: BaseException | None = None
    info_state: Any = "running"
    calls: ClassVar[list[tuple]] = []

    @classmethod
    def reset(cls) -> None:
        cls.instances = []
        cls.create_error = None
        cls.commands_result = None
        cls.commands_error = None
        cls.info_state = "running"
        cls.calls = []

    @classmethod
    def create(cls, template=None, timeout=None, **opts):
        cls.calls.append(("create", template, timeout, opts))
        if cls.create_error is not None:
            raise cls.create_error
        handle = FakeSdkHandle("sbx-new", FakeSdkCommands(cls.commands_result, cls.commands_error))
        cls.instances.append(handle)
        return handle

    @classmethod
    def connect(cls, sandbox_id, timeout=None, **opts):
        cls.calls.append(("connect", sandbox_id, opts))
        return FakeSdkHandle(sandbox_id, FakeSdkCommands(cls.commands_result, cls.commands_error))

    @classmethod
    def kill(cls, sandbox_id, **opts):
        cls.calls.append(("kill", sandbox_id, opts))
        return True

    @classmethod
    def get_info(cls, sandbox_id, **opts):
        cls.calls.append(("get_info", sandbox_id, opts))
        return type("Info", (), {"state": cls.info_state})()


@pytest.fixture
def sdk(monkeypatch):
    FakeSdk.reset()
    return FakeSdk


def _sdk_exc(name: str, message: str, **kwargs: Any) -> BaseException:
    from e2b import exceptions as sdk_errors

    return getattr(sdk_errors, name)(message, **kwargs)


def make_client(sdk: type[FakeSdk]) -> E2BSandboxClient:
    return E2BSandboxClient(domain="ap-test.example", api_key=SECRET, sandbox_cls=sdk)


def test_module_imports_without_sdk(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b_code_interpreter", None)
    import importlib

    module = importlib.import_module("app.sandbox.e2b")
    assert hasattr(module, "E2BSandboxClient")


def test_create_without_sdk_raises_config_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "e2b_code_interpreter", None)
    client = E2BSandboxClient(domain="d", api_key="k")
    with pytest.raises(SandboxError) as info:
        run(client.create("tool", 60))
    assert info.value.kind == KIND_CONFIG


def test_constructor_requires_domain_and_key():
    with pytest.raises(SandboxError) as info:
        E2BSandboxClient(domain="", api_key=SECRET)
    assert info.value.kind == KIND_CONFIG
    assert SECRET not in str(info.value)


def test_constructor_reads_app_config(monkeypatch):
    # Needs app/config.py from the scaffold branch. Skipped until that branch is merged here.
    config = pytest.importorskip("app.config")
    from pydantic import SecretStr

    settings = config.Settings(e2b_domain="cfg.example", e2b_api_key=SecretStr("cfg-key"))
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    client = E2BSandboxClient(sandbox_cls=FakeSdk)
    assert client._domain == "cfg.example"
    assert client._api_key == "cfg-key"


def test_repr_masks_api_key(sdk):
    client = make_client(sdk)
    assert SECRET not in repr(client)
    assert "***" in repr(client)


def test_create_maps_to_sdk_create_with_tool_as_template(sdk):
    client = make_client(sdk)
    ref = run(client.create("freecad-tool", 3600))
    assert ref == SandboxRef(sandbox_id="sbx-new", tool="freecad-tool")
    name, template, timeout, opts = sdk.calls[0]
    assert (name, template, timeout) == ("create", "freecad-tool", 3600)
    assert opts == {"api_key": SECRET, "domain": "ap-test.example"}


def test_run_passes_user_and_timeout_and_returns_result(sdk):
    sdk.commands_result = type("R", (), {"exit_code": 0, "stdout": "hi", "stderr": ""})()
    client = make_client(sdk)
    ref = run(client.create("t", 60))
    result = run(client.run(ref, "echo hi", timeout_s=30))
    assert result == CommandResult(exit_code=0, stdout="hi", stderr="")
    handle = sdk.instances[0]
    assert handle.commands.calls == [("echo hi", "user", 30)]


def test_run_non_zero_exit_is_a_result_not_an_error(sdk):
    from e2b.sandbox.commands.command_handle import CommandExitException

    sdk.commands_error = CommandExitException(stderr="bad", stdout="out", exit_code=2, error=None)
    client = make_client(sdk)
    ref = run(client.create("t", 60))
    result = run(client.run(ref, "false", timeout_s=5))
    assert result == CommandResult(exit_code=2, stdout="out", stderr="bad")


def test_write_and_read_use_files_api(sdk):
    client = make_client(sdk)
    ref = run(client.create("t", 60))
    run(client.write(ref, "/a.bin", b"\x00\x01"))
    assert run(client.read(ref, "/a.bin")) == b"\x00\x01"
    handle = sdk.instances[0]
    assert ("write", "/a.bin", "user") in handle.files.calls
    assert ("read", "/a.bin", "bytes", "user") in handle.files.calls


def test_read_missing_file_maps_to_not_found(sdk):
    client = make_client(sdk)
    ref = run(client.create("t", 60))
    with pytest.raises(SandboxError) as info:
        run(client.read(ref, "/missing"))
    assert info.value.kind == KIND_NOT_FOUND


def test_kill_uses_handle_then_static_kill_for_unknown_refs(sdk):
    client = make_client(sdk)
    ref = run(client.create("t", 60))
    run(client.kill(ref))
    assert sdk.instances[0].killed == 1
    # The handle was dropped, so a second kill goes through the static call by ID.
    run(client.kill(ref))
    assert ("kill", "sbx-new", {"api_key": SECRET, "domain": "ap-test.example"}) in sdk.calls


def test_connect_is_cached_per_sandbox_id(sdk):
    client = make_client(sdk)
    other = SandboxRef(sandbox_id="sbx-old", tool="t")
    run(client.write(other, "/x", b"1"))
    run(client.write(other, "/y", b"2"))
    assert [c[0] for c in sdk.calls].count("connect") == 1


def test_status_reads_state_by_id_without_resuming(sdk):
    from enum import Enum

    class State(Enum):
        PAUSED = "paused"

    sdk.info_state = State.PAUSED
    client = make_client(sdk)
    status = run(client.status(SandboxRef(sandbox_id="sbx-9", tool="t")))
    assert status == SandboxStatus(state="paused")
    assert sdk.calls[-1][0] == "get_info"


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (lambda: _sdk_exc("NotFoundException", "gone"), KIND_NOT_FOUND),
        (lambda: _sdk_exc("AuthenticationException", "denied"), KIND_AUTH),
        (lambda: _sdk_exc("TimeoutException", "slow"), KIND_TIMEOUT),
        (lambda: _sdk_exc("SandboxNotRunningException", "paused"), KIND_TIMEOUT),
    ],
)
def test_sdk_errors_map_to_kinds(sdk, exc, kind):
    sdk.create_error = exc()
    client = make_client(sdk)
    with pytest.raises(SandboxError) as info:
        run(client.create("t", 60))
    assert info.value.kind == kind


def test_sdk_error_message_never_echoes_api_key(sdk):
    sdk.create_error = _sdk_exc("AuthenticationException", f"invalid key {SECRET} for tenant")
    client = make_client(sdk)
    with pytest.raises(SandboxError) as info:
        run(client.create("t", 60))
    assert SECRET not in str(info.value)
    assert "***" in str(info.value)
    assert info.value.kind == KIND_AUTH


def test_sdk_error_keeps_status_code(sdk):
    exc = _sdk_exc("RateLimitException", "too many")
    exc.status_code = 429
    sdk.create_error = exc
    client = make_client(sdk)
    with pytest.raises(SandboxError) as info:
        run(client.create("t", 60))
    assert info.value.status_code == 429
    assert info.value.kind == client_mod.KIND_RATE_LIMIT


def test_unexpected_exception_maps_to_unknown(sdk):
    sdk.create_error = RuntimeError("boom")
    client = make_client(sdk)
    with pytest.raises(SandboxError) as info:
        run(client.create("t", 60))
    assert info.value.kind == client_mod.KIND_UNKNOWN
    assert "RuntimeError" in str(info.value)


def test_sdk_import_uses_builtins_not_at_module_load(monkeypatch):
    """The SDK is imported lazily: constructing the client does not touch e2b_code_interpreter."""
    real_import = builtins.__import__
    touched: list[str] = []

    def spy(name, *args, **kwargs):
        if name.startswith("e2b_code_interpreter"):
            touched.append(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", spy)
    E2BSandboxClient(domain="d", api_key="k", sandbox_cls=FakeSdk)
    assert touched == []
