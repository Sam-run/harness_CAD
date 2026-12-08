"""Unit tests for app/sandbox/client.py and the E2B client. Everything runs against in-memory fakes. No live sandbox is contacted."""

from __future__ import annotations

import asyncio
import builtins
import sys
from dataclasses import FrozenInstanceError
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

REF = SandboxRef(sandbox_id="sbx-1", tool="freecad-tool")
SECRET = "e2b_super_secret_key"


def run(coro):
    return asyncio.run(coro)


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


def test_client_implementations_have_protocol_methods():
    from app.sandbox.ssh import SshSandboxClient

    for cls in (E2BSandboxClient, SshSandboxClient):
        for name in ("create", "run", "write", "read", "kill", "status"):
            assert callable(getattr(cls, name)), (cls.__name__, name)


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
