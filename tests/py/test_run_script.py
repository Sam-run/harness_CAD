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
    # GUI 打开时靠 GuiDocument.xml 里的相机框住模型、靠 ShapeAppearance* 还原网页上的零件颜色，缺了会整屏空白、全是灰色
    assert result["exports"]["FCStd"]["camera"] is True, result["exports"]["FCStd"]
    with zipfile.ZipFile(out / "model.FCStd") as z:
        assert z.testzip() is None
        names = z.namelist()
        gui = z.read("GuiDocument.xml").decode("utf-8")
    assert "OrthographicCamera" in gui and "height " in gui
    assert gui.count("<ViewProvider ") == len(result["parts"])
    assert names.index("GuiDocument.xml") < min(names.index(n) for n in names if n.startswith("ShapeAppearance"))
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


def test_被拒绝时报错附带执行环境说明(fc):
    """模型被拒绝后要知道环境里有什么，才不会从 Draft 猜到 FreeCADGui。说明从真正注入的名字生成。"""
    result = fc.ok("cad_run_script", code="import Draft\nimport FreeCADGui\npart('A', box(1, 1, 1))", document="rej")
    error = result["error"]
    assert error["type"] == "ScriptRejected"
    assert "import Draft" in error["message"] and "import FreeCADGui" in error["message"]
    hint = error["hint"]
    for name in ("box(", "cylinder(", "sweep(", "part(", "Vector", "Part", "FreeCAD", "math"):
        assert name in hint, name
    assert "没有 doc" in hint and "FreeCADGui" in hint


def test_语法错误的报错不带环境说明(fc):
    result = fc.ok("cad_run_script", code="x = (\n", document="syntax")
    assert result["error"]["type"] == "ScriptRejected" and "hint" not in result["error"]


def test_用了不存在的名字时也附带环境说明(fc):
    """截图里的 doc.addObject：doc 不在环境里，运行时报 NameError。"""
    result = fc.ok("cad_run_script", code="o = doc.addObject('Part::Feature', 'x')\npart('A', box(1, 1, 1))", document="noname")
    error = result["error"]
    assert error["type"] == "NameError" and error["where"]["line"] == 1
    assert "box(" in error["hint"] and "part(" in error["hint"]


def test_其他运行错误不带环境说明(fc):
    result = fc.ok("cad_run_script", code="raise ValueError('boom')\n", document="other")
    assert result["error"]["type"] == "ValueError" and "hint" not in result["error"]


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


# ---------------------------------------------------------------- 包围盒收紧的剖分精度随形状大小走


@pytest.mark.parametrize(
    "radii,center",
    [((250, 300, 90), (8050, 7700, 920)), ((310, 420, 180), (7150, 8420, 500)), ((12, 9, 6), (0, 0, 0))],
    ids=["洗手盆量级", "坐便器量级", "耳机量级"],
)
def test_大尺寸椭球的包围盒几秒内算完且误差小(fc, radii, center):
    """ellipsoid 是 B 样条曲面，包围盒要靠剖分收紧。旧的固定精度 0.01 对 300 mm 的椭球单个零件 20 到 50 秒，会把整次运行拖过超时。"""
    code = (
        f"e = ellipsoid({radii[0]}, {radii[1]}, {radii[2]}, {center})\n"
        "part('E', e)\n"
    )
    result = fc.ok("cad_run_script", code=code, document="bbox")
    assert result["ok"], result["error"]
    part = result["parts"]["E"]
    exact_min = [center[i] - radii[i] for i in range(3)]
    exact_max = [center[i] + radii[i] for i in range(3)]
    errors = [abs(part["min"][i] - exact_min[i]) for i in range(3)] + [abs(part["max"][i] - exact_max[i]) for i in range(3)]
    assert max(errors) < 0.1, errors
    assert result["elapsed_s"] < 15, result["elapsed_s"]  # 本机实测约 2 到 3 秒；留出 CI 机器慢的余量


# ---------------------------------------------------------------- 超时提示带阶段和耗时


def _timeout_job(fc, monkeypatch, progress: dict | str | None, document: str = "slowdoc"):
    """提交一个 cad_run_script，让子进程"超时"，并预先写好 progress.json（None 表示不写）。返回任务结果里的错误消息。"""
    import subprocess

    import freecad_mcp.executor as ex

    job = fc.store.submit("cad_run_script", {"code": "part('A', box(1,1,1))", "document": document})
    claimed = fc.store.claim()
    if progress is not None:
        out = fc.workdir / document
        out.mkdir(parents=True, exist_ok=True)
        (out / "progress.json").write_text(progress if isinstance(progress, str) else json.dumps(progress, ensure_ascii=False), encoding="utf-8")

    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="freecadcmd", timeout=1)

    monkeypatch.setattr(ex.subprocess, "run", boom)
    fc.executor.run_job(claimed)
    got = fc.store.get(job["job_id"])
    assert got["state"] == "COMPLETED" and got["result"]["error"]["type"] == "TimedOut"
    return got["result"]["error"]["message"]


def test_超时在零件报告阶段_提示点名零件并说明布尔运算不是原因(fc, monkeypatch):
    progress = {
        "stage": "零件报告", "stage_elapsed_s": 118.4, "total_elapsed_s": 121.0, "done": {"运行代码": 2.6},
        "parts_total": 72, "parts_done": 40, "current_part": "VanityBasin",
        "slow_parts": [{"name": "Toilet", "seconds": 50.2}, {"name": "LivingRug", "seconds": 0.1}],
    }
    message = _timeout_job(fc, monkeypatch, progress)
    assert "“零件报告”阶段" in message and "118 秒" in message
    assert "运行代码 3 秒" in message  # 之前各阶段的耗时
    assert "40/72" in message and "卡在零件 VanityBasin" in message and "Toilet 50 秒" in message
    assert "精简布尔运算帮不上忙" in message and "ellipsoid" in message
    assert "死循环" not in message  # 这个阶段不该再把模型引向死循环和布尔运算


def test_超时在运行代码阶段_仍提示死循环和布尔运算(fc, monkeypatch):
    progress = {"stage": "运行代码", "stage_elapsed_s": 119.0, "total_elapsed_s": 119.5, "done": {}, "parts_total": 0, "parts_done": 0, "current_part": "", "slow_parts": []}
    message = _timeout_job(fc, monkeypatch, progress)
    assert "“运行代码”阶段" in message and "死循环" in message and "布尔运算" in message


def test_超时在导出阶段_提示零件太多或网格太细(fc, monkeypatch):
    progress = {"stage": "导出四种格式", "stage_elapsed_s": 80.0, "total_elapsed_s": 100.0, "done": {"运行代码": 3.0, "零件报告": 15.0, "连通性检查": 2.0}, "parts_total": 5, "parts_done": 5, "current_part": "", "slow_parts": []}
    message = _timeout_job(fc, monkeypatch, progress)
    assert "“导出四种格式”阶段" in message and "零件报告 15 秒" in message and "减少零件数量" in message


@pytest.mark.parametrize("bad", [None, "不是 json{{", '{"stage": "零件报告"}', '{"stage": "x", "stage_elapsed_s": "abc"}', "[]"], ids=["没有文件", "损坏", "缺字段", "字段类型错", "不是对象"])
def test_读不到可用进度时退回通用提示(fc, monkeypatch, bad):
    message = _timeout_job(fc, monkeypatch, bad)
    assert "超过" in message and "死循环" in message and "阶段" not in message


def test_进度里的字符串过长时被截断且不会注入提示(fc, monkeypatch):
    progress = {
        "stage": "零件报告", "stage_elapsed_s": 10, "done": {}, "parts_total": 1, "parts_done": 0,
        "current_part": "X" * 500, "slow_parts": [{"name": "Y" * 500, "seconds": 3}],
    }
    message = _timeout_job(fc, monkeypatch, progress)
    assert "X" * 65 not in message and "Y" * 65 not in message


def test_文档名不合法时不读进度(fc, monkeypatch):
    import subprocess

    import freecad_mcp.executor as ex

    outside = fc.workdir.parent / "secret"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "progress.json").write_text(json.dumps({"stage": "泄露", "stage_elapsed_s": 1}), encoding="utf-8")
    job = fc.store.submit("cad_run_script", {"code": "x", "document": "../secret"})
    claimed = fc.store.claim()
    monkeypatch.setattr(ex.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd="f", timeout=1)))
    fc.executor.run_job(claimed)
    message = fc.store.get(job["job_id"])["result"]["error"]["message"]
    assert "泄露" not in message and "死循环" in message


# ---------------------------------------------------------------- 正常运行时写出的进度


def test_正常运行写出各阶段进度(fc):
    code = "part('A', box(1,1,1))\npart('B', box(2,2,2, (5,0,0)))\n"
    result = fc.ok("cad_run_script", code=code, document="prog")
    assert result["ok"]
    progress = json.loads((fc.workdir / "prog" / "progress.json").read_text(encoding="utf-8"))
    assert progress["stage"] == "完成"
    assert progress["parts_total"] == 2 and progress["parts_done"] == 2 and progress["current_part"] == ""
    assert set(progress["done"]) >= {"运行代码", "零件报告", "连通性检查", "导出四种格式", "渲染预览"}
    assert len(progress["slow_parts"]) == 2


def test_重复使用同一目录时不读到上一次的进度(fc):
    fc.ok("cad_run_script", code="part('A', box(1,1,1))", document="reuse")
    out = fc.workdir / "reuse"
    assert json.loads((out / "progress.json").read_text(encoding="utf-8"))["stage"] == "完成"
    # 第二次运行在代码阶段就失败：进度里不能还是上一次的"完成"
    result = fc.ok("cad_run_script", code="raise ValueError('boom')", document="reuse")
    assert result["ok"] is False
    assert json.loads((out / "progress.json").read_text(encoding="utf-8"))["stage"] == "运行代码"


# ---------------------------------------------------------------- 扫掠：三维路径上的圆截面改用跟随路径放样

# 路径绕 Z 轴螺旋上升，X、Y 方向都有振幅，不在 thickness_direction（Y）的垂直平面里。线上的三股绳就是这种路径
HELIX_STRAND = "[(1.5 * math.sin(2 * math.pi * z / 12), 1.5 * math.cos(2 * math.pi * z / 12), z) for z in [i * 60 / 8 for i in range(9)]]"


def test_三维路径上的圆截面扫掠体积偏小时改用跟随路径放样(fc):
    code = f"pts = {HELIX_STRAND}\npart('Strand', sweep(pts, 1.05, 1.05, thickness_direction=(0, 1, 0)))\n"
    result = fc.ok("cad_run_script", code=code, document="helix")
    assert result["ok"], result["error"]
    assert any("跟随路径" in n for n in result["notices"]), result.get("notices")
    # 圆截面积乘路径长约 53 mm³，重试后的体积要落在检查的容差内
    assert 50 < result["parts"]["Strand"]["volume_mm3"] < 57, result["parts"]["Strand"]


def test_三维路径上的非圆截面不重试仍然报体积不符(fc):
    # 椭圆截面有朝向，Frenet 会让它随路径扭转，朝向不再由 thickness_direction 决定，所以不换模式
    code = f"pts = {HELIX_STRAND}\npart('Strand', sweep(pts, 2.0, 1.0, thickness_direction=(0, 1, 0)))\n"
    result = fc.ok("cad_run_script", code=code, document="helix-oval")
    assert result["ok"] is False
    assert "扫掠体积" in result["error"]["message"]


def test_平面路径上的扫掠不触发重试_没有跟随路径的_notice(fc):
    code = "part('Arc', sweep([(0, 0, 0), (15, 0, 8), (30, 0, 10), (45, 0, 8), (60, 0, 0)], 1.05, 1.05))\n"
    result = fc.ok("cad_run_script", code=code, document="planar")
    assert result["ok"], result["error"]
    assert "notices" not in result


# ---------------------------------------------------------------- 手写轮廓的报错提示

def test_非平面多边形建面失败时提示拆成三角形(fc):
    code = (
        "pts = [Vector(0, 0, 0), Vector(10, 0, 0), Vector(10, 5, 3), Vector(0, 5, 0)]\n"
        "part('Plate', Part.Face(Part.makePolygon(pts + [pts[0]])).extrude(Vector(0, 0, 2)))\n"
    )
    result = fc.ok("cad_run_script", code=code, document="nonplanar")
    assert result["ok"] is False
    assert "Failed to create face" in result["error"]["message"]
    assert "拆成三角形" in result["error"]["hint"]


def test_轮廓没闭合就拉伸时提示壳没有闭合而不是布尔共面(fc):
    code = (
        "w = Part.makePolygon([Vector(0, 0, 0), Vector(10, 0, 0), Vector(10, 0, 10), Vector(0, 0, 10)])\n"
        "part('Plate', Part.Face(w).extrude(Vector(0, 3, 0)))\n"
    )
    result = fc.ok("cad_run_script", code=code, document="openwire")
    assert result["ok"] is False
    message = result["error"]["message"]
    assert "壳没有闭合" in message and "轮廓没有闭合" in message
    assert "共面" not in message


def test_壳闭合但几何无效时仍然给原来的提示(fc):
    # 开放壳的新提示只在壳没闭合时出现。自交的蝴蝶结轮廓拉伸出来的壳是闭合的，保持原来的排查方向
    code = (
        "w = Part.makePolygon([Vector(0, 0, 0), Vector(10, 0, 10), Vector(10, 0, 0), Vector(0, 0, 10), Vector(0, 0, 0)])\n"
        "part('Bow', Part.Face(w).extrude(Vector(0, 3, 0)))\n"
    )
    result = fc.ok("cad_run_script", code=code, document="bowtie")
    assert result["ok"] is False
    message = result["error"]["message"]
    assert "isValid 为 False" in message and "共面" in message
    assert "壳没有闭合" not in message


# ---------------------------------------------------------------- 多块实体的零件：报告各小块离最大一块多远、在哪里


def test_一个零件分成两块时报告小块的体积占比_距离和位置(fc):
    # 对应护栏转录：中部圆环和立柱主体之间有缝，工具只能说“2 块”，模型要猜是哪一块
    code = (
        "plate = box(40, 14, 200, center=(0, 0, 100))\n"
        "ring = cylinder(20, 14, center=(60, 0, 100), axis='y')\n"  # 圆盘左缘 x=40，板右缘 x=20，缝 20 mm
        "part('Post', Part.makeCompound([plate, ring]))\n"
    )
    result = fc.ok("cad_run_script", code=code, document="gap20")
    post = result["parts"]["Post"]
    assert post["solids"] == 2
    (gap,) = post["solid_gaps"]
    assert abs(gap["gap_mm"] - 20.0) < 0.1
    assert 0 < gap["volume_pct"] < 15
    assert [round(v) for v in gap["center"]] == [60, 0, 100]


def test_小块贴着最大一块时距离为零(fc):
    code = (
        "plate = box(40, 14, 200, center=(0, 0, 100))\n"
        "ring = cylinder(20, 14, center=(40, 0, 100), axis='y')\n"  # 圆盘中心落在板右面上，面接触但没有熔合
        "part('Post', Part.makeCompound([plate, ring]))\n"
    )
    result = fc.ok("cad_run_script", code=code, document="touch")
    (gap,) = result["parts"]["Post"]["solid_gaps"]
    assert gap["gap_mm"] <= 0.01


def test_单块零件没有块间距离字段(fc):
    result = fc.ok("cad_run_script", code="part('Box', box(10, 10, 10))\n", document="single")
    assert "solid_gaps" not in result["parts"]["Box"]


def test_一排杆块数很多时不算块间距离(fc):
    code = (
        "rods = [cylinder(4, 100, center=(i * 20, 0, 0)) for i in range(45)]\n"  # 超过 SOLID_GAPS_MAX_SOLIDS
        "part('Rods', Part.makeCompound(rods))\n"
    )
    result = fc.ok("cad_run_script", code=code, document="rods")
    assert result["parts"]["Rods"]["solids"] == 45
    assert "solid_gaps" not in result["parts"]["Rods"]


def test_块间距离最多报告离最大一块最近的三块(fc):
    code = (
        "main = box(100, 14, 100, center=(0, 0, 0))\n"
        "bits = [box(5, 5, 5, center=(80 + 20 * i, 0, 0)) for i in range(5)]\n"  # 依次离主体 27.5、47.5、...
        "part('Many', Part.makeCompound([main] + bits))\n"
    )
    result = fc.ok("cad_run_script", code=code, document="many")
    gaps = result["parts"]["Many"]["solid_gaps"]
    assert len(gaps) == 3
    assert [g["gap_mm"] for g in gaps] == sorted(g["gap_mm"] for g in gaps)
