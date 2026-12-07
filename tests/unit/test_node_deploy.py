"""deploy/freecad-node/node-deploy.sh 的测试：用真实的 tar 和 rsync 在临时目录里跑。

脚本里写死了 /opt/freecad-node 和 systemctl，测试把它们换成临时目录和假 systemctl：
读脚本、替换 ROOT 那一行，再用 sh 执行。路径校验和重启判断的代码不改。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "freecad-node" / "node-deploy.sh"
SYNC_DIRS = ("mcp/freecad-mcp/freecad_mcp", "runtime/freecad", "deploy/freecad-node")

pytestmark = pytest.mark.skipif(shutil.which("rsync") is None or shutil.which("tar") is None, reason="需要 rsync 和 tar")


class Node:
    """临时目录里的假节点：ROOT 是节点代码目录，systemctl 和 journalctl 只记录调用。"""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "opt" / "freecad-node"
        self.bin = tmp_path / "bin"
        self.calls = tmp_path / "calls.log"
        self.bin.mkdir()
        for dir_ in SYNC_DIRS:
            (self.root / dir_).mkdir(parents=True)
        (self.root / "data" / "freecad" / "jobs" / "queue").mkdir(parents=True)
        (self.root / "data" / "freecad" / "jobs" / "running").mkdir(parents=True)
        (self.root / "data" / "keep.txt").write_text("运行数据")
        # 假 systemctl：记录调用，restart 成功，is-active 成功
        (self.bin / "systemctl").write_text(f'#!/bin/sh\necho "systemctl $*" >> "{self.calls}"\nexit 0\n')
        # 假 journalctl：直接给出就绪行，脚本据此判断启动成功
        (self.bin / "journalctl").write_text('#!/bin/sh\necho "executor ready: data=x"\n')
        for name in ("systemctl", "journalctl"):
            (self.bin / name).chmod(0o755)
        # 把脚本里写死的节点根目录换成临时目录
        text = SCRIPT.read_text(encoding="utf-8").replace("ROOT=/opt/freecad-node", f"ROOT={self.root}")
        self.script = tmp_path / "node-deploy.sh"
        self.script.write_text(text, encoding="utf-8")

    def put(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def package(self, files: dict[str, str], name: str = "freecad-node-test") -> Path:
        """按 files 生成代码包，放在 /tmp 下（脚本只接受 /tmp/freecad-node-*.tar.gz）。"""
        src = self.tmp / "src"
        shutil.rmtree(src, ignore_errors=True)
        for dir_ in SYNC_DIRS:
            (src / dir_).mkdir(parents=True)
        for rel, text in files.items():
            path = src / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        pkg = Path("/tmp") / f"{name}-{os.getpid()}-{self.tmp.name}.tar.gz"
        with tarfile.open(pkg, "w:gz") as tar:
            tar.add(src / "mcp", arcname="mcp")
            tar.add(src / "runtime", arcname="runtime")
            tar.add(src / "deploy", arcname="deploy")
        return pkg

    def run(self, pkg: Path | str) -> subprocess.CompletedProcess:
        env = {"PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "LC_ALL": "C.UTF-8"}
        return subprocess.run(["sh", str(self.script), str(pkg)], capture_output=True, text=True, env=env, check=False)

    def restarts(self) -> int:
        return self.calls.read_text().count("systemctl restart") if self.calls.exists() else 0


@pytest.fixture()
def node(tmp_path: Path):
    n = Node(tmp_path)
    yield n
    for pkg in Path("/tmp").glob(f"freecad-node-test-{os.getpid()}-{tmp_path.name}*.tar.gz"):
        pkg.unlink(missing_ok=True)


BASE = {
    "runtime/freecad/geometry/ops.py": "旧版 ops",
    "mcp/freecad-mcp/freecad_mcp/executor.py": "executor",
    "deploy/freecad-node/worker.py": "worker",
    "deploy/freecad-node/guard.py": "guard",
}


def seed(node: Node) -> None:
    for rel, text in BASE.items():
        node.put(rel, text)


# ---------------------------------------------------------------- 只改 runtime：同步但不重启


def test_只改_runtime_同步文件_不重启服务(node):
    seed(node)
    pkg = node.package({**BASE, "runtime/freecad/geometry/ops.py": "新版 ops"})
    got = node.run(pkg)
    assert got.returncode == 0, got.stderr
    assert (node.root / "runtime/freecad/geometry/ops.py").read_text(encoding="utf-8") == "新版 ops"
    assert node.restarts() == 0
    assert not pkg.exists()  # 部署后删除代码包
    assert (node.root / "data" / "keep.txt").read_text(encoding="utf-8") == "运行数据"
    assert len(list((node.root / "backup").glob("code-*.tar.gz"))) == 1


def test_runtime_改动时_队列不空也能部署(node):
    """只换 runtime 不重启，不会中断正在执行的任务，所以不看队列。"""
    seed(node)
    (node.root / "data/freecad/jobs/running/fc-0123456789ab.json").write_text("{}")
    got = node.run(node.package({**BASE, "runtime/freecad/geometry/ops.py": "新版 ops"}))
    assert got.returncode == 0, got.stderr
    assert (node.root / "runtime/freecad/geometry/ops.py").read_text(encoding="utf-8") == "新版 ops"


# ---------------------------------------------------------------- 改 mcp 或 worker：要重启


def test_改_mcp_空闲时重启服务(node):
    seed(node)
    got = node.run(node.package({**BASE, "mcp/freecad-mcp/freecad_mcp/executor.py": "新版 executor"}))
    assert got.returncode == 0, got.stderr
    assert node.restarts() == 1
    assert (node.root / "mcp/freecad-mcp/freecad_mcp/executor.py").read_text(encoding="utf-8") == "新版 executor"


def test_改_worker_空闲时重启服务(node):
    seed(node)
    got = node.run(node.package({**BASE, "deploy/freecad-node/worker.py": "新版 worker"}))
    assert got.returncode == 0, got.stderr
    assert node.restarts() == 1


def test_只改_guard_不重启(node):
    """guard 每次 SSH 连接都新起进程，不用重启服务。"""
    seed(node)
    got = node.run(node.package({**BASE, "deploy/freecad-node/guard.py": "新版 guard"}))
    assert got.returncode == 0, got.stderr
    assert node.restarts() == 0
    assert (node.root / "deploy/freecad-node/guard.py").read_text(encoding="utf-8") == "新版 guard"


def test_要重启但有任务在排队_不改任何文件_退出码3(node):
    seed(node)
    (node.root / "data/freecad/jobs/queue/fc-0123456789ab.json").write_text("{}")
    got = node.run(node.package({**BASE, "mcp/freecad-mcp/freecad_mcp/executor.py": "新版 executor"}))
    assert got.returncode == 3
    assert "排队或执行" in got.stderr
    assert (node.root / "mcp/freecad-mcp/freecad_mcp/executor.py").read_text(encoding="utf-8") == "executor"
    assert node.restarts() == 0
    assert not (node.root / "backup").exists()


def test_要重启但有任务在执行_拒绝(node):
    seed(node)
    (node.root / "data/freecad/jobs/running/fc-0123456789ab.json").write_text("{}")
    got = node.run(node.package({**BASE, "deploy/freecad-node/worker.py": "新版 worker"}))
    assert got.returncode == 3


# ---------------------------------------------------------------- 没有变化 / 单元文件


def test_代码一致时不备份不重启(node):
    seed(node)
    got = node.run(node.package(BASE))
    assert got.returncode == 0
    assert "无需部署" in got.stdout
    assert not (node.root / "backup").exists()
    assert node.restarts() == 0


def test_service_文件变化只提示_不自动安装(node):
    seed(node)
    got = node.run(node.package({**BASE, "deploy/freecad-node/freecad-node.service": "[Unit]"}))
    assert got.returncode == 0, got.stderr
    assert "没有自动安装" in got.stderr
    assert node.restarts() == 0


def test_同步会删除代码包里已经没有的文件_但不碰_data(node):
    seed(node)
    node.put("runtime/freecad/geometry/old.py", "已删除的模块")
    got = node.run(node.package(BASE))
    assert got.returncode == 0, got.stderr
    assert not (node.root / "runtime/freecad/geometry/old.py").exists()
    assert (node.root / "data" / "keep.txt").exists()


# ---------------------------------------------------------------- 代码包校验：拒绝越界内容


def _write_tar(node: Node, name: str, build) -> Path:
    pkg = Path("/tmp") / f"freecad-node-test-{os.getpid()}-{node.tmp.name}-{name}.tar.gz"
    with tarfile.open(pkg, "w:gz") as tar:
        build(tar)
    return pkg


def _add_text(tar: tarfile.TarFile, arcname: str, text: str = "x") -> None:
    data = text.encode()
    info = tarfile.TarInfo(arcname)
    info.size = len(data)
    import io

    tar.addfile(info, io.BytesIO(data))


def test_拒绝三个目录以外的路径(node):
    seed(node)
    pkg = _write_tar(node, "outside", lambda t: _add_text(t, "etc/passwd"))
    got = node.run(pkg)
    assert got.returncode == 2
    assert "三个目录以外" in got.stderr


def test_拒绝上级目录和绝对路径(node):
    seed(node)
    for index, arcname in enumerate(("runtime/freecad/../../../evil", "/tmp/evil")):
        got = node.run(_write_tar(node, f"dots{index}", lambda t, a=arcname: _add_text(t, a)))
        assert got.returncode == 2, arcname
        assert "不合法的路径" in got.stderr


def test_拒绝符号链接(node):
    seed(node)

    def build(tar: tarfile.TarFile) -> None:
        info = tarfile.TarInfo("runtime/freecad/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc"
        tar.addfile(info)

    got = node.run(_write_tar(node, "symlink", build))
    assert got.returncode == 2
    assert "符号链接" in got.stderr


def test_拒绝同名前缀的目录(node):
    """runtime/freecad-evil 不是 runtime/freecad 的子路径。"""
    seed(node)
    got = node.run(_write_tar(node, "prefix", lambda t: _add_text(t, "runtime/freecad-evil/x.py")))
    assert got.returncode == 2


def test_拒绝缺目录的代码包(node):
    seed(node)
    got = node.run(_write_tar(node, "missing", lambda t: _add_text(t, "runtime/freecad/geometry/ops.py")))
    assert got.returncode == 2
    assert "缺少目录" in got.stderr
    assert (node.root / "runtime/freecad/geometry/ops.py").read_text(encoding="utf-8") == "旧版 ops"


def test_拒绝不在_tmp_或名字不对的代码包(node):
    seed(node)
    for bad in ("/etc/passwd", "/tmp/other.tar.gz", "/tmp/freecad-node-x/../etc.tar.gz", "/var/tmp/freecad-node-x.tar.gz"):
        assert node.run(bad).returncode == 2, bad


def test_拒绝符号链接形式的代码包(node, tmp_path):
    seed(node)
    real = node.package(BASE)
    link = Path("/tmp") / f"freecad-node-test-{os.getpid()}-{tmp_path.name}-link.tar.gz"
    link.symlink_to(real)
    try:
        got = node.run(link)
        assert got.returncode == 2
        assert "符号链接" in got.stderr
    finally:
        link.unlink(missing_ok=True)


# ---------------------------------------------------------------- 回滚


def test_重启失败时回滚到部署前的代码(node):
    seed(node)
    (node.bin / "journalctl").write_text("#!/bin/sh\nexit 0\n")  # 没有就绪行
    (node.bin / "systemctl").write_text(
        f'#!/bin/sh\necho "systemctl $*" >> "{node.calls}"\ncase "$1" in is-active) exit 1;; esac\nexit 0\n'
    )
    got = node.run(node.package({**BASE, "mcp/freecad-mcp/freecad_mcp/executor.py": "新版 executor"}))
    assert got.returncode == 1
    assert "回滚" in got.stderr
    assert (node.root / "mcp/freecad-mcp/freecad_mcp/executor.py").read_text(encoding="utf-8") == "executor"
    assert node.restarts() == 2  # 部署时一次，回滚后一次
    assert (node.root / "data" / "keep.txt").exists()
