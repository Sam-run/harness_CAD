"""SandboxClient over SSH, for the FreeCAD execution node (address from FREECAD_NODE_HOST).

The node is not an Agent sandbox. It is a fixed host that runs the FreeCAD executor. This client
reaches it with `ssh` and a dedicated key. The key is restricted on the node by a forced command
(deploy/freecad-node/guard.py), so only the operations listed in the guard can run. Everything
else is refused on the node side, whatever this client sends.

Each call starts one `ssh` process. The store reads a few files per request, so that is cheap
enough and avoids keeping a connection open.
"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from app.sandbox.client import (
    KIND_CONFIG,
    KIND_NOT_FOUND,
    KIND_SANDBOX,
    KIND_TIMEOUT,
    CommandResult,
    SandboxError,
    SandboxRef,
    SandboxStatus,
)

# Fixed sandbox id: there is one node, not a sandbox per task.
NODE_SANDBOX_ID = "freecad-node"

# Exit codes used by deploy/freecad-node/guard.py.
GUARD_NOT_FOUND = 4
GUARD_DENIED = 5

# ssh itself exits 255 when the connection or authentication fails.
SSH_TRANSPORT_FAILURE = 255

DEFAULT_CONNECT_TIMEOUT_S = 10
DEFAULT_COMMAND_TIMEOUT_S = 30

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class NodeTarget:
    """Where the FreeCAD node is and how to authenticate to it."""

    host: str
    key_path: str
    known_hosts: str
    user: str = "root"
    port: int = 22

    def missing(self) -> list[str]:
        names = []
        if not self.host:
            names.append("FREECAD_NODE_HOST")
        if not self.key_path:
            names.append("FREECAD_NODE_KEY_PATH")
        if not self.known_hosts:
            names.append("FREECAD_NODE_KNOWN_HOSTS")
        return names


class SshSandboxClient:
    """SandboxClient backed by `ssh` to the FreeCAD node.

    `runner` lets tests replace subprocess.run. The default is subprocess.run.
    """

    def __init__(self, target: NodeTarget, *, runner: Runner | None = None) -> None:
        missing = target.missing()
        if missing:
            raise SandboxError(f"FreeCAD 节点配置缺少：{'、'.join(missing)}", kind=KIND_CONFIG)
        self._target = target
        self._runner: Runner = runner or subprocess.run

    def __repr__(self) -> str:
        # The key path is not a secret, but keep the repr short and never include file contents.
        return f"SshSandboxClient(host={self._target.host!r}, user={self._target.user!r})"

    def _argv(self) -> list[str]:
        t = self._target
        return [
            "ssh",
            "-i",
            t.key_path,
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={t.known_hosts}",
            "-o",
            f"ConnectTimeout={DEFAULT_CONNECT_TIMEOUT_S}",
            "-p",
            str(t.port),
            f"{t.user}@{t.host}",
        ]

    def _exec(
        self,
        remote_cmd: str,
        *,
        stdin: bytes | None = None,
        timeout_s: float,
        op: str,
    ) -> subprocess.CompletedProcess:
        argv = self._argv() + [remote_cmd]
        try:
            proc = self._runner(
                argv,
                input=stdin,
                capture_output=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise SandboxError(f"{op} timed out after {timeout_s:g}s", kind=KIND_TIMEOUT) from None
        except OSError as exc:
            raise SandboxError(f"{op} could not start ssh: {type(exc).__name__}", kind=KIND_CONFIG) from None
        if proc.returncode == SSH_TRANSPORT_FAILURE:
            raise SandboxError(f"{op} failed: ssh could not reach the FreeCAD node", kind=KIND_SANDBOX)
        return proc

    @staticmethod
    def _text(data: bytes | str | None) -> str:
        if data is None:
            return ""
        if isinstance(data, bytes):
            return data.decode("utf-8", errors="replace")
        return data

    async def create(self, tool: str, timeout_s: int) -> SandboxRef:
        # There is nothing to create: the node is always there. Reachability is checked by status().
        return SandboxRef(sandbox_id=NODE_SANDBOX_ID, tool=tool)

    async def run(self, ref: SandboxRef, cmd: str, *, timeout_s: int) -> CommandResult:
        proc = await asyncio.to_thread(self._exec, cmd, timeout_s=timeout_s or DEFAULT_COMMAND_TIMEOUT_S, op="run")
        if proc.returncode == GUARD_DENIED:
            raise SandboxError("run refused by the FreeCAD node", kind="invalid")
        return CommandResult(
            exit_code=proc.returncode,
            stdout=self._text(proc.stdout),
            stderr=self._text(proc.stderr),
        )

    async def write(self, ref: SandboxRef, path: str, data: bytes) -> None:
        proc = await asyncio.to_thread(
            self._exec,
            _join(["write", "--", path]),
            stdin=data,
            timeout_s=DEFAULT_COMMAND_TIMEOUT_S,
            op="write",
        )
        if proc.returncode != 0:
            raise _refused("write", proc)

    async def read(self, ref: SandboxRef, path: str) -> bytes:
        proc = await asyncio.to_thread(
            self._exec,
            _join(["read", "--", path]),
            timeout_s=DEFAULT_COMMAND_TIMEOUT_S,
            op="read",
        )
        if proc.returncode == GUARD_NOT_FOUND:
            raise SandboxError(f"read failed: {path} not found", kind=KIND_NOT_FOUND)
        if proc.returncode != 0:
            raise _refused("read", proc)
        return proc.stdout

    async def kill(self, ref: SandboxRef) -> None:
        # The node is shared and is not stopped per task. Nothing to do.
        return None

    async def status(self, ref: SandboxRef) -> SandboxStatus:
        proc = await asyncio.to_thread(self._exec, "ping", timeout_s=DEFAULT_COMMAND_TIMEOUT_S, op="status")
        if proc.returncode != 0:
            raise _refused("status", proc)
        return SandboxStatus(state="running")


def _join(argv: Sequence[str]) -> str:
    import shlex

    return shlex.join(list(argv))


def _refused(op: str, proc: Any) -> SandboxError:
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[:300]
    return SandboxError(f"{op} failed on the FreeCAD node (exit {proc.returncode}): {stderr}", kind=KIND_SANDBOX)


def node_target_from_settings() -> NodeTarget:
    """Build NodeTarget from app.config. Read lazily so importing this module needs no settings."""
    from app.config import get_settings

    s = get_settings()
    return NodeTarget(
        host=s.freecad_node_host,
        key_path=s.freecad_node_key_path,
        known_hosts=s.freecad_node_known_hosts,
        user=s.freecad_node_user,
    )
