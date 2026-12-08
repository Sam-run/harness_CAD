"""两个版本之间的零件变化清单（文档 3.3）。纯函数，不依赖 FreeCAD 和数据库。

判定用体积和包围盒，不用零件名，因为同一个零件可能被重命名。配对顺序：
1. 同名优先；
2. 剩下的按"包围盒中心距离最近且体积相近"贪心配对，配上的算重命名（再看有没有变化）；
3. 配不上的，旧版里的算删除，新版里的算新增。
变化阈值：体积变化超过 2%，或包围盒中心位移超过 1 mm。
"""

from __future__ import annotations

from typing import Any

VOLUME_TOLERANCE = 0.02
SHIFT_TOLERANCE_MM = 1.0
# 重命名配对的条件：体积比在 [1/RENAME_VOLUME_RATIO, RENAME_VOLUME_RATIO] 之内，中心距离不超过 RENAME_MAX_DISTANCE_MM
RENAME_VOLUME_RATIO = 1.5
RENAME_MAX_DISTANCE_MM = 20.0


def _center(part: dict[str, Any]) -> tuple[float, float, float]:
    lo, hi = part["min"], part["max"]
    return ((lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2, (lo[2] + hi[2]) / 2)


def _distance(a: dict[str, Any], b: dict[str, Any]) -> float:
    ca, cb = _center(a), _center(b)
    return sum((x - y) ** 2 for x, y in zip(ca, cb, strict=True)) ** 0.5


def _volume_ratio(a: dict[str, Any], b: dict[str, Any]) -> float:
    va, vb = a["volume_mm3"], b["volume_mm3"]
    if va <= 0 or vb <= 0:
        return float("inf")
    return max(va, vb) / min(va, vb)


def _delta(old: dict[str, Any], new: dict[str, Any]) -> dict[str, float] | None:
    """新旧零件的差异。没有超过阈值的变化返回 None。"""
    out: dict[str, float] = {}
    if old["volume_mm3"] > 0:
        pct = (new["volume_mm3"] - old["volume_mm3"]) / old["volume_mm3"]
        if abs(pct) > VOLUME_TOLERANCE:
            out["volume_pct"] = round(pct * 100, 1)
    shift = _distance(old, new)
    if shift > SHIFT_TOLERANCE_MM:
        out["shift_mm"] = round(shift, 1)
    return out or None


def compute_changes(old_parts: dict[str, Any] | None, new_parts: dict[str, Any]) -> dict[str, Any]:
    """返回 {added, removed, renamed, modified, unchanged}。

    old_parts、new_parts 是 {零件名: {min, max, volume_mm3, ...}}。old_parts 为 None 或空表示没有上一版，
    此时返回 first=True，所有零件都不标记为新增（第一版没有"变化"可言）。
    """
    if not old_parts:
        return {"first": True, "added": [], "removed": [], "renamed": [], "modified": {}, "unchanged": sorted(new_parts)}

    modified: dict[str, dict[str, float]] = {}
    unchanged: list[str] = []
    renamed: list[dict[str, Any]] = []

    for name in sorted(set(old_parts) & set(new_parts)):
        delta = _delta(old_parts[name], new_parts[name])
        if delta:
            modified[name] = delta
        else:
            unchanged.append(name)

    old_left = {n: p for n, p in old_parts.items() if n not in new_parts}
    new_left = {n: p for n, p in new_parts.items() if n not in old_parts}

    candidates = sorted(
        (
            (_distance(op, np_), on, nn)
            for on, op in old_left.items()
            for nn, np_ in new_left.items()
            if _distance(op, np_) <= RENAME_MAX_DISTANCE_MM and _volume_ratio(op, np_) <= RENAME_VOLUME_RATIO
        )
    )
    used_old: set[str] = set()
    used_new: set[str] = set()
    for _, on, nn in candidates:
        if on in used_old or nn in used_new:
            continue
        used_old.add(on)
        used_new.add(nn)
        entry: dict[str, Any] = {"from": on, "to": nn}
        delta = _delta(old_left[on], new_left[nn])
        if delta:
            entry.update(delta)
        renamed.append(entry)

    return {
        "first": False,
        "added": sorted(n for n in new_left if n not in used_new),
        "removed": sorted(n for n in old_left if n not in used_old),
        "renamed": sorted(renamed, key=lambda r: r["from"]),
        "modified": modified,
        "unchanged": unchanged,
    }


def describe(changes: dict[str, Any]) -> str:
    """给模型看的一段中文，逐零件列出变化。没有上一版时说明这是第一版。"""
    if changes.get("first"):
        return "这是第一个版本，没有可比较的上一版。"
    lines: list[str] = []
    for name in changes["added"]:
        lines.append(f"新增零件 {name}")
    for name in changes["removed"]:
        lines.append(f"删除零件 {name}")
    for r in changes["renamed"]:
        extra = _delta_text(r)
        lines.append(f"零件 {r['from']} 改名为 {r['to']}" + (f"（{extra}）" if extra else ""))
    for name, d in changes["modified"].items():
        lines.append(f"零件 {name}：{_delta_text(d)}")
    if not lines:
        return f"与上一版相比，{len(changes['unchanged'])} 个零件都没有变化（体积变化不超过 2%，位移不超过 1 mm）。"
    lines.append(f"其余 {len(changes['unchanged'])} 个零件没有变化。")
    return "与上一版相比：" + "；".join(lines)


def _delta_text(d: dict[str, Any]) -> str:
    bits = []
    if "volume_pct" in d:
        bits.append(f"体积 {d['volume_pct']:+g}%")
    if "shift_mm" in d:
        bits.append(f"位移 {d['shift_mm']:g} mm")
    return "，".join(bits)
