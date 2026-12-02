"""scripts/check_env.py：每个检查项都要能在对应故障下报出失败，而不是只在正常环境下通过。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_env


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


# --- MCP 启动

def test_mcp_真实握手_工具与契约一致():
    tools = check_env.list_mcp_tools(python=Path(sys.executable))
    assert tools == check_env._expected_tools()


def test_mcp_启动失败时带出_stderr(tmp_path):
    server = tmp_path / "server.py"
    server.write_text("import sys\nprint('缺少依赖 xyz', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")
    with pytest.raises(RuntimeError) as err:
        check_env.list_mcp_tools(python=Path(sys.executable), server=server, timeout_s=10)
    assert "缺少依赖 xyz" in str(err.value)


def test_mcp_握手超时(tmp_path):
    server = tmp_path / "server.py"
    server.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    with pytest.raises(RuntimeError) as err:
        check_env.list_mcp_tools(python=Path(sys.executable), server=server, timeout_s=1)
    assert "没有收到响应" in str(err.value)


def test_mcp_自检不碰真实数据目录(tmp_path, monkeypatch):
    monkeypatch.setenv("AICAD_DATA_DIR", str(tmp_path))
    check_env.list_mcp_tools(python=Path(sys.executable))
    assert list(tmp_path.iterdir()) == [], "自检用的是临时目录，AICAD_DATA_DIR 指向的目录不应被写入"


# --- preset 路径

PATCH_SAMPLE = """\
- insert:
    - id: preset-ai-cad
      config:
        plugins:
          - id: other
            name: x
          - id: mcp-freecad
            name: '@deepseek-ai/dsh-mcp-client'
            config:
              # command: /注释里的路径不应被读到
              command: {py}
              args:
                - {server}
              cwd: {cwd}
          - id: tool-skill
            name: y
            config:
              cwd: /不属于-mcp-的目录
"""


def test_解析_patch_只取_mcp_freecad_条目并跳过注释(tmp_path):
    text = PATCH_SAMPLE.format(py="/a/python", server="/a/server.py", cwd="/a")
    assert check_env.parse_patch_paths(text) == {"command": "/a/python", "args": "/a/server.py", "cwd": "/a"}


def test_解析_patch_真实文件三项齐全():
    assert set(check_env.parse_patch_paths((ROOT / "cordis.patch.yml").read_text(encoding="utf-8"))) == {"command", "args", "cwd"}


def test_patch_路径不存在_失败(tmp_path):
    patch = tmp_path / "cordis.patch.yml"
    patch.write_text(PATCH_SAMPLE.format(py="/不存在/python", server="/不存在/server.py", cwd="/不存在"), encoding="utf-8")
    results = check_env.check_patch_paths(patch)
    assert levels(results) == [check_env.FAIL] * 3


def test_patch_缺少_mcp_条目_失败(tmp_path):
    patch = tmp_path / "cordis.patch.yml"
    patch.write_text("- insert: []\n", encoding="utf-8")
    assert levels(check_env.check_patch_paths(patch)) == [check_env.FAIL]


def test_patch_指向别处的有效路径_只提示不失败(tmp_path):
    (tmp_path / "bin").mkdir()
    py = tmp_path / "bin" / "python"
    py.write_text("")
    server = tmp_path / "server.py"
    server.write_text("")
    patch = tmp_path / "cordis.patch.yml"
    patch.write_text(PATCH_SAMPLE.format(py=py, server=server, cwd=tmp_path), encoding="utf-8")
    assert set(levels(check_env.check_patch_paths(patch))) == {check_env.INFO}


# --- MCP 运行状态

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
    assert levels(check_env.check_mcp_running(tmp_path, require=True)) == [check_env.OK]


def test_运行状态_只有已退出进程的登记_视为没运行(tmp_path):
    _register(tmp_path, _dead_pid())
    assert check_env.running_instances(tmp_path) == []
    assert levels(check_env.check_mcp_running(tmp_path, require=True)) == [check_env.FAIL]


def test_运行状态_没启动时默认只提示_要求运行时才失败(tmp_path):
    assert levels(check_env.check_mcp_running(tmp_path, require=False)) == [check_env.INFO]
    assert levels(check_env.check_mcp_running(tmp_path, require=True)) == [check_env.FAIL]


def test_运行状态_跳过损坏的登记文件(tmp_path):
    (tmp_path / "instances").mkdir()
    (tmp_path / "instances" / "1.json").write_text("{坏", encoding="utf-8")
    _register(tmp_path, os.getpid())
    assert [r["pid"] for r in check_env.running_instances(tmp_path)] == [os.getpid()]


# --- 命令行

def test_命令行_未知参数退出码2():
    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_env.py"), "--bad"], capture_output=True, text=True, check=False)
    assert proc.returncode == 2


def test_命令行_失败项使退出码为1(tmp_path):
    env = {**os.environ, "AICAD_FREECADCMD": str(tmp_path / "nope"), "AICAD_DATA_DIR": str(tmp_path / "data")}
    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_env.py")], capture_output=True, text=True, env=env, check=False)
    assert proc.returncode == 1
    assert "[失败] FreeCAD" in proc.stdout
