import os
import time
from pathlib import Path

import pytest

from freecad_mcp.executor import Executor, DEFAULT_FREECADCMD
from freecad_mcp.jobs import JobStore

FREECAD = os.environ.get("AICAD_FREECADCMD") or DEFAULT_FREECADCMD
needs_freecad = pytest.mark.skipif(not Path(FREECAD).exists(), reason="本机没有安装 FreeCAD")


class Harness:
    """测试用：提交任务、同步执行、取结果。不启动后台线程，行为确定。"""

    def __init__(self, tmp_path: Path):
        self.store = JobStore(tmp_path / "store")
        self.executor = Executor(self.store, tmp_path / "work", timeout_s=240)
        self.workdir = tmp_path / "work"

    def run(self, tool: str, **arguments):
        job = self.store.submit(tool, arguments)
        claimed = self.store.claim()
        assert claimed["job_id"] == job["job_id"]
        self.executor.run_job(claimed)
        return self.store.get(job["job_id"])

    def ok(self, tool: str, **arguments):
        got = self.run(tool, **arguments)
        assert got["state"] == "COMPLETED", f"{tool} 失败：{got['error']}\n{self.store.read_log(got['job_id'])}"
        return got["result"]


@pytest.fixture
def fc(tmp_path):
    return Harness(tmp_path)
