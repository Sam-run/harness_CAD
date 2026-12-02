"""Tests for deploy/freecad-node/guard.py, the forced command that runs on the FreeCAD node.

The guard is run as a subprocess with SSH_ORIGINAL_COMMAND set, the way sshd runs it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parents[2] / "deploy" / "freecad-node" / "guard.py"
DENIED = 5
NOT_FOUND = 4


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    data = tmp_path / "freecad"
    (data / "jobs" / "queue").mkdir(parents=True)
    (data / "jobs" / "logs").mkdir(parents=True)
    (data / "jobs" / "results").mkdir(parents=True)
    (data / "jobs" / "queue" / "fc-0123456789ab.json").write_text("{}")
    (data / "jobs" / "logs" / "fc-0123456789ab.log").write_text("中文日志")
    return data


def guard(command: str, root: Path, stdin: bytes = b"") -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "SSH_ORIGINAL_COMMAND": command,
        "AICAD_DATA_DIR": str(root),
    }
    return subprocess.run([sys.executable, str(GUARD)], input=stdin, capture_output=True, env=env, check=False)


# ---------------------------------------------------------------- allowed operations


def test_ping(root: Path) -> None:
    assert guard("ping", root).returncode == 0


def test_test_d_inside_root(root: Path) -> None:
    assert guard(f"test -d {root}", root).returncode == 0
    assert guard(f"test -d {root / 'missing'}", root).returncode == 1


def test_stat_identity_and_size(root: Path) -> None:
    out = guard(f"stat -L -c '%d %i' -- {root}", root)
    assert out.returncode == 0
    assert len(out.stdout.split()) == 2
    size = guard(f"stat -L -c '%s' -- {root / 'jobs' / 'logs' / 'fc-0123456789ab.log'}", root)
    assert size.returncode == 0
    assert size.stdout.strip() == str(len("中文日志".encode())).encode()


def test_kill_zero_own_pid(root: Path) -> None:
    assert guard(f"kill -0 {os.getpid()}", root).returncode == 0


def test_kill_zero_missing_pid(root: Path) -> None:
    assert guard("kill -0 999999", root).returncode == 1


def test_read_returns_bytes(root: Path) -> None:
    out = guard(f"read -- {root / 'jobs' / 'logs' / 'fc-0123456789ab.log'}", root)
    assert out.returncode == 0
    assert out.stdout.decode("utf-8") == "中文日志"


def test_read_missing_is_not_found(root: Path) -> None:
    assert guard(f"read -- {root / 'nope.json'}", root).returncode == NOT_FOUND


def test_write_then_read_roundtrip(root: Path) -> None:
    target = root / "jobs" / "queue" / "fc-aaaaaaaaaaaa.json"
    assert guard(f"write -- {target}", root, stdin=b'{"a":1}').returncode == 0
    assert target.read_bytes() == b'{"a":1}'


def test_written_file_is_world_readable(root: Path) -> None:
    # The worker runs as a different user from the guard (root), so written files must be readable by it.
    target = root / "jobs" / "queue" / "fc-bbbbbbbbbbbb.json"
    assert guard(f"write -- {target}", root, stdin=b"{}").returncode == 0
    assert (target.stat().st_mode & 0o777) == 0o644


def test_find_lists_regular_files_only(root: Path) -> None:
    fmt = r"%s\t%T@\t%f\n"
    out = guard(f"find {root / 'jobs' / 'queue'} -mindepth 1 -maxdepth 1 -type f -printf '{fmt}'", root)
    assert out.returncode == 0
    assert b"fc-0123456789ab.json" in out.stdout


# ---------------------------------------------------------------- refused


@pytest.mark.parametrize(
    "command",
    [
        "ls /",
        "sh -c id",
        "cat /etc/passwd",
        "rm -rf /tmp/x",
        "python3 -c 'print(1)'",
        "",
        "ping extra",
        "test -e /tmp",
        "stat -c %s /etc/passwd",
        "kill -9 1",
        "kill -0 notapid",
    ],
)
def test_unknown_or_malformed_commands_refused(command: str, root: Path) -> None:
    result = guard(command, root)
    assert result.returncode == DENIED


def test_path_outside_root_refused(root: Path) -> None:
    assert guard("read -- /etc/passwd", root).returncode == DENIED
    assert guard("write -- /tmp/evil", root, stdin=b"x").returncode == DENIED
    assert guard("test -d /etc", root).returncode == DENIED


def test_dotdot_traversal_refused(root: Path) -> None:
    evil = f"{root}/../../etc/passwd"
    assert guard(f"read -- {evil}", root).returncode == DENIED


def test_relative_path_refused(root: Path) -> None:
    assert guard("read -- jobs/logs/x.log", root).returncode == DENIED


def test_symlink_pointing_outside_refused(root: Path, tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("s3cret")
    link = root / "jobs" / "logs" / "link.log"
    link.symlink_to(secret)
    assert guard(f"read -- {link}", root).returncode == DENIED


def test_empty_original_command_refused(root: Path) -> None:
    env = {"PATH": os.environ.get("PATH", ""), "AICAD_DATA_DIR": str(root)}
    result = subprocess.run([sys.executable, str(GUARD)], capture_output=True, env=env, check=False)
    assert result.returncode == DENIED


def test_no_shell_metacharacter_execution(root: Path, tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    guard(f"read -- {root}/x; touch {marker}", root)
    assert not marker.exists()


def test_write_size_limit(root: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("guard", GUARD)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    assert mod.MAX_WRITE_BYTES == 64 * 1024 * 1024
