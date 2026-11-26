"""MCP 实例登记：Node 侧据此确认读的是 MCP 正在写的目录。不需要 FreeCAD。"""
import json
import os
import subprocess
import sys
from pathlib import Path

from freecad_mcp.identity import build_record, prune_dead, read_instances, register, unregister


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_登记记录实际目录的设备号和inode_且是字符串(tmp_path):
    path = register(tmp_path)
    record = json.loads(path.read_text(encoding="utf-8"))
    st = tmp_path.stat()
    assert path == tmp_path / "instances" / f"{os.getpid()}.json"
    assert record["pid"] == os.getpid() and record["schema"] == 1
    assert record["data_dir"] == str(tmp_path.resolve())
    # 64 位 inode 转成 JSON 数字会在 JavaScript 里丢精度，所以必须是字符串
    assert record["dev"] == str(st.st_dev) and record["ino"] == str(st.st_ino)
    assert isinstance(record["dev"], str) and isinstance(record["ino"], str)


def test_符号链接和真实路径指向同一个目录_inode相同(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    a, b = build_record(real), build_record(link)
    assert (a["dev"], a["ino"]) == (b["dev"], b["ino"])
    assert a["data_dir"] == b["data_dir"] == str(real.resolve())


def test_不同目录的inode不同(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert build_record(tmp_path / "a")["ino"] != build_record(tmp_path / "b")["ino"]


def test_注销只删自己的记录_不动别的进程(tmp_path):
    other = tmp_path / "instances" / "999999.json"
    register(tmp_path)
    other.write_text("{}", encoding="utf-8")
    unregister(tmp_path)
    assert not (tmp_path / "instances" / f"{os.getpid()}.json").exists()
    assert other.exists()
    unregister(tmp_path)  # 重复注销不报错


def test_启动时清理已退出进程的残留_存活的和无关文件保留(tmp_path):
    dead = _dead_pid()
    folder = tmp_path / "instances"
    folder.mkdir()
    (folder / f"{dead}.json").write_text("{}", encoding="utf-8")
    (folder / "notes.txt").write_text("x", encoding="utf-8")
    assert prune_dead(tmp_path) == [dead]
    register(tmp_path)
    names = sorted(p.name for p in folder.iterdir())
    assert names == sorted(["notes.txt", f"{os.getpid()}.json"])


def test_多个进程登记同一目录_互不覆盖(tmp_path):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        register(tmp_path)
        register(tmp_path, pid=proc.pid)
        assert sorted(r["pid"] for r in read_instances(tmp_path)) == sorted([os.getpid(), proc.pid])
        unregister(tmp_path, pid=proc.pid)
        assert [r["pid"] for r in read_instances(tmp_path)] == [os.getpid()]
    finally:
        proc.kill()
        proc.wait()


def test_目录不存在时登记会创建(tmp_path):
    target = tmp_path / "fresh" / "fc"
    register(target)
    assert read_instances(target)[0]["data_dir"] == str(target.resolve())


def test_读取时跳过损坏的登记(tmp_path):
    register(tmp_path)
    (tmp_path / "instances" / "123.json").write_text("{ 坏的", encoding="utf-8")
    assert [r["pid"] for r in read_instances(tmp_path)] == [os.getpid()]
