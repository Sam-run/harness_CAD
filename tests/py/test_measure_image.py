"""cad_measure_image：在本机 freecadcmd 下从线稿量出布局数字。需要 FreeCAD。"""

import base64
import random
import struct
import zlib
from pathlib import Path

import pytest
from conftest import needs_freecad

pytestmark = needs_freecad

FIXTURE = Path(__file__).parents[1] / "fixtures" / "measure" / "two_bodies.png"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def png(rows: list[bytes], width: int) -> bytes:
    """8 位灰度 PNG。测试进程的 venv 没有 Pillow（节点的 FreeCAD Python 才有），所以手写编码。rows 每行 width 个字节。"""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    raw = b"".join(b"\x00" + r for r in rows)
    header = struct.pack(">IIBBBBB", width, len(rows), 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def blank(width: int, height: int) -> list[bytearray]:
    return [bytearray(b"\xff" * width) for _ in range(height)]


def box_outline(rows: list[bytearray], x0: int, y0: int, x1: int, y1: int, gap: tuple[int, int] | None = None) -> None:
    """在 rows 上画一个 3 像素粗的矩形框线。gap 是上边线上要留空的 [起, 止) 列，用来造不闭合的轮廓。"""
    for t in range(3):
        for x in range(x0, x1 + 1):
            for y in (y0 + t, y1 - t):
                if not (gap and y == y0 + t and gap[0] <= x < gap[1]):
                    rows[y][x] = 0
        for y in range(y0, y1 + 1):
            rows[y][x0 + t] = rows[y][x1 - t] = 0


def two_boxes(gap: tuple[int, int] | None = None) -> bytes:
    rows = blank(400, 300)
    box_outline(rows, 20, 20, 180, 280, gap)
    box_outline(rows, 220, 20, 380, 280)
    return png([bytes(r) for r in rows], 400)


def test_线稿量出左右两只和整体比例(fc):
    result = fc.ok("cad_measure_image", image=b64(FIXTURE.read_bytes()))
    assert result["ok"], result
    m = result["measurement"]
    assert m["overall"]["height"] == 100.0
    assert len(m["bodies"]) == 2 and [b["side"] for b in m["bodies"]] == ["左", "右"]
    left, right = m["bodies"]
    # 左右镜像摆放，x 以整体中心为 0：左边全为负，右边全为正
    assert left["x"][1] < 0 < right["x"][0]
    # 整体宽高比与画布内容一致（两只耳机并排，宽约为高的 1.7 到 1.9 倍）
    assert 1.6 < m["overall"]["width"] / m["overall"]["height"] < 2.0
    assert all(b["profile"] for b in m["bodies"])


def test_照片类的图不量图并说明原因(fc):
    rng = random.Random(1)
    rows = [bytes(min(255, max(0, int(30 + 190 * x / 400 + rng.gauss(0, 25)))) for x in range(400)) for _ in range(300)]
    result = fc.ok("cad_measure_image", image=b64(png(rows, 400)))
    assert result["ok"] is False and "不是线稿" in result["reason"]


def test_轮廓有缺口不量图(fc):
    result = fc.ok("cad_measure_image", image=b64(two_boxes(gap=(60, 140))))  # 左边那只的上边线断开 80 像素
    assert result["ok"] is False and ("没有闭合" in result["reason"] or "面积相差" in result["reason"]), result


def test_空白图不量图(fc):
    result = fc.ok("cad_measure_image", image=b64(png([b"\xff" * 200 for _ in range(200)], 200)))
    assert result["ok"] is False and "没有找到线条" in result["reason"]


def test_只有一只时不量图(fc):
    rows = blank(400, 300)
    box_outline(rows, 20, 20, 180, 280)
    result = fc.ok("cad_measure_image", image=b64(png([bytes(r) for r in rows], 400)))
    assert result["ok"] is False and "1 个主体" in result["reason"]


def test_坏图片和超大图不量图(fc):
    assert fc.ok("cad_measure_image", image=b64(b"not an image"))["ok"] is False
    assert fc.ok("cad_measure_image", image=b64(b"\x89PNG\r\n\x1a\n" + b"\x00" * 2_100_000))["ok"] is False


@pytest.mark.parametrize("bad", [None, "", "不是base64!!"])
def test_参数不合法是任务失败(fc, bad):
    got = fc.run("cad_measure_image", image=bad)
    assert got["state"] == "FAILED"


def test_大图先缩小再量(fc):
    """长边超过 1800 像素的图先缩小：4000×3000 的两个框，量出的整体宽高比应与画布内容一致（框占 20..380 对 20..280）。"""
    scale = 10
    rows = blank(400, 300)
    box_outline(rows, 20, 20, 180, 280)
    box_outline(rows, 220, 20, 380, 280)
    # 放大 10 倍：每个像素变 10×10，线宽 30 像素
    big = [bytes(b for b in row for _ in range(scale)) for row in rows for _ in range(scale)]
    result = fc.ok("cad_measure_image", image=b64(png(big, 400 * scale)))
    assert result["ok"], result
    overall = result["measurement"]["overall"]
    assert abs(overall["width"] / overall["height"] - 360 / 260) < 0.05


def test_profile_量整体轮廓_不要求左右两只(fc):
    # 单个方框：measure 模式会因为"主体不是左右两只"放弃，profile 模式照常量出
    rows = blank(400, 300)
    box_outline(rows, 60, 30, 340, 270)
    image = b64(png([bytes(r) for r in rows], 400))
    assert fc.ok("cad_measure_image", image=image)["ok"] is False
    result = fc.ok("cad_measure_image", image=image, profile=True)
    assert result["ok"], result
    prof = result["profile"]
    assert len(prof["rows"]) == 25 and prof["overall"]["height"] == 100.0
    mid = prof["rows"][12]["segments_x"]
    assert len(mid) == 1 and mid[0][0] < 0 < mid[0][1]  # 整体水平中心为 0，轮廓横跨它


def test_profile_与_measure_的整体宽度一致(fc):
    plain = fc.ok("cad_measure_image", image=b64(FIXTURE.read_bytes()))["measurement"]["overall"]["width"]
    prof = fc.ok("cad_measure_image", image=b64(FIXTURE.read_bytes()), profile=True)["profile"]["overall"]["width"]
    assert prof == pytest.approx(plain, abs=0.5)
