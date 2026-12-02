#!/usr/bin/env python3
"""Forced command for the web app's SSH key on the FreeCAD node.

sshd runs this script for every connection made with the restricted key
(`command="..."` in authorized_keys). The client's command is in SSH_ORIGINAL_COMMAND. The script
accepts only the operations the web app uses and refuses everything else:

    ping                          exit 0
    test -d <dir>                 exit 0 if <dir> is a directory under the data root
    find <dir> -mindepth 1 -maxdepth 1 -type f -printf ...
    stat -L -c <fmt> -- <path>    <path> under the data root
    kill -0 <pid>                 pid must be an integer
    read -- <path>                prints the file; exit 4 when it is missing
    write -- <path>               writes stdin to <path>, atomically

Paths must resolve under AICAD_DATA_DIR (the same directory the executor uses). Symlinks that
point outside it are refused. Exit 5 means the command was refused.

Nothing here runs a shell: argv is parsed with shlex and exec is never used.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

DATA_ROOT = Path(os.environ.get("AICAD_DATA_DIR", "/opt/freecad-node/data/freecad")).resolve()
MAX_WRITE_BYTES = 64 * 1024 * 1024

EXIT_NOT_FOUND = 4
EXIT_DENIED = 5


def deny(message: str) -> int:
    print(f"refused: {message}", file=sys.stderr)
    return EXIT_DENIED


def inside_root(path: str) -> Path | None:
    """Resolve path and return it when it is under DATA_ROOT. Symlinks are followed before the check."""
    if not path or "\x00" in path:
        return None
    candidate = Path(path)
    if not candidate.is_absolute():
        return None
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    try:
        resolved.relative_to(DATA_ROOT)
    except ValueError:
        return None
    return resolved


def cmd_ping(args: list[str]) -> int:
    return 0 if not args else deny("ping takes no arguments")


def cmd_test(args: list[str]) -> int:
    if len(args) != 2 or args[0] != "-d":
        return deny("only `test -d <dir>` is allowed")
    path = inside_root(args[1])
    if path is None:
        return deny("path outside the data root")
    return 0 if path.is_dir() else 1


def cmd_find(args: list[str]) -> int:
    # args: <dir> -mindepth 1 -maxdepth 1 -type f -printf <fmt>
    expected = ["-mindepth", "1", "-maxdepth", "1", "-type", "f", "-printf"]
    if len(args) != 1 + len(expected) + 1 or args[1 : 1 + len(expected)] != expected:
        return deny("only `find <dir> -mindepth 1 -maxdepth 1 -type f -printf <fmt>` is allowed")
    path = inside_root(args[0])
    if path is None:
        return deny("path outside the data root")
    fmt = args[-1]
    if fmt != r"%s\t%T@\t%f\n":
        return deny("unexpected -printf format")
    if not path.is_dir():
        return 1
    # Same lines as `find -printf '%s\t%T@\t%f\n'` (regular files, not following symlinks), built
    # in Python so the result does not depend on which `find` the host has.
    for entry in os.scandir(path):
        if not entry.is_file(follow_symlinks=False):
            continue
        st = entry.stat(follow_symlinks=False)
        sys.stdout.write(f"{st.st_size}\t{st.st_mtime:.6f}\t{entry.name}\n")
    return 0


def cmd_stat(args: list[str]) -> int:
    # stat -L -c <fmt> -- <path>
    if len(args) != 5 or args[0] != "-L" or args[1] != "-c" or args[3] != "--":
        return deny("only `stat -L -c <fmt> -- <path>` is allowed")
    fmt = args[2]
    if fmt not in ("%d %i", "%s"):
        return deny("unexpected stat format")
    path = inside_root(args[4])
    if path is None:
        return deny("path outside the data root")
    if not path.exists():
        return 1
    st = path.stat()
    if fmt == "%d %i":
        print(f"{st.st_dev} {st.st_ino}")
    else:
        print(st.st_size)
    return 0


def cmd_kill(args: list[str]) -> int:
    if len(args) != 2 or args[0] != "-0" or not args[1].isdigit():
        return deny("only `kill -0 <pid>` is allowed")
    pid = int(args[1])
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return 1
    except PermissionError:
        print("Operation not permitted", file=sys.stderr)
        return 1
    return 0


def cmd_read(args: list[str]) -> int:
    if len(args) != 2 or args[0] != "--":
        return deny("only `read -- <path>` is allowed")
    path = inside_root(args[1])
    if path is None:
        return deny("path outside the data root")
    if not path.is_file():
        return EXIT_NOT_FOUND
    sys.stdout.buffer.write(path.read_bytes())
    return 0


def cmd_write(args: list[str]) -> int:
    if len(args) != 2 or args[0] != "--":
        return deny("only `write -- <path>` is allowed")
    path = inside_root(args[1])
    if path is None:
        return deny("path outside the data root")
    data = sys.stdin.buffer.read(MAX_WRITE_BYTES + 1)
    if len(data) > MAX_WRITE_BYTES:
        return deny("write exceeds the size limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write to a temp file in the same directory, then rename, so readers never see a partial file.
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        # mkstemp creates 0600. The worker runs as another user and must read these files.
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return 0


COMMANDS = {
    "ping": cmd_ping,
    "test": cmd_test,
    "find": cmd_find,
    "stat": cmd_stat,
    "kill": cmd_kill,
    "read": cmd_read,
    "write": cmd_write,
}


def main() -> int:
    original = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    if not original:
        return deny("no command")
    try:
        argv = shlex.split(original)
    except ValueError:
        return deny("unparseable command")
    if not argv:
        return deny("empty command")
    handler = COMMANDS.get(argv[0])
    if handler is None:
        return deny(f"command not allowed: {argv[0]}")
    return handler(argv[1:])


if __name__ == "__main__":
    sys.exit(main())
