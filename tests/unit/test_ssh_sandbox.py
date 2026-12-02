"""Unit tests for the SSH transport to the FreeCAD node. No real ssh connection is made."""

from __future__ import annotations

import asyncio
import subprocess

import pytest

from app.sandbox.client import (
    KIND_CONFIG,
    KIND_NOT_FOUND,
    KIND_SANDBOX,
    KIND_TIMEOUT,
    SandboxError,
    SandboxRef,
)
from app.sandbox.ssh import GUARD_DENIED, GUARD_NOT_FOUND, NodeTarget, SshSandboxClient
from app.sandbox.store import read_records, verify_dir

TARGET = NodeTarget(host="81.70.186.83", key_path="/etc/harness_cad/freecad_node_key", known_hosts="/etc/harness_cad/known_hosts")
REF = SandboxRef(sandbox_id="freecad-node", tool="cad")


class FakeRunner:
    """Records each ssh invocation and returns a scripted result."""

    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.calls: list[dict] = []
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.exception: BaseException | None = None

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), **kwargs})
        if self.exception is not None:
            raise self.exception
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)

    @property
    def last_remote(self) -> str:
        return self.calls[-1]["argv"][-1]


def run(coro):
    return asyncio.run(coro)


def make(runner: FakeRunner | None = None) -> tuple[SshSandboxClient, FakeRunner]:
    fake = runner or FakeRunner()
    return SshSandboxClient(TARGET, runner=fake), fake


# ---------------------------------------------------------------- configuration


def test_missing_config_is_reported_by_name_only() -> None:
    target = NodeTarget(host="", key_path="", known_hosts="/x")
    with pytest.raises(SandboxError) as exc:
        SshSandboxClient(target, runner=FakeRunner())
    assert exc.value.kind == KIND_CONFIG
    assert "FREECAD_NODE_HOST" in str(exc.value)
    assert "FREECAD_NODE_KEY_PATH" in str(exc.value)
    assert "FREECAD_NODE_KNOWN_HOSTS" not in str(exc.value)


def test_ssh_options_are_strict() -> None:
    client, fake = make()
    run(client.run(REF, "ping", timeout_s=5))
    argv = fake.calls[0]["argv"]
    assert argv[0] == "ssh"
    assert "IdentitiesOnly=yes" in argv
    assert "BatchMode=yes" in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert f"UserKnownHostsFile={TARGET.known_hosts}" in argv
    assert argv[-1] == "root@81.70.186.83" or "root@81.70.186.83" in argv


def test_repr_has_no_key_material() -> None:
    client, _ = make()
    text = repr(client)
    assert "81.70.186.83" in text
    assert "freecad_node_key" not in text


# ---------------------------------------------------------------- run / status


def test_run_returns_exit_code_and_output() -> None:
    client, _ = make(FakeRunner(returncode=1, stdout=b"out", stderr=b"err"))
    result = run(client.run(REF, "test -d /x", timeout_s=5))
    assert result.exit_code == 1
    assert result.stdout == "out"
    assert result.stderr == "err"


def test_guard_denied_maps_to_invalid_error() -> None:
    client, _ = make(FakeRunner(returncode=GUARD_DENIED))
    with pytest.raises(SandboxError) as exc:
        run(client.run(REF, "rm -rf /", timeout_s=5))
    assert exc.value.kind == "invalid"


def test_ssh_transport_failure_is_sandbox_error() -> None:
    client, _ = make(FakeRunner(returncode=255, stderr=b"Permission denied"))
    with pytest.raises(SandboxError) as exc:
        run(client.run(REF, "ping", timeout_s=5))
    assert exc.value.kind == KIND_SANDBOX


def test_timeout_is_mapped() -> None:
    fake = FakeRunner()
    fake.exception = subprocess.TimeoutExpired(cmd="ssh", timeout=5)
    client, _ = make(fake)
    with pytest.raises(SandboxError) as exc:
        run(client.run(REF, "ping", timeout_s=5))
    assert exc.value.kind == KIND_TIMEOUT


def test_status_reports_running_when_ping_succeeds() -> None:
    client, _ = make()
    assert run(client.status(REF)).state == "running"


def test_status_failure_raises() -> None:
    client, _ = make(FakeRunner(returncode=255))
    with pytest.raises(SandboxError):
        run(client.status(REF))


# ---------------------------------------------------------------- read / write


def test_read_returns_bytes() -> None:
    client, fake = make(FakeRunner(stdout=b"\xe4\xb8\xad"))
    data = run(client.read(REF, "/opt/freecad-node/data/freecad/jobs/logs/fc-0123456789ab.log"))
    assert data == "中".encode()
    assert fake.last_remote.startswith("read -- ")


def test_read_missing_file_is_not_found() -> None:
    client, _ = make(FakeRunner(returncode=GUARD_NOT_FOUND))
    with pytest.raises(SandboxError) as exc:
        run(client.read(REF, "/opt/freecad-node/data/freecad/x"))
    assert exc.value.kind == KIND_NOT_FOUND


def test_write_sends_bytes_on_stdin() -> None:
    client, fake = make()
    run(client.write(REF, "/opt/freecad-node/data/freecad/jobs/queue/fc-0123456789ab.json", b"{}"))
    assert fake.calls[0]["input"] == b"{}"
    assert fake.last_remote.startswith("write -- ")


def test_paths_with_spaces_are_quoted_in_remote_command() -> None:
    client, fake = make()
    run(client.read(REF, "/opt/freecad-node/data/freecad/a b.json"))
    # shlex quotes the path, so the guard sees one argument.
    assert "'/opt/freecad-node/data/freecad/a b.json'" in fake.last_remote


# ---------------------------------------------------------------- integration with the store reader


def test_verify_dir_runs_through_ssh_commands() -> None:
    """The store issues `stat`, `test` and `kill` as shell commands. Check that the SSH client
    passes them through to ssh, and that the store's error path is reached on refusal."""
    fake = FakeRunner(returncode=1)  # stat fails, so the directory is reported missing
    client, fake = make(fake)
    result = run(verify_dir(client, REF, "/opt/freecad-node/data/freecad"))
    assert result.ok is False
    assert result.reason == "no_directory"
    assert any("stat" in call["argv"][-1] for call in fake.calls)


def test_read_records_returns_none_when_directory_missing() -> None:
    client, _ = make(FakeRunner(returncode=1))
    assert run(read_records(client, REF, "/opt/freecad-node/data/freecad")) is None
