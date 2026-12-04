"""Tests for deploy/freecad-node/cleanup.py：只删过期的执行记录和备份，其他文件一概不动。"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "freecad-node" / "cleanup.py"
DAY = 86400.0
NOW = 2_000_000_000.0


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("node_cleanup", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


cleanup_module = load()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    data = tmp_path / "freecad"
    for name in ("queue", "running", "results", "logs"):
        (data / "jobs" / name).mkdir(parents=True)
    (data / "models" / "previews").mkdir(parents=True)
    return data


def make(path: Path, age_days: float, content: str = "x") -> Path:
    path.write_text(content)
    stamp = NOW - age_days * DAY
    os.utime(path, (stamp, stamp))
    return path


def run(root: Path, **kwargs):
    return cleanup_module.cleanup(root, now=NOW, **kwargs)


# ---------------------------------------------------------------- 该删的


def test_删除过期的结果和日志(root: Path) -> None:
    old_result = make(root / "jobs" / "results" / "fc-0123456789ab.json", 8)
    old_log = make(root / "jobs" / "logs" / "fc-0123456789ab.log", 8)

    summary = run(root)

    assert not old_result.exists() and not old_log.exists()
    assert summary.removed == {"results": 1, "logs": 1, "backups": 0}


def test_删除过期的备份文件(root: Path) -> None:
    backup = make(root / "models" / "Part_7e349f3b.20261204-103050.FCBak", 4)

    summary = run(root)

    assert not backup.exists()
    assert summary.removed["backups"] == 1


def test_统计释放的字节数(root: Path) -> None:
    make(root / "jobs" / "results" / "fc-0123456789ab.json", 8, "12345")
    make(root / "jobs" / "logs" / "fc-0123456789ab.log", 8, "123")

    assert run(root).freed_bytes == 8


# ---------------------------------------------------------------- 不该删的


def test_未到期的文件保留(root: Path) -> None:
    result = make(root / "jobs" / "results" / "fc-0123456789ab.json", 6.9)
    log = make(root / "jobs" / "logs" / "fc-0123456789ab.log", 6.9)
    backup = make(root / "models" / "Part.20261204-103050.FCBak", 2.9)

    summary = run(root)

    assert result.exists() and log.exists() and backup.exists()
    assert sum(summary.removed.values()) == 0


def test_模型_导出和预览不删_无论多旧(root: Path) -> None:
    keep = [
        make(root / "models" / "Part_7e349f3b.FCStd", 400),
        make(root / "models" / "previews" / "Part_7e349f3b_iso.png", 400),
        make(root / "models" / "Part_7e349f3b.step", 400),
    ]
    (root / "models" / "exports").mkdir()
    keep.append(make(root / "models" / "exports" / "Part_7e349f3b.glb", 400))

    run(root)

    assert all(path.exists() for path in keep)


def test_排队和执行中的步骤不删_无论多旧(root: Path) -> None:
    queued = make(root / "jobs" / "queue" / "fc-0123456789ab.json", 400)
    running = make(root / "jobs" / "running" / "fc-0123456789ab.json", 400)

    run(root)

    assert queued.exists() and running.exists()


@pytest.mark.parametrize(
    "name",
    [
        "notes.txt",
        "fc-0123456789ab.json.bak",
        "fc-0123456789a.json",
        "fc-0123456789abc.json",
        "fc-0123456789AB.json",
        ".fc-0123456789ab.json.tmp",
        "fc-0123456789ab.log",
    ],
)
def test_文件名不符合模式的结果目录条目不删(root: Path, name: str) -> None:
    path = make(root / "jobs" / "results" / name, 400)

    run(root)

    assert path.exists()


@pytest.mark.parametrize(
    "name",
    [
        "Part.FCBak",
        "Part.FCStd",
        "Part.2026120-103050.FCBak",
        "Part.20261204-10305.FCBak",
        "Part.20261204-103050.FCBak.keep",
    ],
)
def test_文件名不符合备份模式的模型目录条目不删(root: Path, name: str) -> None:
    path = make(root / "models" / name, 400)

    run(root)

    assert path.exists()


def test_符号链接不跟随也不删(root: Path, tmp_path: Path) -> None:
    outside = make(tmp_path / "outside.json", 400)
    link = root / "jobs" / "results" / "fc-0123456789ab.json"
    link.symlink_to(outside)

    run(root)

    assert link.is_symlink() and outside.exists()


def test_同名目录不删(root: Path) -> None:
    directory = root / "jobs" / "results" / "fc-0123456789ab.json"
    directory.mkdir()
    stamp = NOW - 400 * DAY
    os.utime(directory, (stamp, stamp))

    summary = run(root)

    assert directory.is_dir()
    assert summary.errors == 0


# ---------------------------------------------------------------- 边界和参数


def test_各类别的保留天数相互独立(root: Path) -> None:
    result = make(root / "jobs" / "results" / "fc-0123456789ab.json", 5)
    log = make(root / "jobs" / "logs" / "fc-0123456789ab.log", 5)
    backup = make(root / "models" / "Part.20261204-103050.FCBak", 5)

    run(root, results_days=10, logs_days=2, backup_days=10)

    assert result.exists() and not log.exists() and backup.exists()


def test_缺少子目录时不报错(tmp_path: Path) -> None:
    data = tmp_path / "freecad"
    (data / "jobs" / "results").mkdir(parents=True)

    summary = run(data)

    assert sum(summary.removed.values()) == 0 and summary.errors == 0


def test_dry_run_只统计不删除(root: Path) -> None:
    old = make(root / "jobs" / "results" / "fc-0123456789ab.json", 8, "12345")

    summary = run(root, dry_run=True)

    assert old.exists()
    assert summary.removed["results"] == 1 and summary.freed_bytes == 5


def test_删除失败时计入错误并继续处理其他文件(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = make(root / "jobs" / "results" / "fc-aaaaaaaaaaaa.json", 8)
    second = make(root / "jobs" / "results" / "fc-bbbbbbbbbbbb.json", 8)
    real_unlink = os.unlink

    def flaky(path, *args, **kwargs):
        if str(path).endswith("fc-aaaaaaaaaaaa.json"):
            raise PermissionError("denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(cleanup_module.os, "unlink", flaky)

    summary = run(root)

    assert first.exists() and not second.exists()
    assert summary.errors == 1 and summary.removed["results"] == 1


# ---------------------------------------------------------------- 命令行


def cli(*args: str, root: Path | None = None) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if root is not None:
        env["AICAD_DATA_DIR"] = str(root)
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env, check=False)


def test_命令行按环境变量找数据目录并删除(root: Path) -> None:
    old = root / "jobs" / "results" / "fc-0123456789ab.json"
    old.write_text("x")
    stamp = 1.0
    os.utime(old, (stamp, stamp))

    out = cli(root=root)

    assert out.returncode == 0, out.stderr
    assert not old.exists()
    assert "已删除 results=1" in out.stdout


def test_命令行_dry_run_不删除(root: Path) -> None:
    old = root / "jobs" / "results" / "fc-0123456789ab.json"
    old.write_text("x")
    os.utime(old, (1.0, 1.0))

    out = cli("--dry-run", root=root)

    assert out.returncode == 0 and old.exists()
    assert "将删除 results=1" in out.stdout


def test_数据目录不对时拒绝执行(tmp_path: Path) -> None:
    stray = tmp_path / "something"
    stray.mkdir()
    (stray / "keep.txt").write_text("x")

    out = cli("--data-dir", str(stray))

    assert out.returncode == 2
    assert (stray / "keep.txt").exists()
    assert "不是 FreeCAD 数据目录" in out.stderr


@pytest.mark.parametrize("value", ["0", "0.5", "-3", "abc"])
def test_保留天数小于一天或不是数字时拒绝(root: Path, value: str) -> None:
    old = root / "jobs" / "results" / "fc-0123456789ab.json"
    old.write_text("x")
    os.utime(old, (1.0, 1.0))

    out = cli("--results-days", value, root=root)

    assert out.returncode == 2
    assert old.exists()


def test_有删除失败时退出码为_1(root: Path) -> None:
    results = root / "jobs" / "results"
    old = results / "fc-0123456789ab.json"
    old.write_text("x")
    os.utime(old, (1.0, 1.0))
    results.chmod(0o555)
    try:
        if os.access(results, os.W_OK):
            pytest.skip("当前用户无视目录权限（root），无法构造删除失败")
        out = cli(root=root)
    finally:
        results.chmod(0o755)

    assert out.returncode == 1
    assert old.exists()
    assert "失败 1" in out.stdout
