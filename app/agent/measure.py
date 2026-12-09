"""把节点量出的原图布局数字拼成给模型的补充文字（docs/agent-chat-redesign.md 7.1、T7）。

数字是相对单位：整体高度 100。图上没有标尺，真实大小由模型按产品常识估一个整体高度 H（mm），再按 H / 100 换算，
所以这里不假设 H。拼文字只依赖节点返回的字典，不依赖图像库（web 应用的 venv 里没有）。
"""

from __future__ import annotations

from typing import Any


def _row(row: dict[str, Any]) -> str:
    segments = "、".join(f"x∈[{a},{b}]" for a, b in row["segments_x"])
    return f"    z={row['z']:>5}: {segments}"


def measurement_text(measurement: dict[str, Any]) -> str:
    """量图结果 -> 附在第一条用户消息后面的文字。结构不对时抛 KeyError、TypeError、ValueError，调用方按"没有量图"处理。"""
    overall = measurement["overall"]
    bodies = []
    for body in measurement["bodies"]:
        rows = "\n".join(_row(r) for r in body["profile"])
        bodies.append(
            f"{body['side']}侧：x 从 {body['x'][0]} 到 {body['x'][1]}，z 从 {body['z'][0]} 到 {body['z'][1]}。"
            f"每个高度上轮廓占据的 x 区间（可以直接用来定竖杆宽度、弧线位置、尾尖位置、耳塞位置）：\n{rows}"
        )
    return (
        "\n\n[程序自动量图]下面是程序从这张图的轮廓里量出来的数字，只作建模参考。"
        f"单位是相对单位：整体从最低点到最高点是 {overall['height']:g} 单位，整体宽 {overall['width']:g} 单位；"
        "x 以整体水平中心为 0 向右为正，z 以最低点为 0 向上为正。"
        "图上没有标尺：你先按这类产品的常见真实大小估一个整体高度 H（mm），再把下面的数字都乘 H / 100 得到毫米，"
        "不要把这些数字直接当毫米。位置和粗细的比例以这些数字为准，不要凭感觉估。"
        "如果数字与你看到的图明显不符（比如图里不是左右两只对称的产品），忽略它们。\n\n" + "\n\n".join(bodies)
    )
