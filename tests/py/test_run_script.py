"""cad_run_script：在本机 freecadcmd 下执行模型代码。需要 FreeCAD。"""

import json
import zipfile
from pathlib import Path

import pytest
from conftest import needs_freecad

FIXTURES = sorted((Path(__file__).parents[1] / "fixtures" / "codegen").glob("*.py"))
pytestmark = needs_freecad


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_已验证的代码跑通并导出四种格式(fc, path):
    result = fc.ok("cad_run_script", code=path.read_text(encoding="utf-8"), document="v1", views=["front", "iso"])
    assert result["ok"], result["error"]
    assert result["parts"]
    assert all(r["ok"] for r in result["exports"].values()), result["exports"]
    out = fc.workdir / "v1"
    for name in ("model.FCStd", "model.step", "model.stl", "model.glb", "preview_front.png", "preview_iso.png", "result.json"):
        assert (out / name).stat().st_size > 0, name
    assert zipfile.is_zipfile(out / "model.FCStd")
    assert json.loads((out / "result.json").read_text(encoding="utf-8"))["ok"] is True
    # 没有给原图剪影时，重合度跳过且不进入对外字段
    assert "iou" not in result.get("silhouette", {})


@pytest.mark.parametrize("code", ["import os\npart('A', box(1,1,1))", "open('/etc/passwd')", "x = ().__class__"])
def test_恶意代码被拒绝且不产生文件(fc, code):
    result = fc.ok("cad_run_script", code=code, document="bad")
    assert result["ok"] is False
    assert result["error"]["type"] == "ScriptRejected"
    assert not (fc.workdir / "bad" / "model.step").exists()


def test_模型代码报错是结构化结果而不是任务失败(fc):
    result = fc.ok("cad_run_script", code="a = 1\nb = box(1, 1, 1)\nraise ValueError('boom')\n", document="err")
    assert result["ok"] is False
    assert result["error"]["type"] == "ValueError"
    assert result["error"]["where"]["line"] == 3


def test_没有登记零件时报错(fc):
    result = fc.ok("cad_run_script", code="b = box(1, 1, 1)\n", document="empty")
    assert result["ok"] is False
    assert "part(" in result["error"]["message"]


def test_文档目录名不合法时任务失败(fc):
    got = fc.run("cad_run_script", code="part('A', box(1,1,1))", document="../x")
    assert got["state"] == "FAILED"
    assert "不合法" in got["error"]


def test_一个零件由多块组成(fc):
    code = "part('Pair', fuse(box(2,2,2,center=(0,0,0)), box(2,2,2,center=(10,0,0))))\n"
    result = fc.ok("cad_run_script", code=code, document="multi")
    assert result["ok"], result["error"]
    assert result["parts"]["Pair"]["solids"] == 2


def test_死循环按脚本超时终止(tmp_path):
    from freecad_mcp.executor import Executor
    from freecad_mcp.jobs import JobStore

    store = JobStore(tmp_path / "store")
    executor = Executor(store, tmp_path / "work", timeout_s=240, script_timeout_s=5)
    assert executor.tool_timeouts["cad_run_script"] == 5
    job = store.submit("cad_run_script", {"code": "while True:\n    pass\n", "document": "loop"})
    executor.run_job(store.claim())
    got = store.get(job["job_id"])
    # 超时对模型来说和代码报错是一类事（改写后能过），所以是"完成、ok 为 False"的结构化结果，不是节点故障
    assert got["state"] == "COMPLETED" and got["result"]["ok"] is False
    assert got["result"]["error"]["type"] == "TimedOut" and "超过 5 秒" in got["result"]["error"]["message"]


def test_脚本超时不会超过总超时(tmp_path):
    from freecad_mcp.executor import Executor
    from freecad_mcp.jobs import JobStore

    executor = Executor(JobStore(tmp_path / "s"), tmp_path / "w", timeout_s=30)
    assert executor.tool_timeouts["cad_run_script"] == 30


# ---------------------------------------------------------------- 扫掠：弯得比截面急时自动缩小截面

TIGHT_RAIL = [(-43.5, -0.3, 58.0), (-43.5, -0.3, 48.0), (-43.5, -0.3, 35.0), (-43.5, -0.3, 20.0), (-42.0, -0.3, 11.0), (-39.0, -0.3, 7.0),
              (-35.0, -0.3, 7.0), (-32.0, -0.3, 11.0), (-32.0, -0.3, 20.0), (-32.0, -0.3, 35.0), (-32.0, -0.3, 50.0), (-32.0, -0.3, 61.0), (-34.0, -0.3, 67.0)]


def test_路径比截面弯得略急时自动缩小截面并写进_notices(fc):
    code = f"p = sweep({TIGHT_RAIL!r}, 9.0, 6.0)\npart('Rail', p)\n"
    result = fc.ok("cad_run_script", code=code, document="shrink")
    assert result["ok"], result["error"]
    assert result["notices"] and "自动等比缩小" in result["notices"][0] and "放缓" in result["notices"][0]


def test_路径弯得不急时没有_notices(fc):
    code = f"p = sweep({TIGHT_RAIL!r}, 7.0, 5.0)\npart('Rail', p)\n"
    result = fc.ok("cad_run_script", code=code, document="noshrink")
    assert result["ok"], result["error"]
    assert "notices" not in result


def test_弯得太急缩小不够时仍然报错并说明缩小的上限(fc):
    code = "p = sweep([(0, 0, 0), (0, 0, 10), (3, 0, 13), (6, 0, 10)], 12, 12)\npart('Bad', p)\n"
    result = fc.ok("cad_run_script", code=code, document="toosharp")
    assert result["ok"] is False
    assert "曲率半径" in result["error"]["message"] and "最多只能自动缩小" in result["error"]["message"]


def test_notices_不会带到下一次运行(fc):
    first = fc.ok("cad_run_script", code=f"p = sweep({TIGHT_RAIL!r}, 9.0, 6.0)\npart('Rail', p)\n", document="n1")
    second = fc.ok("cad_run_script", code="part('Box', box(10, 10, 10))\n", document="n2")
    assert first["notices"] and "notices" not in second


# ---------------------------------------------------------------- 受限环境不能让 FreeCAD 崩溃（实测 Part.makeCompound 会在 C 层 import PartEnums）


def test_makeCompound在受限环境里不崩溃(fc):
    """__import__ 拒绝 PartEnums 时，FreeCAD 的 C 代码不检查返回值，直接段错误，进程退出码 -11、没有任何结果。"""
    code = "a = box(1, 1, 1)\nb = box(2, 2, 2, center=(5, 0, 0))\npart('Pair', Part.makeCompound([a, b]))\n"
    result = fc.ok("cad_run_script", code=code, document="compound")
    assert result["ok"], result["error"]
    assert result["parts"]["Pair"]["solids"] == 2


def test_放行内部模块不等于放行用户自己的_import(fc):
    for code in ("import PartEnums\npart('A', box(1, 1, 1))", "import os\npart('A', box(1, 1, 1))"):
        result = fc.ok("cad_run_script", code=code, document="imp")
        assert result["ok"] is False and result["error"]["type"] == "ScriptRejected"


# ---------------------------------------------------------------- 进程崩溃、超时：当成代码失败交给模型，不当成节点故障


def test_进程崩溃变成结构化结果_模型能看到(fc, monkeypatch):
    """FreeCAD 内核段错误时没有结果文件。cad_run_script 要把它补成 ok=False 的结果，而不是 FAILED 任务。"""
    import freecad_mcp.executor as ex

    job = fc.store.submit("cad_run_script", {"code": "part('A', box(1, 1, 1))", "document": "crash"})
    claimed = fc.store.claim()

    class Dead:  # 模拟子进程被信号杀死：退出码 -11，没有写结果
        returncode = -11
        stdout = b""

    monkeypatch.setattr(ex.subprocess, "run", lambda *a, **k: Dead())
    fc.executor.run_job(claimed)
    got = fc.store.get(job["job_id"])
    assert got["state"] == "COMPLETED" and got["result"]["ok"] is False
    assert got["result"]["error"]["type"] == "ProcessCrashed" and "-11" in got["result"]["error"]["message"]
    assert "倒圆角" in got["result"]["error"]["message"]


def test_进程崩溃_其他任务仍记为失败(fc, monkeypatch):
    import freecad_mcp.executor as ex

    job = fc.store.submit("cad_validate", {"document": "F"})
    claimed = fc.store.claim()

    class Dead:
        returncode = -11
        stdout = b""

    monkeypatch.setattr(ex.subprocess, "run", lambda *a, **k: Dead())
    fc.executor.run_job(claimed)
    got = fc.store.get(job["job_id"])
    assert got["state"] == "FAILED" and "-11" in got["error"]


def test_超时变成结构化结果(fc, monkeypatch):
    import subprocess

    import freecad_mcp.executor as ex

    job = fc.store.submit("cad_run_script", {"code": "while True: pass", "document": "loop"})
    claimed = fc.store.claim()

    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="freecadcmd", timeout=1)

    monkeypatch.setattr(ex.subprocess, "run", boom)
    fc.executor.run_job(claimed)
    got = fc.store.get(job["job_id"])
    assert got["state"] == "COMPLETED" and got["result"]["error"]["type"] == "TimedOut" and "死循环" in got["result"]["error"]["message"]


# ---------------------------------------------------------------- fillet 在调用前拦截会让 FreeCAD 崩溃的输入

MANY_EDGES = """
import math
n = 200
pts = [Vector(30 * math.cos(2 * math.pi * i / n), 0, 20 * math.sin(2 * math.pi * i / n)) for i in range(n)]
pts.append(pts[0])
solid = Part.Face(Part.makePolygon(pts)).extrude(Vector(0, 8, 0))
part('Many', fillet(solid, 0.4))
"""


def test_fillet选中棱太多时在调用前报错而不是让FreeCAD崩溃(fc):
    result = fc.ok("cad_run_script", code=MANY_EDGES, document="manyedges")
    assert result["ok"] is False and result["error"]["type"] == "ValueError"
    assert "超过上限" in result["error"]["message"] and "select" in result["error"]["message"]


def test_fillet最短棱比半径的一半还短时报错(fc):
    code = "b = box(30, 0.6, 20)\npart('B', fillet(b, 1.5))\n"  # 最短的棱 0.6 mm，半径 1.5 的一半是 0.75
    result = fc.ok("cad_run_script", code=code, document="shortedge")
    assert result["ok"] is False and "最短一条棱" in result["error"]["message"]


def test_fillet正常用法不受影响(fc):
    code = "b = box(20, 10, 5)\npart('B', fillet(b, 1.0))\nc = cylinder(5, 20)\npart('C', fillet(c, 1.0))\n"
    result = fc.ok("cad_run_script", code=code, document="fine")
    assert result["ok"], result["error"]
    assert result["parts"]["B"]["valid"] and result["parts"]["C"]["valid"]


def test_fillet被包在try里吞掉异常时_notices仍告诉模型倒角没做(fc):
    code = MANY_EDGES.replace("part('Many', fillet(solid, 0.4))", "try:\n    solid = fillet(solid, 0.4)\nexcept ValueError:\n    pass\npart('Many', solid)")
    result = fc.ok("cad_run_script", code=code, document="swallowed")
    assert result["ok"], result["error"]
    assert result["notices"] and "倒圆角没有执行" in result["notices"][0] and "超过上限" in result["notices"][0]
