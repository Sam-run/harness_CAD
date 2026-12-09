"""连通性检查（script_runner._connectivity）的算法：跳过、快速判定、时间预算。纯 Python，用假零件，不需要 FreeCAD。

真实零件上在 scratch 里用户型代码核对过：124 个零件，原算法 150 到 270 秒，新算法 0.6 秒，结果一致。
另一份 72 个零件的户型代码里有 6 对不同，都是窗框、玻璃嵌在 fuse 出来的整面墙里，旧算法误判为没连上，新算法是对的。
"""

import itertools
import math
import sys
from pathlib import Path

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "runtime" / "freecad" / "geometry"))
sys.path.insert(0, str(ROOT / "runtime" / "freecad"))
import script_runner as SR  # noqa: E402


class P:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z


class BB:
    def __init__(self, lo, hi):
        self.XMin, self.YMin, self.ZMin = lo
        self.XMax, self.YMax, self.ZMax = hi


class V:
    def __init__(self, p):
        self.Point = p


class Box:
    """轴对齐长方体。distToShape 记次数，便于确认哪些零件对算过精确距离。"""

    calls = 0

    def __init__(self, lo, hi, faces=6, inside=True, fail=False):
        self.lo, self.hi = lo, hi
        self.BoundBox = BB(lo, hi)
        self.Faces = [None] * faces
        self.Vertexes = [V(P(*c)) for c in itertools.product(*zip(lo, hi))]
        self.Solids = [self]
        self.inside, self.fail = inside, fail

    def isInside(self, p, tol, check_face):
        return self.inside and all(lo - tol <= v <= hi + tol for v, lo, hi in zip((p.x, p.y, p.z), self.lo, self.hi))

    def distToShape(self, other):
        Box.calls += 1
        if self.fail or other.fail:
            raise RuntimeError("OCC 失败")
        gaps = [max(0.0, a0 - b1, b0 - a1) for a0, a1, b0, b1 in zip(self.lo, self.hi, other.lo, other.hi)]
        return (math.sqrt(sum(g * g for g in gaps)), [], [])


class H:
    def __init__(self, parts):
        self.PARTS = {name: (shape, "") for name, shape in parts.items()}


def brute(parts):
    """逐对精确距离的结果，作为基准。"""
    names = list(parts)
    parent = {n: n for n in names}

    def find(x):
        while parent[x] != x:
            x = parent[x]
        return x
    for a, b in itertools.combinations(names, 2):
        if parts[a].distToShape(parts[b])[0] <= SR.CONTACT_MM:
            parent[find(a)] = find(b)
    groups = {}
    for n in names:
        groups.setdefault(find(n), []).append(n)
    return sorted(sorted(g) for g in groups.values())


def norm(result):
    return sorted(sorted(g) for g in result["groups"])


def setup_function():
    Box.calls = 0


def test_结果与逐对精确计算一致():
    parts = {}
    # 一排相接的格子，中间夹着贴着的薄片、隔 0.3 mm（算相接）和隔 2 mm（不相接）的零件
    for i in range(6):
        parts[f"Tile{i}"] = Box((i * 10, 0, 0), (i * 10 + 10, 10, 1))
    parts["Strip"] = Box((5, 2, 1), (45, 3, 1.5), faces=400)
    parts["NearGap"] = Box((60.3, 0, 0), (70, 10, 1))
    parts["FarGap"] = Box((72, 0, 0), (80, 10, 1))
    parts["Far"] = Box((500, 500, 500), (510, 510, 510))
    got = SR._connectivity(H(parts))
    assert norm(got) == brute(parts)
    assert sorted(got["isolated"]) == ["Far", "FarGap"] and got["unchecked"] == []


def test_顶点能判出相接时_不算精确距离():
    parts = {"Floor": Box((0, 0, 0), (100, 100, 10), faces=1222), "Joints": Box((10, 10, 10), (90, 12, 12), faces=6)}
    got = SR._connectivity(H(parts))
    assert norm(got) == [["Floor", "Joints"]] and Box.calls == 0


class Wall(Box):
    """多实体零件：对整体算 distToShape 时只得到表面间距（FreeCAD 对复合体就是这样），里面嵌着的零件不算距离 0。"""

    def distToShape(self, other):
        Box.calls += 1
        return (45.0, [], [])


def test_零件嵌在多实体零件里面时_算相接():
    parts = {"Wall": Wall((0, 0, 0), (1000, 200, 3000), faces=60), "WindowFrame": Box((400, 50, 1000), (600, 150, 1500))}
    got = SR._connectivity(H(parts))
    assert norm(got) == [["Wall", "WindowFrame"]] and got["isolated"] == []


def test_十字交叉的杆_顶点判不出时退回精确距离():
    parts = {"BarX": Box((0, 10, 0), (30, 20, 10)), "BarY": Box((10, 0, 0), (20, 30, 10))}
    got = SR._connectivity(H(parts))
    assert norm(got) == [["BarX", "BarY"]] and Box.calls == 1


def test_两端已经连通的零件对跳过():
    # 三个零件两两相接，连上前两对后第三对两端已连通，不再算
    parts = {n: Box((0, 0, i), (10, 10, i + 10), inside=False) for i, n in enumerate("ABC")}
    got = SR._connectivity(H(parts))
    assert norm(got) == [["A", "B", "C"]] and Box.calls == 2


def test_距离算不出来当作没连上():
    parts = {"A": Box((0, 0, 0), (10, 10, 10), inside=False, fail=True), "B": Box((10, 0, 0), (20, 10, 10), inside=False)}
    got = SR._connectivity(H(parts))
    assert sorted(got["isolated"]) == ["A", "B"] and got["unchecked"] == []


def test_超出时间预算_没算的零件标为未检查_不算悬空():
    # 开始计时和第一对检查时都是 0 秒，之后每读一次过 100 秒：算完第一对就超出预算
    ticks = itertools.chain([0, 0], itertools.count(100, 100))
    parts = {
        "A": Box((0, 0, 0), (10, 10, 10), inside=False),
        "B": Box((10, 0, 0), (20, 10, 10), inside=False),
        "C": Box((20, 0, 0), (30, 10, 10), inside=False),
        "Far": Box((500, 500, 500), (510, 510, 510)),
    }
    got = SR._connectivity(H(parts), budget_s=60, clock=lambda: next(ticks))
    assert Box.calls == 1
    # A-B 连上了；B-C 没来得及算。Far 的包围盒和谁都不相交，不用算，确实是悬空
    assert ["A", "B"] in [sorted(g) for g in got["groups"]]
    assert got["unchecked"] == ["B", "C"]
    assert got["isolated"] == ["Far"]


def test_没超出预算时_未检查为空():
    parts = {"A": Box((0, 0, 0), (10, 10, 10)), "B": Box((50, 0, 0), (60, 10, 10))}
    got = SR._connectivity(H(parts))
    assert got["unchecked"] == [] and sorted(got["isolated"]) == ["A", "B"]
