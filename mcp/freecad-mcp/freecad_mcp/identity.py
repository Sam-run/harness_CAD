"""MCP 实例登记：让 Node 侧确认自己读的目录就是 MCP 正在写的目录。

背景：Node 侧（cad_job_status 等）只读 FreeCAD 任务目录来获知执行进度，MCP 是写入方。两边各自从配置里解析目录，
没有任何地方保证它们一致；指错时 Node 读到的是一个空目录，会把"已经做完的步骤"当成"一步没做"。

做法：MCP 启动时在数据目录下写 instances/<pid>.json，记录自己实际使用的目录。Node 读取前核对。
核对用设备号加 inode，不用路径字符串：macOS 默认不区分大小写，符号链接也会让同一个目录有多个写法，
只有 inode 能确定"是不是同一个目录"。路径只用于给人看的提示。

每个进程一个文件，而不是共用一个：几个会话各起一个 MCP 指向同一目录时，一个退出不会抹掉另一个的登记。
进程异常退出留下的文件由 Node 按 pid 是否存活判断，也会在下一次启动时被清理。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .jobs import _atomic_write

INSTANCES_DIR = "instances"
SCHEMA = 1
_FILE_RE = re.compile(r"^(\d+)\.json$")


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 进程存在，只是不属于当前用户
    return True


def build_record(data_dir: Path, pid: int | None = None) -> dict[str, Any]:
    data_dir = Path(data_dir)
    st = data_dir.stat()
    return {
        "schema": SCHEMA,
        "pid": pid if pid is not None else os.getpid(),
        "started_at": time.time(),
        "data_dir": str(data_dir.resolve()),
        # 字符串：inode 是 64 位，转成 JSON 数字再被 JavaScript 读成 double 会丢精度
        "dev": str(st.st_dev),
        "ino": str(st.st_ino),
    }


def _instances(data_dir: Path) -> Path:
    return Path(data_dir) / INSTANCES_DIR


def prune_dead(data_dir: Path) -> list[int]:
    """删除已经不存在的进程留下的登记，返回被删的 pid。"""
    removed: list[int] = []
    folder = _instances(data_dir)
    if not folder.is_dir():
        return removed
    for path in folder.iterdir():
        match = _FILE_RE.match(path.name)
        if not match:
            continue
        pid = int(match.group(1))
        if not pid_alive(pid):
            path.unlink(missing_ok=True)
            removed.append(pid)
    return removed


def register(data_dir: Path, pid: int | None = None) -> Path:
    """登记当前进程。先清理已退出进程的残留，再写自己的记录。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    prune_dead(data_dir)
    record = build_record(data_dir, pid)
    path = _instances(data_dir) / f"{record['pid']}.json"
    _atomic_write(path, record)
    return path


def unregister(data_dir: Path, pid: int | None = None) -> None:
    """只删自己的记录，不动别的进程的。"""
    _instances(data_dir).joinpath(f"{pid if pid is not None else os.getpid()}.json").unlink(missing_ok=True)


def read_instances(data_dir: Path) -> list[dict[str, Any]]:
    """读出所有登记，坏文件跳过。测试用。"""
    out: list[dict[str, Any]] = []
    folder = _instances(data_dir)
    if not folder.is_dir():
        return out
    for path in sorted(folder.iterdir()):
        if not _FILE_RE.match(path.name):
            continue
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    return out
