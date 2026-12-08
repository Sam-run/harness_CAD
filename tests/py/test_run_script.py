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
    assert got["state"] == "FAILED"
    assert "超过 5 秒" in got["error"]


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
