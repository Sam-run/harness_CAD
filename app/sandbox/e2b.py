"""E2B-compatible SDK adapter for the sandbox protocol (doc 7.5, option A).

The e2b-code-interpreter SDK is imported only when a call needs it, so this module imports
without the SDK installed. Credentials come from app/config.py (E2B_DOMAIN, E2B_API_KEY).

The SDK is synchronous. Each call runs in a worker thread through asyncio.to_thread.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

from app.sandbox.client import (
    KIND_AUTH,
    KIND_BUSY,
    KIND_CONFIG,
    KIND_INVALID,
    KIND_NO_SPACE,
    KIND_NOT_FOUND,
    KIND_RATE_LIMIT,
    KIND_SANDBOX,
    KIND_TIMEOUT,
    KIND_UNKNOWN,
    CommandResult,
    SandboxError,
    SandboxRef,
    SandboxStatus,
)

SECRET_MASK = "***"
ERROR_TEXT_LIMIT = 200


def _command_exit_types() -> tuple[type[BaseException], ...]:
    """The SDK raises CommandExitException for a non-zero exit. Empty tuple when the SDK is absent."""
    try:
        from e2b.sandbox.commands.command_handle import CommandExitException
    except ImportError:
        return ()
    return (CommandExitException,)


def _kind_for(exc: BaseException, sdk_errors: Any) -> str:
    # Subclasses first: NotFound, Auth and RateLimit are checked before their broader parents.
    if isinstance(exc, sdk_errors.NotFoundException):
        return KIND_NOT_FOUND
    if isinstance(exc, sdk_errors.AuthenticationException):
        return KIND_AUTH
    if isinstance(exc, sdk_errors.RateLimitException):
        return KIND_RATE_LIMIT
    if isinstance(exc, sdk_errors.ServiceBusyException):
        return KIND_BUSY
    if isinstance(exc, sdk_errors.NotEnoughSpaceException):
        return KIND_NO_SPACE
    if isinstance(exc, sdk_errors.InvalidArgumentException):
        return KIND_INVALID
    # SandboxNotRunningException and SandboxUnreachableException are TimeoutException subclasses.
    if isinstance(exc, sdk_errors.TimeoutException):
        return KIND_TIMEOUT
    if isinstance(exc, sdk_errors.SandboxException):
        return KIND_SANDBOX
    return KIND_UNKNOWN


def map_sdk_error(op: str, exc: BaseException, *, secrets: Iterable[str] = ()) -> SandboxError:
    """Turn an SDK exception into SandboxError. Any secret in the SDK message is replaced with a mask."""
    try:
        from e2b import exceptions as sdk_errors
    except ImportError:
        return SandboxError(f"{op} failed", kind=KIND_UNKNOWN)
    status_code = getattr(exc, "status_code", None)
    text = str(exc)[:ERROR_TEXT_LIMIT]
    for secret in secrets:
        if secret:
            text = text.replace(secret, SECRET_MASK)
    message = f"{op} failed: {type(exc).__name__}"
    if status_code:
        message += f" (HTTP {status_code})"
    if text:
        message += f": {text}"
    return SandboxError(message, kind=_kind_for(exc, sdk_errors), status_code=status_code)


class E2BSandboxClient:
    """SandboxClient backed by e2b-code-interpreter.

    domain and api_key default to app.config settings. sandbox_cls lets tests inject a
    replacement for the SDK's Sandbox class. user is the identity for commands and file access.
    """

    def __init__(
        self,
        *,
        domain: str | None = None,
        api_key: str | None = None,
        user: str = "user",
        sandbox_cls: Any = None,
    ) -> None:
        if domain is None or api_key is None:
            # 延迟导入：只有在真正构造客户端时才读取配置
            from app.config import get_settings

            settings = get_settings()
            if domain is None:
                domain = settings.e2b_domain
            if api_key is None:
                api_key = settings.e2b_api_key.get_secret_value()
        if not domain or not api_key:
            raise SandboxError("E2B_DOMAIN and E2B_API_KEY must be set", kind=KIND_CONFIG)
        self._domain = domain
        self._api_key = api_key
        self._user = user
        self._sandbox_cls = sandbox_cls
        # Sandbox handles created or connected by this client, keyed by sandbox_id.
        self._handles: dict[str, Any] = {}

    def __repr__(self) -> str:
        return f"E2BSandboxClient(domain={self._domain!r}, api_key={SECRET_MASK!r}, user={self._user!r})"

    def _sdk(self) -> Any:
        if self._sandbox_cls is None:
            try:
                from e2b_code_interpreter import Sandbox
            except ImportError:
                raise SandboxError("e2b-code-interpreter is not installed", kind=KIND_CONFIG) from None
            self._sandbox_cls = Sandbox
        return self._sandbox_cls

    def _opts(self) -> dict[str, str]:
        return {"api_key": self._api_key, "domain": self._domain}

    async def _call(self, op: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001 SDK 会抛出多种异常类型，统一经 map_sdk_error 转为 SandboxError，不吞掉原因
            raise map_sdk_error(op, exc, secrets=(self._api_key,)) from None

    async def _handle(self, ref: SandboxRef) -> Any:
        handle = self._handles.get(ref.sandbox_id)
        if handle is None:
            handle = await self._call("connect", self._sdk().connect, ref.sandbox_id, **self._opts())
            self._handles[ref.sandbox_id] = handle
        return handle

    async def create(self, tool: str, timeout_s: int) -> SandboxRef:
        sandbox = await self._call("create", self._sdk().create, template=tool, timeout=timeout_s, **self._opts())
        self._handles[sandbox.sandbox_id] = sandbox
        return SandboxRef(sandbox_id=sandbox.sandbox_id, tool=tool)

    async def run(self, ref: SandboxRef, cmd: str, *, timeout_s: int) -> CommandResult:
        handle = await self._handle(ref)
        try:
            result = await asyncio.to_thread(handle.commands.run, cmd, user=self._user, timeout=timeout_s)
        except _command_exit_types() as exc:
            # A non-zero exit is a normal outcome for the caller, not a transport failure.
            return CommandResult(exit_code=exc.exit_code, stdout=exc.stdout, stderr=exc.stderr)
        except Exception as exc:  # noqa: BLE001 SDK 会抛出多种异常类型，统一经 map_sdk_error 转为 SandboxError，不吞掉原因
            raise map_sdk_error("run", exc, secrets=(self._api_key,)) from None
        return CommandResult(exit_code=result.exit_code, stdout=result.stdout, stderr=result.stderr)

    async def write(self, ref: SandboxRef, path: str, data: bytes) -> None:
        handle = await self._handle(ref)
        await self._call("write", handle.files.write, path, data, user=self._user)

    async def read(self, ref: SandboxRef, path: str) -> bytes:
        handle = await self._handle(ref)
        return await self._call("read", handle.files.read, path, format="bytes", user=self._user)

    async def kill(self, ref: SandboxRef) -> None:
        handle = self._handles.pop(ref.sandbox_id, None)
        if handle is not None:
            await self._call("kill", handle.kill)
        else:
            # Not connected in this process: kill by ID without resuming the sandbox.
            await self._call("kill", self._sdk().kill, ref.sandbox_id, **self._opts())

    async def status(self, ref: SandboxRef) -> SandboxStatus:
        # Static get_info by ID, so a paused sandbox is reported and not resumed.
        info = await self._call("status", self._sdk().get_info, ref.sandbox_id, **self._opts())
        state = getattr(info.state, "value", info.state)
        return SandboxStatus(state=str(state))
