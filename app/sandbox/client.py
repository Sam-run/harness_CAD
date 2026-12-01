"""Sandbox transport contract used by the backend (doc 7.5).

Business code depends only on the SandboxClient protocol. E2BSandboxClient (app/sandbox/e2b.py)
implements it with the E2B-compatible SDK (option A). An HTTP client for option B (doc 6.3) can
implement the same protocol without changes to callers.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

# SandboxError.kind values. Callers branch on these, never on message text.
KIND_NOT_FOUND = "not_found"
KIND_TIMEOUT = "timeout"
KIND_AUTH = "auth"
KIND_RATE_LIMIT = "rate_limit"
KIND_BUSY = "busy"
KIND_NO_SPACE = "no_space"
KIND_INVALID = "invalid"
KIND_SANDBOX = "sandbox"
KIND_CONFIG = "config"
KIND_UNKNOWN = "unknown"


class SandboxError(Exception):
    """A sandbox operation failed.

    The message is safe to log: it never contains credentials.
    """

    def __init__(self, message: str, *, kind: str = KIND_UNKNOWN, status_code: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code


@dataclass(frozen=True)
class SandboxRef:
    """Identifies one sandbox instance and the sandbox tool (template) it was created from."""

    sandbox_id: str
    tool: str


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class SandboxStatus:
    state: str


class SandboxClient(Protocol):
    async def create(self, tool: str, timeout_s: int) -> SandboxRef: ...

    async def run(self, ref: SandboxRef, cmd: str, *, timeout_s: int) -> CommandResult: ...

    async def write(self, ref: SandboxRef, path: str, data: bytes) -> None: ...

    async def read(self, ref: SandboxRef, path: str) -> bytes: ...

    async def kill(self, ref: SandboxRef) -> None: ...

    async def status(self, ref: SandboxRef) -> SandboxStatus: ...
