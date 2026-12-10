"""把模型这次建出来的正视轮廓和原图轮廓逐高度比较，拼成给模型的文字。

节点量出两份"整体轮廓的逐行区间"（runtime/freecad/image_measure.py 的 profile_of）：原图一份，这次运行的模型一份。
两份都先缩放到整体高度 100、x 以各自整体的水平中心为 0，所以比的是比例，不是绝对大小，也不受整体平移影响。
这里按行号一一对应比较，再用模型自己的整体高度和中心把差别折算成它代码里的 mm 坐标，模型可以直接照着改。

分两级给反馈，因为整体布局差得多时逐行对照没有信息量（25 行全红，模型不知道先改什么）：
1. 整体宽高比偏离原图超过 WIDTH_GATE：只报整体，给出目标宽度，不列逐行。
2. 宽高比对上了：给平均重合度，列出最对不上的几个高度。平均重合度够高就说不需要再调轮廓。

阈值取自 39 个真实耳机模型（g2、p1 两批评估的 v1、v2 预览）的实测分布：逐行重合度中位数 0.42、75 分位 0.62、90 分位 0.75，
平均重合度和剪影 IoU 的相关系数 0.95，平均重合度 0.75 对应 IoU 约 0.78（评估里见过的最好水平）。

纯函数，不依赖 numpy 和数据库。结构不对时抛 KeyError、TypeError、ValueError，调用方按"没有对照"处理。
"""

from __future__ import annotations

from typing import Any

# 与 runtime/freecad/image_measure.py 的 PROFILE_ROWS 一致。行数对不上说明两边版本不同，不比较
EXPECTED_ROWS = 25
WIDTH_GATE = 0.15  # 整体宽高比偏离原图超过它，先只报整体
CONSISTENT_MEAN = 0.75  # 平均逐行重合度达到它，算轮廓基本一致
ROW_BAD = 0.5  # 一行的重合度低于它，才值得单独列出来
MAX_LISTED = 6  # 最多逐行列出几行，挑最不一致的

Segments = list[list[float]]


def _length(segments: Segments) -> float:
    return sum(b - a for a, b in segments)


def _intersection(a: Segments, b: Segments) -> float:
    """两组各自有序、互不重叠的区间的交集总长度。"""
    i = j = 0
    total = 0.0
    while i < len(a) and j < len(b):
        lo, hi = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if hi > lo:
            total += hi - lo
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return total


def row_match(ref: Segments, model: Segments) -> float:
    """一行里两边轮廓的重合度，0 到 1。两边这一行都没有轮廓算完全一致。"""
    union = _length(ref) + _length(model) - _intersection(ref, model)
    if union <= 0:
        return 1.0
    return _intersection(ref, model) / union


def _fmt(segments: Segments, scale: float, center: float) -> str:
    """区间换算成模型的 x 坐标（mm）。没有轮廓的行写"没有"。"""
    if not segments:
        return "没有"
    return "、".join(f"[{center + a * scale:.1f}, {center + b * scale:.1f}]" for a, b in segments)


def check_profile(profile: dict[str, Any], label: str = "轮廓") -> list[dict[str, Any]]:
    """核对节点返回的轮廓结构，通过时返回逐行列表。结构不对抛 KeyError、TypeError、ValueError。"""
    float(profile["overall"]["width"])
    rows = profile["rows"]
    if len(rows) != EXPECTED_ROWS:
        raise ValueError(f"{label}的轮廓行数是 {len(rows)}，应为 {EXPECTED_ROWS}")
    for row in rows:
        float(row["z"])
        for a, b in row["segments_x"]:
            float(a), float(b)
    return rows


_TAIL = "只比正视轮廓，看不出前后的深度和内部结构；原图里被遮挡或没画出来的部分不用为此改。数字与你看到的图明显不符时，以图为准。"


def deviation_text(ref_profile: dict[str, Any], model_profile: dict[str, Any], overall: dict[str, Any]) -> str:
    """ref_profile、model_profile 是 profile_of 的返回值；overall 是这次运行结果里的整体包围盒（min、max、size，单位 mm）。"""
    ref_rows, model_rows = check_profile(ref_profile, "原图"), check_profile(model_profile, "模型")
    height_mm = float(overall["size"][2])
    if height_mm <= 0:
        raise ValueError("模型整体高度不是正数")
    scale = height_mm / 100.0  # 相对单位换算成 mm
    center_x = (float(overall["min"][0]) + float(overall["max"][0])) / 2
    bottom_z = float(overall["min"][2])

    ref_width = float(ref_profile["overall"]["width"])
    model_width = float(model_profile["overall"]["width"])
    ratio = model_width / ref_width if ref_width > 0 else 1.0
    head = (
        "[程序对照原图]程序把你这次模型的正视轮廓和原图的轮廓比了。两边都先缩放到整体高度相同，只比外形比例，不比绝对大小。"
        f"整体宽高比：原图 {ref_width / 100:.2f}，你的模型 {model_width / 100:.2f}。"
    )

    if abs(ratio - 1) > WIDTH_GATE:
        # 第一级：整体布局差得多。逐行对照在这种情况下全是对不上，没有信息量，先让模型把整体宽度调对
        direction = "偏宽" if ratio > 1 else "偏窄"
        target = ref_width / 100 * height_mm
        now = model_width / 100 * height_mm
        return (
            f"{head}你的模型比原图{direction} {abs(ratio - 1) * 100:.0f}%，整体布局差得比较多，这次不给逐个高度的对照，先把整体调对："
            f"按你模型现在 {height_mm:.0f} mm 的整体高度，整体宽度（X 向）应约为 {target:.0f} mm，现在约 {now:.0f} mm。"
            f"调整后再运行，宽高比对上了就会给逐个高度的对照。{_TAIL}"
        )

    scored = []
    for ref_row, model_row in zip(ref_rows, model_rows, strict=True):
        match = row_match(ref_row["segments_x"], model_row["segments_x"])
        scored.append((match, float(ref_row["z"]), ref_row["segments_x"], model_row["segments_x"]))
    mean = sum(s[0] for s in scored) / len(scored)
    if mean >= CONSISTENT_MEAN:
        return f"{head}逐个高度比下来平均重合约 {mean * 100:.0f}%，轮廓基本一致，不需要再为轮廓调整。{_TAIL}"

    bad = [s for s in scored if s[0] < ROW_BAD]
    if not bad:
        return f"{head}逐个高度比下来平均重合约 {mean * 100:.0f}%，没有哪个高度特别对不上，细节上还有偏差，按预览图继续调。{_TAIL}"

    listed = sorted(sorted(bad, key=lambda s: s[0])[:MAX_LISTED], key=lambda s: -s[1])  # 挑最不一致的几行，再按从高到低排
    lines = [
        f"  z={bottom_z + z * scale:.1f}：原图轮廓 x∈{_fmt(ref_segs, scale, center_x)}；你的模型 x∈{_fmt(model_segs, scale, center_x)}"
        for _, z, ref_segs, model_segs in listed
    ]
    more = f"，下面只列最不一致的 {len(listed)} 个" if len(bad) > len(listed) else ""
    return (
        f"{head}坐标已换成你代码里的 mm（x 相对你模型整体的水平中心 {center_x:.1f}，z 是实际高度）。"
        f"取 {len(scored)} 个高度，平均重合约 {mean * 100:.0f}%，其中 {len(bad)} 个对不上{more}：\n" + "\n".join(lines) + f"\n{_TAIL}"
    )


def attach_deviation(result: dict[str, Any], ref_profile: dict[str, Any] | None) -> None:
    """成功的运行结果里带着模型的 profile 时，算出对照文字写进 result["deviation"]，并去掉 profile。

    任何一步对不上都只是少一份反馈：不写 deviation，不抛异常（取消除外，它不是 Exception）。
    """
    model_profile = result.pop("profile", None)
    if not ref_profile or not model_profile or not result.get("ok"):
        return
    try:
        result["deviation"] = deviation_text(ref_profile, model_profile, result["overall"])
    except (KeyError, TypeError, ValueError, IndexError, ZeroDivisionError):
        return
