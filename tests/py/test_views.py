"""同轴细长模型的预览视角约定（runtime/freecad/geometry/views.py）。纯标准库，不需要 FreeCAD。
浏览器端用同一套约定，tests/js/views.test.js 会核对两边的数值一致。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runtime" / "freecad" / "geometry"))
import views  # noqa: E402

VIEWS = ("iso", "front", "side", "top")


def dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def test_同轴细长的判断_R4_和喷气发动机是_风扇转子和短粗件不是():
    assert views.is_axial((700, 660, 1500))
    assert views.is_axial((700, 700, 2225))
    assert not views.is_axial((1800, 1800, 120))
    assert not views.is_axial((500, 500, 600))
    assert views.is_axial((700, 700, 700 * views.AXIAL_RATIO))
    assert not views.is_axial((700, 700, 700 * views.AXIAL_RATIO - 1))
    assert not views.is_axial((0, 0, 0))


def test_每个视角的右_上_朝向三个向量互相垂直_都是单位向量():
    for view in VIEWS:
        right, up, toward = views.axial_basis(view)
        for v in (right, up, toward):
            assert abs(dot(v, v) - 1) < 1e-9, view
        assert abs(dot(right, up)) < 1e-9 and abs(dot(up, toward)) < 1e-9 and abs(dot(right, toward)) < 1e-9, view


def test_进气端在左_Z轴朝屏幕右_相机在负Y一侧让窗口朝向观察者():
    for view in ("iso", "front", "side"):
        right, _, _ = views.axial_basis(view)
        assert right[2] > 0.4, f"{view}：Z 轴要朝屏幕右，进气端（Z 小）才在左边"
    for view in ("iso", "front"):
        assert views.axial_basis(view)[2][1] < 0, f"{view}：相机要在 -Y 一侧"
    # 正视图里转轴正好水平，-X 在上
    right, up, _ = views.axial_basis("front")
    assert right == (0.0, 0.0, 1.0) and up == (-1.0, 0.0, 0.0)
