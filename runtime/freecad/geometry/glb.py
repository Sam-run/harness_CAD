"""最小的 GLB（glTF 2.0 二进制）读写：每个部件一个节点，只含三角网格。只用标准库。

FreeCAD 的控制台模式里没有现成的 glTF 导出（Mesh.export 认不出 .glb，ImportGui 需要界面），所以这里自己写。
不依赖 FreeCAD，也就能在普通 Python 里单测；ops.py 导出后再用 read_glb 读回来核对。

文件约定：
- 顶点数据保持 FreeCAD 的原始坐标（毫米，Z 向上），不做任何改写。
- 根节点负责转换成 glTF 的约定：缩放 0.001（毫米 -> 米），绕 X 轴转 -90 度（Z 向上 -> Y 向上）。
  所以用任何 glTF 查看器打开都是正立的、尺寸是米；想要原始毫米坐标，读顶点数据即可。
- 部件是根节点的子节点，节点名和网格名都是部件名，节点的 extras 带调用方给的附加信息。
- 不写法线：规范规定没有法线时按平面着色，查看器想要平滑可以自己按折角计算。
"""

from __future__ import annotations

import json
import math
import os
import struct
import sys
from array import array
from pathlib import Path
from typing import Any

MAGIC = 0x46546C67  # "glTF"
VERSION = 2
CHUNK_JSON = 0x4E4F534A  # "JSON"
CHUNK_BIN = 0x004E4942  # "BIN\0"

FLOAT = 5126
UNSIGNED_SHORT = 5123
UNSIGNED_INT = 5125
ARRAY_BUFFER = 34962
ELEMENT_ARRAY_BUFFER = 34963

# 索引用 16 位还是 32 位：65535 在 WebGL 里是图元重启标记，不能当索引用，所以顶点数要小于它
MAX_U16_VERTICES = 65535
SQRT_HALF = math.sqrt(0.5)

# array 的元素宽度在主流平台上是固定的；这里确认一下，不满足就直接报错，不去写出错的文件
assert array("f").itemsize == 4 and array("H").itemsize == 2 and array("I").itemsize == 4

_COMPONENTS = {FLOAT: ("f", 4), UNSIGNED_SHORT: ("H", 2), UNSIGNED_INT: ("I", 4)}
_TYPE_WIDTH = {"SCALAR": 1, "VEC3": 3}


class GlbError(ValueError):
    """GLB 写入的输入不合法，或读回的文件不合法。"""


def _little(arr: array) -> array:
    if sys.byteorder == "big":
        arr.byteswap()
    return arr


def _check_part(index: int, part: dict) -> tuple[str, list, list]:
    name = part.get("name")
    if not isinstance(name, str) or not name:
        raise GlbError(f"第 {index + 1} 个部件没有名字")
    vertices, faces = part.get("vertices"), part.get("faces")
    if not vertices or not faces:
        raise GlbError(f"部件 {name} 没有顶点或面片")
    return name, vertices, faces


def write_glb(path: str | Path, parts: list[dict], root_name: str = "model", y_up: bool = True) -> dict[str, int]:
    """把部件写成一个 GLB。

    parts：每项 {"name": 部件名, "vertices": [(x, y, z)...], "faces": [(i, j, k)...], "extras": 可选的 dict}。
    先写临时文件再替换，读文件的一方不会看到写了一半的内容。
    返回 {"parts", "facets", "vertices", "bytes"}。
    """
    if not parts:
        raise GlbError("没有可写入的部件")
    binary = bytearray()
    views: list[dict] = []
    accessors: list[dict] = []
    meshes: list[dict] = []
    nodes: list[dict] = [{}]  # 0 号是根节点，最后再补
    total_facets = total_vertices = 0

    def add_view(data: bytes, target: int) -> int:
        while len(binary) % 4:  # 视图起点按 4 字节对齐，浮点和 32 位索引都需要
            binary.append(0)
        views.append({"buffer": 0, "byteOffset": len(binary), "byteLength": len(data), "target": target})
        binary.extend(data)
        return len(views) - 1

    for index, part in enumerate(parts):
        name, vertices, faces = _check_part(index, part)
        flat = [float(c) for v in vertices for c in v]
        if len(flat) != 3 * len(vertices):
            raise GlbError(f"部件 {name} 的顶点不是三个坐标一组")
        if not all(map(math.isfinite, flat)):
            raise GlbError(f"部件 {name} 的顶点含有非有限数")
        flat_idx = [int(i) for f in faces for i in f]
        if len(flat_idx) != 3 * len(faces):
            raise GlbError(f"部件 {name} 的面片不是三角形")
        if min(flat_idx) < 0 or max(flat_idx) >= len(vertices):
            raise GlbError(f"部件 {name} 的面片引用了不存在的顶点")

        positions = array("f", flat)  # 转成 32 位浮点后再取范围，范围才和文件里的数据一致
        lows = [min(positions[axis::3]) for axis in range(3)]
        highs = [max(positions[axis::3]) for axis in range(3)]
        pos_view = add_view(_little(array("f", positions)).tobytes(), ARRAY_BUFFER)
        small = len(vertices) < MAX_U16_VERTICES
        indices = array("H" if small else "I", flat_idx)
        idx_view = add_view(_little(indices).tobytes(), ELEMENT_ARRAY_BUFFER)

        accessors.append({"bufferView": pos_view, "componentType": FLOAT, "count": len(vertices), "type": "VEC3", "min": lows, "max": highs})
        accessors.append({"bufferView": idx_view, "componentType": UNSIGNED_SHORT if small else UNSIGNED_INT, "count": len(flat_idx), "type": "SCALAR"})
        meshes.append({"name": name, "primitives": [{"attributes": {"POSITION": len(accessors) - 2}, "indices": len(accessors) - 1, "mode": 4, "material": 0}]})
        node: dict[str, Any] = {"name": name, "mesh": index}
        if part.get("extras"):
            node["extras"] = part["extras"]
        nodes.append(node)
        total_facets += len(faces)
        total_vertices += len(vertices)

    scale = 0.001
    root: dict[str, Any] = {"name": root_name, "children": list(range(1, len(parts) + 1)), "scale": [scale, scale, scale],
                            "extras": {"source_units": "mm", "source_up": "Z"}}
    if y_up:
        root["rotation"] = [-SQRT_HALF, 0.0, 0.0, SQRT_HALF]  # 绕 X 轴 -90 度：(x, y, z) -> (x, z, -y)
    nodes[0] = root
    document = {
        "asset": {"version": "2.0", "generator": "dsh-ai-cad"},
        "scene": 0,
        "scenes": [{"name": root_name, "nodes": [0]}],
        "nodes": nodes,
        "meshes": meshes,
        "materials": [{"name": "body", "pbrMetallicRoughness": {"baseColorFactor": [0.478, 0.588, 0.722, 1.0], "metallicFactor": 0.35, "roughnessFactor": 0.5}}],
        "accessors": accessors,
        "bufferViews": views,
        "buffers": [{"byteLength": len(binary)}],
    }
    json_bytes = json.dumps(document, separators=(",", ":")).encode("utf-8")
    json_bytes += b" " * (-len(json_bytes) % 4)  # JSON 块用空格补齐
    binary.extend(b"\0" * (-len(binary) % 4))  # 二进制块用零补齐
    total = 12 + 8 + len(json_bytes) + 8 + len(binary)
    blob = (struct.pack("<III", MAGIC, VERSION, total)
            + struct.pack("<II", len(json_bytes), CHUNK_JSON) + json_bytes
            + struct.pack("<II", len(binary), CHUNK_BIN) + bytes(binary))

    target = Path(path)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(blob)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return {"parts": len(parts), "facets": total_facets, "vertices": total_vertices, "bytes": len(blob)}


def _read_accessor(document: dict, binary: bytes, index: int, kind: str, components: set[int]) -> list:
    accessor = document["accessors"][index]
    if accessor.get("type") != kind or accessor.get("componentType") not in components:
        raise GlbError(f"访问器 {index} 的类型是 {accessor.get('type')}/{accessor.get('componentType')}，不是预期的 {kind}")
    if accessor.get("sparse") is not None or accessor.get("normalized"):
        raise GlbError(f"访问器 {index} 用了稀疏或归一化存储，这里不支持")
    code, size = _COMPONENTS[accessor["componentType"]]
    width = _TYPE_WIDTH[kind]
    view = document["bufferViews"][accessor["bufferView"]]
    if view.get("buffer", 0) != 0:
        raise GlbError("只支持单个内嵌缓冲区")
    stride = view.get("byteStride")
    if stride not in (None, size * width):
        raise GlbError(f"访问器 {index} 的数据不是紧密排列的")
    start = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    count = accessor["count"] * width
    end = start + count * size
    if accessor["count"] < 1 or start % size or end > len(binary) or end > view.get("byteOffset", 0) + view["byteLength"]:
        raise GlbError(f"访问器 {index} 的数据范围越界")
    values = array(code)
    values.frombytes(binary[start:end])
    return list(_little(values))


def read_glb(path: str | Path) -> dict[str, Any]:
    """读回 write_glb 写出的 GLB（也能读结构相同的其他 GLB）。返回 {"json": 文档, "parts": [...]}。

    parts 里每项 {"name", "extras", "vertices": [(x, y, z)], "faces": [(i, j, k)]}，按场景里的节点顺序。
    文件结构有问题就抛 GlbError，说明哪里不对。
    """
    try:
        return _read(Path(path).read_bytes())
    except GlbError:
        raise
    except (KeyError, IndexError, TypeError, ValueError, struct.error, UnicodeDecodeError) as exc:
        raise GlbError(f"GLB 结构不合法：{type(exc).__name__}: {exc}") from exc


def _read(data: bytes) -> dict[str, Any]:
    if len(data) < 20:
        raise GlbError("文件太短，不是 GLB")
    magic, version, length = struct.unpack_from("<III", data, 0)
    if magic != MAGIC:
        raise GlbError("文件头不是 glTF")
    if version != VERSION:
        raise GlbError(f"GLB 版本是 {version}，只支持 2")
    if length != len(data):
        raise GlbError(f"文件长度 {len(data)} 与头部声明的 {length} 不一致，文件可能被截断")
    offset, json_bytes, binary = 12, None, None
    while offset < len(data):
        if offset + 8 > len(data):
            raise GlbError("块头不完整")
        size, kind = struct.unpack_from("<II", data, offset)
        offset += 8
        if size % 4 or offset + size > len(data):
            raise GlbError("块长度不合法")
        body = data[offset:offset + size]
        offset += size
        if kind == CHUNK_JSON and json_bytes is None:
            json_bytes = body
        elif kind == CHUNK_BIN and binary is None:
            binary = body
    if json_bytes is None:
        raise GlbError("没有 JSON 块")
    document = json.loads(json_bytes.decode("utf-8"))
    binary = binary or b""

    nodes = document["nodes"]
    seen: set[int] = set()
    order: list[int] = []

    def walk(index: int) -> None:
        if index in seen:
            raise GlbError("节点树里有环或重复引用")
        seen.add(index)
        if "mesh" in nodes[index]:
            order.append(index)
        for child in nodes[index].get("children", []):
            walk(child)

    for root in document["scenes"][document.get("scene", 0)]["nodes"]:
        walk(root)

    parts = []
    for index in order:
        node = nodes[index]
        mesh = document["meshes"][node["mesh"]]
        if len(mesh["primitives"]) != 1:
            raise GlbError(f"网格 {mesh.get('name', node['mesh'])} 不是单个图元")
        primitive = mesh["primitives"][0]
        if primitive.get("mode", 4) != 4:
            raise GlbError("只支持三角形图元")
        flat = _read_accessor(document, binary, primitive["attributes"]["POSITION"], "VEC3", {FLOAT})
        idx = _read_accessor(document, binary, primitive["indices"], "SCALAR", {UNSIGNED_SHORT, UNSIGNED_INT})
        vertex_count = len(flat) // 3
        if len(idx) % 3 or max(idx) >= vertex_count:
            raise GlbError(f"部件 {node.get('name', index)} 的索引不合法")
        parts.append({
            "name": node.get("name", ""),
            "extras": node.get("extras", {}),
            "vertices": [tuple(flat[i:i + 3]) for i in range(0, len(flat), 3)],
            "faces": [tuple(idx[i:i + 3]) for i in range(0, len(idx), 3)],
        })
    if not parts:
        raise GlbError("场景里没有网格节点")
    return {"json": document, "parts": parts}


def summarize(path: str | Path) -> dict[str, Any]:
    """读回文件并给出概况：{"parts", "facets", "vertices", "names"}。"""
    parts = read_glb(path)["parts"]
    return {
        "parts": len(parts),
        "facets": sum(len(p["faces"]) for p in parts),
        "vertices": sum(len(p["vertices"]) for p in parts),
        "names": [p["name"] for p in parts],
    }


def signed_volume(vertices: list, faces: list) -> float:
    """闭合三角网格的有向体积：面片法向朝外（逆时针）时为正。用来核对面片朝向和坐标没写错。"""
    total = 0.0
    for a, b, c in faces:
        (ax, ay, az), (bx, by, bz), (cx, cy, cz) = vertices[a], vertices[b], vertices[c]
        total += ax * (by * cz - bz * cy) - ay * (bx * cz - bz * cx) + az * (bx * cy - by * cx)
    return total / 6.0
