"""Sandbox layer: transport protocol, E2B SDK client, and the FreeCAD task-store reader."""

from app.sandbox.client import (
    CommandResult,
    SandboxClient,
    SandboxError,
    SandboxRef,
    SandboxStatus,
)
from app.sandbox.e2b import E2BSandboxClient
from app.sandbox.store import (
    FreecadReader,
    JobRecord,
    VerifyResult,
    model_file_path,
    preview_path,
    read_log_tail,
    read_preview,
    read_records,
    resolve_freecad_dir,
    verify_dir,
)

__all__ = [
    "CommandResult",
    "E2BSandboxClient",
    "FreecadReader",
    "JobRecord",
    "SandboxClient",
    "SandboxError",
    "SandboxRef",
    "SandboxStatus",
    "VerifyResult",
    "model_file_path",
    "preview_path",
    "read_log_tail",
    "read_preview",
    "read_records",
    "resolve_freecad_dir",
    "verify_dir",
]
