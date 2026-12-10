"""cad_measure_image：从线稿原图量出布局数字，作为文字补充给建模模型。

在节点的 FreeCAD 自带 Python 里运行（有 numpy、Pillow、scipy；web 应用自己的 venv 没有，所以图像处理放在这里）。

数字用相对单位：整体剪影从最高点到最低点是 100 单位。图上没有标尺，真实高度量不出来，所以这里不假设；
真实大小由建模的模型按产品常识估一个整体高度 H（mm），再把数字乘 H / 100。

做法：把"线条加被线条围住的区域"提取成剪影，再按高度逐行量出各段的 x 区间。前提不满足时（不是线稿、轮廓没闭合、
主体数不是左右两只）返回 ok 为 False 和原因，调用方据此退回到不附数字的做法，不硬量。

本机试用：freecadcmd 自带的 python 运行  python image_measure.py <原图> [--mask]
--mask 表示输入已经是剪影（白色为主体）。--profile 表示量整体轮廓的逐行区间（profile_of），不要求主体是左右两只。
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import sys
from typing import Any

try:
    import numpy as np
    from PIL import Image
    from scipy import ndimage

    MISSING_LIB: str | None = None
except ImportError as exc:  # 节点的 FreeCAD Python 缺库时，量图跳过，不让任务以"内部错误"失败
    MISSING_LIB = f"节点的 FreeCAD Python 缺少 {exc.name}，不量图"

UNIT_HEIGHT = 100.0  # 整体高度对应的单位数
PROFILE_ROWS = 25  # 整体轮廓逐行取样的行数（把整体高度分成这么多等份，每份取中线）。web 侧 app/agent/deviation.py 的 EXPECTED_ROWS 与它一致
MAX_IMAGE_BYTES = 2_000_000  # 与 web 侧 node_jobs.MEASURE_MAX_IMAGE_BYTES 一致；线稿 PNG 通常只有几百 KB
MAX_PIXELS = 12_000_000  # 超过的图不解码（节点内存只有 940 MB）
MAX_SIDE = 1800  # 解码后长边缩到这么多像素再处理，阈值是在 1728 宽的原图上标定的
FORMATS = ("PNG", "JPEG", "WEBP")  # 只解这三种，和 web 侧收的附件类型一致
LINE_THRESHOLD = 160  # 灰度低于它算线条
MAX_MIDTONE = 0.15  # 中间调（灰度 60~200）占比超过它，认为不是线稿（线稿实测 0.02，渐变和照片在 0.7 左右）
GAP_PX = 3  # 线条上不超过这么多像素的断口，先用闭运算接上再泛洪
MIN_FILL_RATIO = 3.0  # 剪影面积至少是线条面积的几倍；低于它说明轮廓没闭合，背景灌进去了（线稿实测约 10）
MIN_BODY_SHARE = 0.01  # 面积不到总剪影 1% 的碎块不算主体
MIN_PAIR_AREA_RATIO = 0.8  # 左右两只面积比的下限（原图实测 1.00）
ROWS = 12  # 每只耳机从上到下量多少个高度


class NotMeasurable(Exception):
    """图不满足量图的前提。message 是给人看的原因，不是错误。"""


def load_gray(raw: bytes) -> np.ndarray:
    """解码并按白底合成成灰度图（uint8）。透明像素当白底。"""
    try:
        img = Image.open(io.BytesIO(raw), formats=FORMATS)
        width, height = img.size  # 只读文件头，还没解码像素
        if width * height > MAX_PIXELS:
            raise NotMeasurable(f"图太大：{width}×{height}，超过 {MAX_PIXELS // 1_000_000} 百万像素")
        rgba = img.convert("RGBA")
    except NotMeasurable:
        raise
    except Exception as exc:  # Pillow 对坏文件抛多种异常
        raise NotMeasurable(f"图片无法解码：{type(exc).__name__}") from exc
    canvas = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    canvas.alpha_composite(rgba)
    gray = canvas.convert("L")
    if max(gray.size) > MAX_SIDE:
        # 大图先缩小：省内存（节点只有 940 MB），也让下面按像素标定的阈值（断口 3 像素等）对不同分辨率的图一致
        ratio = MAX_SIDE / max(gray.size)
        gray = gray.resize((max(1, round(gray.width * ratio)), max(1, round(gray.height * ratio))), Image.LANCZOS)
    return np.asarray(gray)


def extract_mask(gray: np.ndarray) -> np.ndarray:
    """线稿 -> 剪影：线条当墙，从画布边缘泛洪，没被灌到的地方就是主体。"""
    midtone = float(((gray > 60) & (gray < 200)).mean())
    if midtone > MAX_MIDTONE:
        raise NotMeasurable(f"不是线稿：中间调占 {midtone:.2f}，超过 {MAX_MIDTONE}")
    line = gray < LINE_THRESHOLD
    if not line.any():
        raise NotMeasurable("图里没有找到线条")
    p = GAP_PX + 1  # 补边，避免闭运算的腐蚀把贴着画布边缘的线条吃掉
    line = ndimage.binary_closing(np.pad(line, p), iterations=GAP_PX)[p:-p, p:-p]
    lab, _ = ndimage.label(~line)
    border = set(np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]]))) - {0}
    mask = ~np.isin(lab, list(border))
    ratio = mask.sum() / line.sum()
    if ratio < MIN_FILL_RATIO:
        raise NotMeasurable(f"轮廓没有闭合：剪影面积只有线条的 {ratio:.1f} 倍，低于 {MIN_FILL_RATIO}")
    return mask


def _segments(row: np.ndarray) -> list[tuple[int, int]]:
    """一行里连续为真的区间 [起, 止]（含止）。"""
    idx = np.where(row)[0]
    if len(idx) == 0:
        return []
    cuts = np.where(np.diff(idx) > 1)[0]
    starts = np.concatenate(([idx[0]], idx[cuts + 1]))
    ends = np.concatenate((idx[cuts], [idx[-1]]))
    return list(zip(starts.tolist(), ends.tolist(), strict=True))


def measure_mask(m: np.ndarray) -> dict[str, Any]:
    ys, xs = np.where(m)
    y0, y1, x0, x1 = ys.min(), ys.max(), xs.min(), xs.max()
    scale = UNIT_HEIGHT / (y1 - y0 + 1)  # 单位 / 像素
    lab, n = ndimage.label(m)
    sizes = ndimage.sum(m, lab, range(1, n + 1))
    keep = [i + 1 for i, s in enumerate(sizes) if s >= MIN_BODY_SHARE * m.sum()]
    if len(keep) != 2:
        raise NotMeasurable(f"剪影里有 {len(keep)} 个主体，量图只支持左右两只")
    keep.sort(key=lambda i: np.where(lab == i)[1].min())  # 左、右
    # 左右两只镜像，面积应该接近。只有一侧轮廓有缺口时，那一侧会漏成残块，总面积检查看不出来，靠这条拦住
    area_l, area_r = (float(sizes[i - 1]) for i in keep)
    if min(area_l, area_r) / max(area_l, area_r) < MIN_PAIR_AREA_RATIO:
        raise NotMeasurable(f"左右两只面积相差太大（{area_l:.0f} 对 {area_r:.0f}），可能有一侧轮廓没闭合")
    cx0 = (x0 + x1) / 2

    def x_of(v: float) -> float:  # 以整体水平中心为 0，向右为正
        return round(float((v - cx0) * scale), 1)

    def z_of(v: float) -> float:  # 以最低点为 0，向上为正
        return round(float((y1 - v) * scale), 1)

    bodies = []
    for k, i in enumerate(keep):
        sub = lab == i
        yy, xx = np.where(sub)
        bx0, bx1, by0, by1 = xx.min(), xx.max(), yy.min(), yy.max()
        profile = []
        for r in range(ROWS + 1):
            y = min(int(by0 + (by1 - by0) * r / ROWS), by1)
            segs = _segments(sub[y])  # 该高度上的各段（竖杆、耳挂外弧……）
            if segs:
                profile.append({"z": z_of(y), "segments_x": [[x_of(s), x_of(e + 1)] for s, e in segs]})
        bodies.append({"side": "左" if k == 0 else "右", "x": [x_of(bx0), x_of(bx1 + 1)], "z": [z_of(by1 + 1), z_of(by0)], "profile": profile})
    return {"units_per_px": round(float(scale), 4), "overall": {"width": round((x1 - x0 + 1) * scale, 1), "height": UNIT_HEIGHT}, "bodies": bodies}


def profile_of(m: np.ndarray) -> dict[str, Any]:
    """整体剪影（不分左右主体）的逐行轮廓：把整体高度分成 PROFILE_ROWS 等份，每份取中线那一行，量出这一行上各段的 x 区间。

    单位和 measure_mask 一致：整体高度 100，x 以整体水平中心为 0 向右为正。z 是这一行的名义高度（最低点为 0，最高点为 100），
    原图和模型各算一份，按行号一一对应比较，所以 z 取名义值，不取像素行实际对应的高度。
    原图的剪影来自 extract_mask，模型的剪影来自 script_runner._model_mask，两边走同一个函数，归一化方式才一致。
    """
    ys, xs = np.where(m)
    if len(ys) == 0:
        raise NotMeasurable("剪影是空的")
    y0, y1, x0, x1 = int(ys.min()), int(ys.max()), int(xs.min()), int(xs.max())
    height_px = y1 - y0 + 1
    scale = UNIT_HEIGHT / height_px
    cx0 = (x0 + x1) / 2
    rows = []
    for r in range(PROFILE_ROWS):
        frac = (r + 0.5) / PROFILE_ROWS
        y = min(int(y0 + height_px * frac), y1)
        segs = [[round(float((s - cx0) * scale), 1), round(float((e + 1 - cx0) * scale), 1)] for s, e in _segments(m[y])]
        rows.append({"z": round(UNIT_HEIGHT * (1 - frac), 1), "segments_x": segs})
    return {"overall": {"width": round((x1 - x0 + 1) * scale, 1), "height": UNIT_HEIGHT}, "rows": rows}


def run(a: dict[str, Any]) -> dict[str, Any]:
    """cad_measure_image 的入口。参数 image 是原图字节的 base64。

    返回 {"ok": True, "measurement": {...}}，或图不满足前提时 {"ok": False, "reason": "..."}。参数本身不合法抛 ValueError。
    参数 profile 为真时改量整体轮廓的逐行区间：返回 {"ok": True, "profile": {...}}。它不要求主体是左右两只，只要求能提取出剪影。
    """
    if MISSING_LIB:
        return {"ok": False, "reason": MISSING_LIB}
    encoded = a.get("image")
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("image 不能为空")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("image 不是合法的 base64") from exc
    if len(raw) > MAX_IMAGE_BYTES:
        return {"ok": False, "reason": f"图片超过 {MAX_IMAGE_BYTES // 1_000_000} MB，不量图"}
    try:
        mask = extract_mask(load_gray(raw))
        if a.get("profile"):
            return {"ok": True, "profile": profile_of(mask)}
        return {"ok": True, "measurement": measure_mask(mask)}
    except NotMeasurable as exc:
        return {"ok": False, "reason": str(exc)}


if __name__ == "__main__":
    args = [x for x in sys.argv[1:] if x not in ("--mask", "--profile")]
    with open(args[0], "rb") as fh:
        data = fh.read()
    if "--mask" in sys.argv:
        gray_mask = load_gray(data) > 127
        out = profile_of(gray_mask) if "--profile" in sys.argv else measure_mask(gray_mask)
    else:
        out = run({"image": base64.b64encode(data).decode("ascii"), "profile": "--profile" in sys.argv})
    print(json.dumps(out, ensure_ascii=False, indent=1))
