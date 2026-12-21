"""scripts/check_env.py：每个检查项都要能在对应故障下报出失败，而不是只在正常环境下通过。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_env  # noqa: E402


def levels(results):
    return [level for level, _, _ in results]


def _script(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


# --- FreeCAD

def test_freecad_不存在(tmp_path):
    results = check_env.check_freecad(str(tmp_path / "nope"))
    assert levels(results) == [check_env.FAIL]
    assert "brew install --cask freecad" in results[0][2]


def test_freecad_没有执行权限(tmp_path):
    f = tmp_path / "freecadcmd"
    f.write_text("#!/bin/sh\n")
    f.chmod(0o644)
    assert levels(check_env.check_freecad(str(f))) == [check_env.FAIL]


def test_freecad_版本命令失败(tmp_path):
    f = _script(tmp_path / "freecadcmd", "#!/bin/sh\necho 坏了 >&2\nexit 3\n")
    results = check_env.check_freecad(str(f))
    assert levels(results) == [check_env.FAIL]
    assert "退出码 3" in results[0][2] and "坏了" in results[0][2]


def test_freecad_能运行(tmp_path):
    f = _script(tmp_path / "freecadcmd", "#!/bin/sh\necho 'FreeCAD 9.9.9'\n")
    results = check_env.check_freecad(str(f))
    assert levels(results) == [check_env.OK]
    assert "FreeCAD 9.9.9" in results[0][2]


# --- 执行器启动

def test_worker_真实启动_能就绪(tmp_path):
    fake = _script(tmp_path / "freecadcmd", "#!/bin/sh\necho 'FreeCAD 9.9.9'\n")
    os.environ["AICAD_FREECADCMD"] = str(fake)
    try:
        results = check_env.check_worker_startup(python=Path(sys.executable))
    finally:
        del os.environ["AICAD_FREECADCMD"]
    # runner.py 存在时 executor.available() 为真；这里只关心 worker 能起来并打印就绪行
    assert levels(results) == [check_env.OK], results


def test_worker_启动失败时带出输出(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text("import sys\nprint('缺少依赖 xyz', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")
    results = check_env.check_worker_startup(python=Path(sys.executable), worker=worker, timeout_s=10)
    assert levels(results) == [check_env.FAIL]
    assert "缺少依赖 xyz" in results[0][2] and "退出（代码 1）" in results[0][2]


def test_worker_一直不就绪_超时(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    results = check_env.check_worker_startup(python=Path(sys.executable), worker=worker, timeout_s=1)
    assert levels(results) == [check_env.FAIL]
    assert "没有就绪" in results[0][2]


def test_worker_找不到脚本或_python(tmp_path):
    assert levels(check_env.check_worker_startup(python=Path(sys.executable), worker=tmp_path / "nope.py")) == [check_env.FAIL]
    assert levels(check_env.check_worker_startup(python=tmp_path / "no-python")) == [check_env.FAIL]


def test_worker_自检不碰真实数据目录(tmp_path, monkeypatch):
    monkeypatch.setenv("AICAD_DATA_DIR", str(tmp_path))
    worker = tmp_path / "worker.py"
    worker.write_text("print('executor ready: fake', flush=True)\n", encoding="utf-8")
    assert levels(check_env.check_worker_startup(python=Path(sys.executable), worker=worker)) == [check_env.OK]
    assert [p.name for p in tmp_path.iterdir()] == ["worker.py"], "自检用的是临时目录，AICAD_DATA_DIR 指向的目录不应被写入"


def test_python_选择顺序_环境变量优先(monkeypatch):
    monkeypatch.setenv("AICAD_PYTHON", "/opt/py/bin/python")
    assert str(check_env.resolve_python()) == "/opt/py/bin/python"
    monkeypatch.delenv("AICAD_PYTHON")
    assert str(check_env.resolve_python()) in (str(check_env.VENV_PYTHON), "python3")


# --- 执行器运行状态

def _register(data_dir: Path, pid: int):
    folder = data_dir / "instances"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{pid}.json").write_text(json.dumps({"schema": 1, "pid": pid, "data_dir": str(data_dir)}), encoding="utf-8")


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_运行状态_有存活登记(tmp_path):
    _register(tmp_path, os.getpid())
    assert levels(check_env.check_worker_running(tmp_path, require=True)) == [check_env.OK]


def test_运行状态_只有已退出进程的登记_视为没运行(tmp_path):
    _register(tmp_path, _dead_pid())
    assert check_env.running_instances(tmp_path) == []
    assert levels(check_env.check_worker_running(tmp_path, require=True)) == [check_env.FAIL]


def test_运行状态_没启动时默认只提示_要求运行时才失败(tmp_path):
    assert levels(check_env.check_worker_running(tmp_path, require=False)) == [check_env.INFO]
    assert levels(check_env.check_worker_running(tmp_path, require=True)) == [check_env.FAIL]


def test_运行状态_跳过损坏的登记文件(tmp_path):
    (tmp_path / "instances").mkdir()
    (tmp_path / "instances" / "1.json").write_text("{坏", encoding="utf-8")
    _register(tmp_path, os.getpid())
    assert [r["pid"] for r in check_env.running_instances(tmp_path)] == [os.getpid()]


# --- 命令行

def test_命令行_未知参数退出码2():
    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_env.py"), "--bad"], capture_output=True, text=True)
    assert proc.returncode == 2


def test_命令行_失败项使退出码为1(tmp_path):
    env = {**os.environ, "AICAD_FREECADCMD": str(tmp_path / "nope"), "AICAD_DATA_DIR": str(tmp_path / "data")}
    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_env.py")], capture_output=True, text=True, env=env)
    assert proc.returncode == 1
    assert "[失败] FreeCAD" in proc.stdout
