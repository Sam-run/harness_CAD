"""执行器启动 freecadcmd 时传入的环境变量。不需要安装 FreeCAD。"""
import subprocess

from freecad_mcp.executor import Executor
from freecad_mcp.jobs import JobStore


def test_子进程带UTF8_locale_且不继承密钥(tmp_path, monkeypatch):
    fake_cmd = tmp_path / "freecadcmd"
    fake_cmd.write_text("#!/bin/sh\n")
    monkeypatch.setenv("E2B_API_KEY", "should-not-leak")
    captured = {}

    def fake_run(args, **kwargs):
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(args, 0, stdout=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    store = JobStore(tmp_path / "store")
    executor = Executor(store, tmp_path / "work", freecadcmd=str(fake_cmd), timeout_s=5)
    store.submit("cad_create_document", {"document": "中文"})
    executor.run_job(store.claim())

    env = captured["env"]
    assert env["LANG"] == "C.UTF-8" and env["LC_ALL"] == "C.UTF-8"
    assert "E2B_API_KEY" not in env
