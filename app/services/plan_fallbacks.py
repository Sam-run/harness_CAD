"""规划的代码兜底：模型输出不合法时，由代码补齐或删除，而不是整次规划失败。

两件事：
1. fill_scene_defaults：Scene 里 unknown 或 estimated 且值为 0 的尺寸，补成确定的正值。
   规则与 prompts/plan.md 第 3 条一致：估算值，不是图纸尺寸。
   长度的默认值只有轴流风扇转子有（见 FAN_ROTOR_DEFAULT_DIMENSION_MM），其他机型不在代码里猜，
   交给规划提示词第 3 条，由模型按 Scene 的其他尺寸和装配关系估算。
2. filter_assembly_constraints：装配约束只保留 coaxial、fixed、offset，并去掉契约之外的字段。
   Scene 的其他关系（contains、connected 等）由 normalize_plan 的包含检查处理，不作为装配约束。

这些兜底只改内容的合法性，不改变设计意图。所有补齐的值都在 notes 里说明。
"""

from __future__ import annotations

import copy
import re
import secrets
from typing import Any

ALLOWED_CONSTRAINT_TYPES = ("coaxial", "fixed", "offset")
_CONSTRAINT_FIELDS = ("type", "components", "value")

# 只有这个机型有按尺寸名查表的默认值。把风扇的数值套到别的机型上（例如把整机外径补成 300 mm）会改变设计意图。
FAN_ROTOR_MACHINE_TYPE = "axial_fan_rotor"

# 没有尺寸依据时的默认估算值（mm），与同类轴流风扇转子的常见比例一致，只用于 FAN_ROTOR_MACHINE_TYPE。
# 只用于避免 0 或负数导致的校验失败。这些值不是工程尺寸。
FAN_ROTOR_DEFAULT_DIMENSION_MM: dict[str, float] = {
    "fan_diameter": 300.0,
    "hub_diameter": 90.0,
    "hub_height": 60.0,
    "shaft_diameter": 40.0,
    "shaft_length": 200.0,
}
DEFAULT_BLADE_COUNT = 24
MIN_BLADE_COUNT = 2


def _is_positive(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def fill_scene_defaults(scene: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """补齐 Scene 里不可用的尺寸。返回 (新的 scene, 说明列表)。原对象不修改。

    长度（mm）只在 machine_type 为轴流风扇转子时补，其他机型原样保留。
    只处理 source 为 unknown 或 estimated、且 value 不为正数的尺寸。
    geometry_type 为 blade 的组件，count 缺失或小于 2 时补为 DEFAULT_BLADE_COUNT，与机型无关。
    """
    out = copy.deepcopy(scene)
    notes: list[str] = []
    dimensions = (out.get("dimensions", []) or []) if out.get("machine_type") == FAN_ROTOR_MACHINE_TYPE else []
    for dim in dimensions:
        if dim.get("source") not in ("unknown", "estimated"):
            continue
        if _is_positive(dim.get("value")):
            continue
        # 只补长度（mm）。角度和数量不在这里猜测，由 count 检查单独处理。
        if dim.get("unit") != "mm":
            continue
        key = _dimension_key(dim.get("component_id", ""), dim.get("name", ""))
        if key is None:
            continue
        value = FAN_ROTOR_DEFAULT_DIMENSION_MM[key]
        dim["value"] = value
        dim["source"] = "estimated"
        notes.append(f"{dim.get('component_id')}.{dim.get('name')} 无可靠尺寸，补为估算值 {value:g} mm（非图纸尺寸）")

    for comp in out.get("components", []) or []:
        count = comp.get("count")
        if comp.get("geometry_type") == "blade" and (not isinstance(count, int) or count < MIN_BLADE_COUNT):
            comp["count"] = DEFAULT_BLADE_COUNT
            notes.append(f"{comp.get('id')} 的数量无效，补为 {DEFAULT_BLADE_COUNT}（估算，非图纸数量）")
    return out, notes


def _dimension_key(component_id: str, name: str) -> str | None:
    """把轴流风扇转子 Scene 的 (组件, 尺寸名) 映射到 FAN_ROTOR_DEFAULT_DIMENSION_MM 的键。不认识的返回 None。"""
    text = f"{component_id}.{name}".lower()
    has_diameter = "diameter" in text
    if has_diameter and ("fan" in text or "assembly" in text):
        return "fan_diameter"
    if "hub" in text and has_diameter:
        return "hub_diameter"
    if "hub" in text and "height" in text:
        return "hub_height"
    if "shaft" in text and has_diameter:
        return "shaft_diameter"
    if "shaft" in text and "length" in text:
        return "shaft_length"
    return None


def filter_assembly_constraints(plan: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """只保留合法的装配约束：type 在三种之内，字段只含 type、components、value，components 至少两个。"""
    out = copy.deepcopy(plan)
    notes: list[str] = []
    kept: list[dict[str, Any]] = []
    for index, constraint in enumerate(out.get("assembly_constraints", []) or []):
        if not isinstance(constraint, dict):
            notes.append(f"装配约束 {index} 不是对象，已删除")
            continue
        ctype = constraint.get("type")
        comps = constraint.get("components")
        if ctype not in ALLOWED_CONSTRAINT_TYPES:
            notes.append(f"装配约束 {index} 的类型 {ctype!r} 不是装配约束，已删除（包含关系由包含检查处理）")
            continue
        if not isinstance(comps, list) or len(comps) < 2:
            notes.append(f"装配约束 {index} 的组件少于 2 个，已删除")
            continue
        extra = sorted(set(constraint) - set(_CONSTRAINT_FIELDS))
        if extra:
            notes.append(f"装配约束 {index} 的多余字段 {', '.join(extra)} 已去掉")
        kept.append({k: constraint[k] for k in _CONSTRAINT_FIELDS if k in constraint})
    if "assembly_constraints" in out:
        if kept:
            out["assembly_constraints"] = kept
        else:
            del out["assembly_constraints"]
    return out, notes


_DOCUMENT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_MAX_DOCUMENT_NAME = 64


def with_unique_document(plan: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """把计划中所有步骤的 document 改成同一个新名字，避免覆盖节点上已有的 FCStd。

    新名字为 <原名>_<8 位随机十六进制>，原名超长时截断。节点上的 cad_create_document
    默认 overwrite=false，同名文件已存在时整批会在第一步失败（见 docs 与 task-455 的记录）。
    返回 (新计划, 新文档名)。原计划不修改。
    """
    out = copy.deepcopy(plan)
    original = next(
        (step.get("arguments", {}).get("document") for step in out.get("steps", []) if step.get("tool") == "cad_create_document"),
        None,
    )
    base = original if isinstance(original, str) and _DOCUMENT_NAME.fullmatch(original) else "Model"
    suffix = secrets.token_hex(4)
    room = _MAX_DOCUMENT_NAME - len(suffix) - 1
    name = f"{base[:room]}_{suffix}"
    for step in out.get("steps", []):
        args = step.get("arguments")
        if isinstance(args, dict) and "document" in args:
            args["document"] = name
    return out, name
