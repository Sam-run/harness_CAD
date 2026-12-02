"""GLB 写入器和读回：纯标准库，不需要 FreeCAD。结构正确性另外用 Khronos 的 gltf-validator 核对过（见 test_glb_validator）。"""
import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "runtime" / "freecad" / "geometry"))
import glb


def cube(x0=0.0, size=10.0):
    """立方体：8 个顶点、12 个面片，面片逆时针（法向朝外）。"""
    v = [(x0 + dx * size, dy * size, dz * size) for dx in (0, 1) for dy in (0, 1) for dz in (0, 1)]
    f = [(0, 1, 2), (1, 3, 2), (4, 6, 5), (5, 6, 7), (0, 4, 1), (1, 4, 5), (2, 3, 6), (3, 7, 6), (0, 2, 4), (2, 6, 4), (1, 5, 3), (3, 5, 7)]
    return v, f


def parts_of(*items):
    return [{"name": n, "vertices": v, "faces": f, **({"extras": e} if e else {})} for n, v, f, e in items]


def test_立方体的面片朝向向外_有向体积等于体积():
    v, f = cube(0, 10)
    assert glb.signed_volume(v, f) == pytest.approx(1000.0)


def test_写入再读回_顶点面片名字附加信息都一致(tmp_path):
    va, fa = cube(0, 10)
    vb, fb = cube(20, 5)
    path = tmp_path / "m.glb"
    info = glb.write_glb(path, parts_of(("BoxA", va, fa, {"solids": 1}), ("BoxB", vb, fb, None)), root_name="demo")
    assert info == {"parts": 2, "facets": 24, "vertices": 16, "bytes": path.stat().st_size}
    back = glb.read_glb(path)["parts"]
    assert [p["name"] for p in back] == ["BoxA", "BoxB"]
    assert back[0]["vertices"] == [tuple(map(float, p)) for p in va] and back[0]["faces"] == fa
    assert back[0]["extras"] == {"solids": 1} and back[1]["extras"] == {}
    assert glb.signed_volume(back[0]["vertices"], back[0]["faces"]) == pytest.approx(1000.0)
    assert glb.signed_volume(back[1]["vertices"], back[1]["faces"]) == pytest.approx(125.0)
    assert glb.summarize(path) == {"parts": 2, "facets": 24, "vertices": 16, "names": ["BoxA", "BoxB"]}


def test_文件结构_头部长度四字节对齐_根节点把毫米Z向上转成米Y向上(tmp_path):
    v, f = cube()
    path = tmp_path / "m.glb"
    glb.write_glb(path, parts_of(("A", v, f, None)))
    data = path.read_bytes()
    magic, version, length = struct.unpack_from("<III", data, 0)
    assert (magic, version, length) == (0x46546C67, 2, len(data)) and len(data) % 4 == 0
    doc = glb.read_glb(path)["json"]
    root = doc["nodes"][0]
    assert root["scale"] == [0.001, 0.001, 0.001] and root["children"] == [1]
    assert root["rotation"][0] == pytest.approx(-0.7071, abs=1e-3) and root["rotation"][3] == pytest.approx(0.7071, abs=1e-3)
    assert root["extras"] == {"source_units": "mm", "source_up": "Z"}
    assert all(view["byteOffset"] % 4 == 0 for view in doc["bufferViews"])
    pos = doc["accessors"][0]
    assert pos["min"] == [0, 0, 0] and pos["max"] == [10, 10, 10]


def test_可以不转Y向上(tmp_path):
    v, f = cube()
    glb.write_glb(tmp_path / "m.glb", parts_of(("A", v, f, None)), y_up=False)
    assert "rotation" not in glb.read_glb(tmp_path / "m.glb")["json"]["nodes"][0]


def test_顶点超过六万五千个时改用32位索引(tmp_path):
    n = 70000
    verts = [(float(i), float(i % 7), 0.0) for i in range(n)]
    faces = [(i, (i + 1) % n, (i + 2) % n) for i in range(0, n - 2, 1)]
    path = tmp_path / "big.glb"
    glb.write_glb(path, parts_of(("Big", verts, faces, None)))
    doc = glb.read_glb(path)["json"]
    assert doc["accessors"][1]["componentType"] == glb.UNSIGNED_INT
    back = glb.read_glb(path)["parts"][0]
    assert len(back["vertices"]) == n and back["faces"][-1] == faces[-1]
    small = tmp_path / "small.glb"
    glb.write_glb(small, parts_of(("S", *cube()[:2], None)))
    assert glb.read_glb(small)["json"]["accessors"][1]["componentType"] == glb.UNSIGNED_SHORT


@pytest.mark.parametrize("part, message", [
    ({"name": "", "vertices": [(0, 0, 0)], "faces": [(0, 0, 0)]}, "没有名字"),
    ({"name": "A", "vertices": [], "faces": [(0, 0, 0)]}, "没有顶点或面片"),
    ({"name": "A", "vertices": [(0, 0, 0)], "faces": []}, "没有顶点或面片"),
    ({"name": "A", "vertices": [(0, 0)], "faces": [(0, 0, 0)]}, "三个坐标"),
    ({"name": "A", "vertices": [(0, 0, float("nan"))], "faces": [(0, 0, 0)]}, "非有限数"),
    ({"name": "A", "vertices": [(0, 0, float("inf"))], "faces": [(0, 0, 0)]}, "非有限数"),
    ({"name": "A", "vertices": [(0, 0, 0)], "faces": [(0, 0)]}, "不是三角形"),
    ({"name": "A", "vertices": [(0, 0, 0)], "faces": [(0, 0, 1)]}, "不存在的顶点"),
    ({"name": "A", "vertices": [(0, 0, 0)], "faces": [(0, 0, -1)]}, "不存在的顶点"),
])
def test_不合法的输入被拒绝_并且不留下文件(tmp_path, part, message):
    path = tmp_path / "bad.glb"
    with pytest.raises(glb.GlbError, match=message):
        glb.write_glb(path, [part])
    assert not path.exists() and not list(tmp_path.glob(".*tmp"))


def test_没有部件被拒绝(tmp_path):
    with pytest.raises(glb.GlbError, match="没有可写入的部件"):
        glb.write_glb(tmp_path / "x.glb", [])


def test_覆盖已有文件是原子的_写入失败时旧文件保持原样(tmp_path):
    path = tmp_path / "m.glb"
    v, f = cube()
    glb.write_glb(path, parts_of(("A", v, f, None)))
    before = path.read_bytes()
    with pytest.raises(glb.GlbError):
        glb.write_glb(path, [{"name": "A", "vertices": [(0, 0, 0)], "faces": [(0, 0, 9)]}])
    assert path.read_bytes() == before


def _mutate(path, fn):
    data = bytearray(path.read_bytes())
    fn(data)
    path.write_bytes(bytes(data))


@pytest.mark.parametrize("name, mutate, message", [
    ("太短", lambda d: d.__delitem__(slice(10, None)), "太短"),
    ("文件头", lambda d: d.__setitem__(slice(0, 4), b"XXXX"), "不是 glTF"),
    ("版本", lambda d: d.__setitem__(slice(4, 8), struct.pack("<I", 1)), "只支持 2"),
    ("截断", lambda d: d.__delitem__(slice(len(d) - 8, None)), "截断"),
    ("长度声明", lambda d: d.__setitem__(slice(8, 12), struct.pack("<I", 999999)), "不一致"),
])
def test_坏文件给出明确原因(tmp_path, name, mutate, message):
    v, f = cube()
    path = tmp_path / "m.glb"
    glb.write_glb(path, parts_of(("A", v, f, None)))
    _mutate(path, mutate)
    with pytest.raises(glb.GlbError, match=message):
        glb.read_glb(path)


def test_索引越界或JSON损坏也报GlbError而不是裸异常(tmp_path):
    v, f = cube()
    path = tmp_path / "m.glb"
    glb.write_glb(path, parts_of(("A", v, f, None)))
    data = path.read_bytes()
    json_len = struct.unpack_from("<I", data, 12)[0]
    broken_json = data[:20] + b"{" * json_len + data[20 + json_len:]
    (tmp_path / "j.glb").write_bytes(broken_json)
    with pytest.raises(glb.GlbError, match="不合法"):
        glb.read_glb(tmp_path / "j.glb")
    # 把索引缓冲区全部改成 255，指向不存在的顶点
    _mutate(path, lambda d: d.__setitem__(slice(len(d) - 40, len(d)), b"\xff" * 40))
    with pytest.raises(glb.GlbError):
        glb.read_glb(path)


def test_Khronos校验器认可写出的文件(tmp_path):
    validator = ROOT / "tests" / "py" / "validate_glb.mjs"
    node = shutil.which("node")
    if node is None or not validator.exists():
        pytest.skip("没有 node 或校验脚本")
    probe = subprocess.run([node, "-e", "require('gltf-validator')"], capture_output=True, cwd=str(ROOT), check=False)
    if probe.returncode != 0:
        pytest.skip("没有安装 gltf-validator（npm install --no-save gltf-validator）")
    va, fa = cube(0, 10)
    vb, fb = cube(20, 5)
    path = tmp_path / "m.glb"
    glb.write_glb(path, parts_of(("BoxA", va, fa, {"solids": 1}), ("BoxB", vb, fb, None)))
    run = subprocess.run([node, str(validator), str(path)], capture_output=True, text=True, cwd=str(ROOT), check=False)
    report = json.loads(run.stdout)
    assert report["errors"] == 0 and report["warnings"] == 0, report
